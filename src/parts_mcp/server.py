"""parts-mcp: TME lookup/quoting + InvenTree stock, as a local MCP server (stdio).

Nothing here can place a TME order: the TME API has no basket/order endpoints,
and the cart is filled by uploading the exported Quick Buy file yourself.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import bom as bomlib
from .config import load_settings
from .inventree import InvenTreeClient, InvenTreeError, keywords_for
from .quote import quote_line
from .tme import TmeClient, compact_price_stock, compact_product, normalize_mpn

S = load_settings()

INSTRUCTIONS = """\
Tools for buying electronic parts from TME and tracking them in a local InvenTree.
Typical flow: bom_read -> inv_check_bom -> tme_lookup_mpns / tme_search + tme_parameters
-> tme_quote -> (user review) -> tme_export_quickbuy. After delivery: inv_receive.
Never claim an order was placed: these tools cannot order; the user uploads the Quick Buy
file on tme.eu and checks out themselves."""

mcp = MCPServer(name="parts", instructions=INSTRUCTIONS, version="0.1.0")

RO = ToolAnnotations(read_only_hint=True, open_world_hint=True)

_tme: TmeClient | None = None
_inv: InvenTreeClient | None = None


def tme() -> TmeClient:
    global _tme
    if _tme is None:
        _tme = TmeClient(
            S.tme_token,
            S.tme_secret,
            country=S.tme_country,
            language=S.tme_language,
            currency=S.tme_currency,
            base_url=S.tme_base_url,
            min_interval=S.tme_min_interval,
        )
    return _tme


def inv() -> InvenTreeClient:
    global _inv
    if _inv is None:
        _inv = InvenTreeClient(
            S.inventree_url,
            S.inventree_token,
            allow_write=S.inventree_allow_write,
            supplier_name=S.inventree_supplier_name,
            verify=S.inventree_verify_tls,
        )
    return _inv


def _err(e: Exception) -> dict:
    return {"error": str(e)}


# ===================================================================== status
@mcp.tool(annotations=RO)
def parts_status() -> dict:
    """Show configuration (no secrets) and test the TME and InvenTree connections."""
    out: dict[str, Any] = {
        "env_file": str(S.env_file) if S.env_file else None,
        "tme": {"configured": S.tme_configured, "country": S.tme_country, "currency": S.tme_currency, "language": S.tme_language},
        "inventree": {"configured": S.inventree_configured, "url": S.inventree_url or None, "write_enabled": S.inventree_allow_write},
        "export_dir": str(S.export_dir),
        "allowed_roots": [str(p) for p in S.allowed_roots],
    }
    if S.tme_configured:
        try:
            tme()._bearer(force=True)
            out["tme"]["auth"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["tme"]["auth"] = f"failed: {e}"
    if S.inventree_configured:
        try:
            out["inventree"].update(inv().info())
        except Exception as e:  # noqa: BLE001
            out["inventree"]["connection"] = f"failed: {e}"
    return out


# ======================================================================== BOM
def _check_path(p: str) -> Path:
    path = Path(p).expanduser().resolve()
    if not any(path == root or root in path.parents for root in S.allowed_roots):
        raise PermissionError(f"{path} is outside PARTS_ALLOWED_ROOTS ({', '.join(map(str, S.allowed_roots))})")
    if not path.is_file():
        raise FileNotFoundError(str(path))
    return path


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def bom_read(files: list[dict], spare_policy: str = "default") -> dict:
    """Read one or more BOM sources and consolidate them into purchase lines.

    Args:
        files: [{"path": "~/Projects/x/board.net", "boards": 2, "label": "main"}].
            Supported: KiCad netlist (.net), KiCad schematic (.kicad_sch, exported with
            kicad-cli), CSV BOM. "boards" multiplies quantities (default 1).
        spare_policy: "default" (extra for small/losable parts) or "none".

    Lines are grouped by MPN, else TME symbol, else value+package. Each line has
    need (= parts on the boards), spares and suggested_qty. Test points, pads,
    mounting holes and DNP parts are listed under "excluded" - check them.
    """
    try:
        sources = []
        for f in files:
            path = _check_path(f["path"])
            sources.append(
                {
                    "label": f.get("label") or path.stem,
                    "boards": int(f.get("boards", 1)),
                    "components": bomlib.read_components(path, S.kicad_cli),
                }
            )
        return bomlib.consolidate(sources, spare_policy)
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ======================================================================== TME
@mcp.tool(annotations=RO)
def tme_search(
    phrase: str,
    limit: int = 20,
    page: int = 1,
    in_stock_only: bool = False,
    category_id: int | None = None,
    sort: str | None = None,
) -> dict:
    """Search the TME catalogue (phrase 2-40 chars: MPN, value, keywords).

    Args:
        sort: SYMBOL, ACCURACY, ORIGINAL_SYMBOL, PRICE_FIRST_QUANTITY, PRICE_LAST_QUANTITY,
            ACCURACY_IN_STOCK_FIRST or AVAILABLE_IN_STOCK_FIRST.
    For passives, search e.g. "100k 0603 1%" with in_stock_only=True, then confirm
    candidates with tme_parameters.
    """
    try:
        data = tme().search(phrase, limit=limit, page=page, category_id=category_id, in_stock=in_stock_only, sort=sort)
        prods = ((data.get("products") or {}).get("elements")) or []
        counters = data.get("counters") or {}
        return {
            "count": counters.get("count"),
            "pages": counters.get("pages"),
            "page": counters.get("page", page),
            "products": [compact_product(p) for p in prods],
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_products(symbols: list[str] | None = None, mpns: list[str] | None = None) -> dict:
    """Product details (MOQ, multiples, status, packing) for TME symbols OR manufacturer
    part numbers. Any length; batched by 50 internally."""
    try:
        rows = tme().products(symbols=symbols, mpns=None if symbols else mpns)
        return {"products": [compact_product(p) for p in rows]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_lookup_mpns(mpns: list[str], include_prices: bool = True, fuzzy_fallback: bool = True) -> dict:
    """Match manufacturer part numbers to TME symbols, in bulk.

    Per MPN returns status "exact" (one or more TME symbols carry exactly this MPN -
    e.g. cut tape vs reel), "fuzzy" (only search candidates; needs judgement) or
    "not_found", with MOQ/multiples and (optionally) stock and price tiers.
    """
    try:
        client = tme()
        wanted = list(dict.fromkeys(m.strip() for m in mpns if m and m.strip()))
        by_norm: dict[str, list[dict]] = {}
        for p in client.products(mpns=wanted):
            for m in p.get("manufacturer_symbols") or []:
                by_norm.setdefault(normalize_mpn(m), []).append(p)

        results: dict[str, dict] = {}
        for mpn in wanted:
            exact = {p["symbol"]: p for p in by_norm.get(normalize_mpn(mpn), [])}
            if exact:
                results[mpn] = {"status": "exact", "candidates": [compact_product(p) for p in exact.values()]}
                continue
            if fuzzy_fallback and 2 <= len(mpn) <= 40:
                data = client.search(mpn, limit=5)
                prods = ((data.get("products") or {}).get("elements")) or []
                exact_s = [p for p in prods if normalize_mpn(mpn) in {normalize_mpn(m) for m in p.get("manufacturer_symbols") or []}]
                if exact_s:
                    results[mpn] = {"status": "exact", "candidates": [compact_product(p) for p in exact_s]}
                elif prods:
                    results[mpn] = {"status": "fuzzy", "candidates": [compact_product(p) for p in prods]}
                else:
                    results[mpn] = {"status": "not_found", "candidates": []}
            else:
                results[mpn] = {"status": "not_found", "candidates": []}

        if include_prices:
            symbols = [c["symbol"] for r in results.values() for c in r["candidates"]]
            if symbols:
                ps = {d["symbol"]: compact_price_stock(d) for d in client.product_data(symbols, ["prices", "stock"])}
                for r in results.values():
                    for c in r["candidates"]:
                        info = ps.get(c["symbol"]) or {}
                        c["stock"] = info.get("stock")
                        c["tiers"] = info.get("tiers")
                        c["currency"] = info.get("currency")
        summary = {s: sum(1 for r in results.values() if r["status"] == s) for s in ("exact", "fuzzy", "not_found")}
        return {"summary": summary, "results": results}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_parameters(symbols: list[str]) -> dict:
    """Technical parameters (resistance, tolerance, voltage, case...) per TME symbol."""
    try:
        out = {}
        for el in tme().parameters(symbols):
            params = el.get("parameters")
            if isinstance(params, dict):
                params = params.get("elements")
            row = {}
            for p in params or []:
                values = p.get("values")
                if isinstance(values, list):
                    value = ", ".join(str(v.get("value", v) if isinstance(v, dict) else v) for v in values)
                else:
                    value = p.get("value", values)
                row[p.get("name") or str(p.get("id"))] = value
            out[el.get("symbol")] = row
        return {"parameters": out}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_datasheets(symbols: list[str]) -> dict:
    """Document links (datasheets, drawings) per TME symbol."""
    try:
        out = {}
        for el in tme().files(symbols):
            docs = ((el.get("documents") or {}).get("elements")) or []
            out[el.get("symbol")] = [
                {
                    "type": d.get("type"),
                    "file": d.get("file_name"),
                    "url": ("https:" + d["url"]) if str(d.get("url", "")).startswith("//") else d.get("url"),
                    "language": d.get("language"),
                }
                for d in docs
            ]
        return {"documents": out}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_prices_stock(symbols: list[str]) -> dict:
    """Stock and price tiers (your customer prices; NET/GROSS as returned) per symbol."""
    try:
        return {"items": [compact_price_stock(d) for d in tme().product_data(symbols, ["prices", "stock"])]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_alternatives(symbol: str, kind: str = "similar") -> dict:
    """Alternatives for a symbol: kind="similar" (substitutes) or "related" (accessories)."""
    try:
        rows = tme().similar(symbol) if kind == "similar" else tme().related(symbol)
        symbols = [r.get("symbol") if isinstance(r, dict) else r for r in rows]
        symbols = [s for s in symbols if s][:50]
        if not symbols:
            return {"symbol": symbol, "alternatives": []}
        prods = {p["symbol"]: compact_product(p) for p in tme().products(symbols=symbols)}
        ps = {d["symbol"]: compact_price_stock(d) for d in tme().product_data(list(prods), ["prices", "stock"])}
        alts = []
        for s, p in prods.items():
            p.update({"stock": (ps.get(s) or {}).get("stock"), "tiers": (ps.get(s) or {}).get("tiers")})
            alts.append(p)
        return {"symbol": symbol, "alternatives": alts}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_delivery(symbols: list[str], amounts: list[int]) -> dict:
    """Delivery estimate per symbol for the given quantities (same order)."""
    try:
        rows = tme().product_data(symbols, ["delivery"], amounts=amounts)
        return {"items": [{"symbol": r.get("symbol"), "deliveries": (r.get("deliveries") or {}).get("elements")} for r in rows]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def tme_quote(lines: list[dict], optimize_price_breaks: bool = True, max_extra_cost_per_line: float = 0.0) -> dict:
    """Price a list of {"symbol", "qty", "ref"?} lines exactly as TME would sell them.

    Rounds to MOQ/multiples, picks the price tier, and (optimize_price_breaks) moves
    to a higher tier when that costs no more than max_extra_cost_per_line extra.
    Flags: UNKNOWN_SYMBOL, NOT_IN_OFFER, CANNOT_BE_ORDERED, STOCK_SHORT_n, ROUNDED_UP_FROM_n,
    PRICE_BREAK_a_TO_b, HARDLY_AVAILABLE, ... Totals are in the API's currency and price type.
    """
    try:
        merged: dict[str, dict] = {}
        for ln in lines:
            sym = str(ln["symbol"]).strip()
            m = merged.setdefault(sym, {"symbol": sym, "qty": 0, "refs": []})
            m["qty"] += int(ln.get("qty", 0))
            if ln.get("ref"):
                m["refs"].append(str(ln["ref"]))
        client = tme()
        prods = {p["symbol"].upper(): compact_product(p) for p in client.products(symbols=list(merged))}
        known = [s for s in merged if s.upper() in prods]
        ps = {d["symbol"].upper(): compact_price_stock(d) for d in client.product_data(known, ["prices", "stock"])} if known else {}
        out_lines, total, currency, price_type = [], 0.0, None, None
        for sym, m in merged.items():
            p = prods.get(sym.upper())
            q = quote_line(
                requested=m["qty"],
                product=p,
                price_stock=ps.get(sym.upper()),
                optimize=optimize_price_breaks,
                max_extra_cost=max_extra_cost_per_line,
            )
            info = ps.get(sym.upper()) or {}
            currency = currency or info.get("currency")
            price_type = price_type or info.get("price_type")
            if q.get("line_total"):
                total += q["line_total"]
            out_lines.append(
                {
                    "symbol": sym,
                    "refs": m["refs"],
                    "requested": m["qty"],
                    **q,
                    "description": (p or {}).get("description"),
                    "mpn": (p or {}).get("mpn"),
                    "manufacturer": (p or {}).get("manufacturer"),
                    "minimal_amount": (p or {}).get("minimal_amount"),
                    "multiples": (p or {}).get("multiples"),
                    "url": client.product_url(sym),
                }
            )
        flagged = [l["symbol"] for l in out_lines if any(not f.startswith(("ROUNDED_UP", "PRICE_BREAK")) for f in l["flags"])]
        return {
            "currency": currency or S.tme_currency,
            "price_type": price_type,
            "total": round(total, 2),
            "lines": out_lines,
            "needs_attention": flagged,
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _safe_name(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "order"
    return name[:80]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def tme_export_quickbuy(lines: list[dict], name: str, review_rows: list[dict] | None = None) -> dict:
    """Write a TME Quick Buy file into PARTS_EXPORT_DIR: "SYMBOL;QTY" per line, no header,
    LF line endings, extension .csv (byte-for-byte the shape of TME's own cart export).

    Upload only this file at tme.eu -> Quick Buy -> "Upload products from file", review, then
    "Add to cart". Optionally also writes review_rows (list of dicts) as <name>-review.csv,
    which is for you to read and must NOT be uploaded.
    Existing files are never overwritten (a timestamp is appended).
    """
    try:
        S.export_dir.mkdir(parents=True, exist_ok=True)
        base = _safe_name(name)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        txt = S.export_dir / f"{base}.csv"
        if txt.exists():
            txt = S.export_dir / f"{base}-{stamp}.csv"
        merged: dict[str, int] = {}
        for ln in lines:
            qty = int(ln.get("qty") or ln.get("order_qty") or 0)
            if qty > 0:
                merged[str(ln["symbol"]).strip()] = merged.get(str(ln["symbol"]).strip(), 0) + qty
        content = "".join(f"{s};{q}\n" for s, q in merged.items())
        txt.write_bytes(content.encode("utf-8"))  # exact bytes: no newline translation, no BOM
        result: dict[str, Any] = {
            "quickbuy_file": str(txt),
            "lines": len(merged),
            "content": content,
            "note": "Upload only quickbuy_file on tme.eu Quick Buy. The review file (if any) is for reading, not for upload.",
        }
        if review_rows:
            csv_path = txt.with_name(txt.stem + "-review.csv")
            keys: list[str] = []
            for r in review_rows:
                for k in r:
                    if k not in keys:
                        keys.append(k)
            with csv_path.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=keys, delimiter=";")
                w.writeheader()
                for r in review_rows:
                    w.writerow({k: (", ".join(map(str, v)) if isinstance(v, list) else v) for k, v in r.items()})
            result["review_file"] = str(csv_path)
        return result
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ================================================================== InvenTree
@mcp.tool(annotations=RO)
def inv_find(query: str | None = None, mpn: str | None = None, tme_symbol: str | None = None) -> dict:
    """Find parts in InvenTree by TME symbol (supplier SKU), MPN, or free-text search.
    Returns stock on hand, available (unallocated) quantity and locations."""
    try:
        return {"parts": inv().find(sku=tme_symbol, mpn=mpn, query=query)}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def inv_check_bom(lines: list[dict]) -> dict:
    """Check BOM lines (as returned by bom_read) against stock.

    Per line: matches (exact via TME symbol/MPN; generic value+package lines only get
    search "candidates" that must be confirmed), available, and suggested_buy:
    0 if available >= need, else need - available + spares.
    """
    try:
        client = inv()
        out = []
        for ln in lines:
            need = int(ln.get("need") or ln.get("qty") or 0)
            spares = int(ln.get("spares") or 0)
            mpn, sku = ln.get("mpn") or None, ln.get("tme") or ln.get("tme_symbol") or None
            matches = client.find(sku=sku, mpn=mpn) if (mpn or sku) else []
            status = "exact" if matches else "none"
            if not matches and not (mpn or sku):
                q = " ".join(x for x in (ln.get("value"), ln.get("package")) if x)
                matches = client.find(query=q) if q else []
                status = "candidates" if matches else "none"
            available = sum(m["available"] for m in matches) if status == "exact" else 0
            buy = 0 if available >= need else int(need - available + spares)
            out.append(
                {
                    "key": ln.get("key"),
                    "refs": ln.get("refs"),
                    "need": need,
                    "status": status,
                    "available": available,
                    "suggested_buy": buy if status != "candidates" else None,
                    "matches": matches,
                }
            )
        return {
            "lines": out,
            "summary": {
                "covered_from_stock": sum(1 for l in out if l["status"] == "exact" and l["suggested_buy"] == 0),
                "partly_covered": sum(1 for l in out if l["status"] == "exact" and 0 < (l["suggested_buy"] or 0) and l["available"] > 0),
                "needs_confirmation": sum(1 for l in out if l["status"] == "candidates"),
                "not_in_inventory": sum(1 for l in out if l["status"] == "none"),
            },
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=RO)
def inv_structure() -> dict:
    """List InvenTree stock locations and part categories (ids for inv_receive)."""
    try:
        return {"locations": inv().locations(), "categories": inv().categories()}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False))
def inv_receive(items: list[dict], confirm: bool = False) -> dict:
    """Book delivered parts into InvenTree. Run with confirm=false first (dry run),
    show the plan to the user, and only call with confirm=true after they agree.

    items: [{"tme_symbol", "mpn", "manufacturer", "name"?, "description", "qty",
             "location_id"?, "category_id"?, "unit_price"?, "currency"?, "batch"? (e.g. TME
             order number), "keywords"? , "value"?, "package"?, "kind"?}]
    Creates the part, the TME supplier part and the manufacturer part when missing
    (matched by TME symbol, then MPN), then adds a stock item. Needs INVENTREE_ALLOW_WRITE=1.
    With qty 0 (or no qty) only the part cards are created and no stock is booked.
    New parts and supplier parts get the TME data attribution in their notes (TME API terms 8.7, 8.8).
    """
    try:
        client = inv()
        plan = []
        for it in items:
            sku, mpn = it.get("tme_symbol"), it.get("mpn")
            existing = client.find(sku=sku, mpn=mpn) if (sku or mpn) else []
            if not it.get("keywords"):
                it["keywords"] = keywords_for(it.get("value", ""), it.get("package", ""), it.get("kind", ""))
            plan.append(
                {
                    "tme_symbol": sku,
                    "mpn": mpn,
                    "qty": it.get("qty"),
                    "existing_part": existing[0]["part_id"] if existing else None,
                    "existing_name": existing[0]["name"] if existing else None,
                    "will_create_part": not existing,
                    "location_id": it.get("location_id"),
                }
            )
        if not confirm:
            return {"dry_run": True, "write_enabled": client.allow_write, "plan": plan}
        if not client.allow_write:
            raise InvenTreeError("Writing is disabled; set INVENTREE_ALLOW_WRITE=1 and restart the server.")
        done = []
        for it in items:
            url = tme().product_url(it["tme_symbol"]) if it.get("tme_symbol") else None
            done.append({"tme_symbol": it.get("tme_symbol"), **client.receive_item(it, tme_url=url)})
        return {"dry_run": False, "results": done}
    except Exception as e:  # noqa: BLE001
        return _err(e)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
