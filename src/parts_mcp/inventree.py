"""Small InvenTree REST client (token auth) for stock checks and receiving parts.

Tested against InvenTree 1.7 (API v570). Writes are only allowed when
INVENTREE_ALLOW_WRITE=1, and the receive tool additionally needs confirm=true.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from .tme import normalize_mpn


class InvenTreeError(RuntimeError):
    pass


# TME API terms (clauses 8.7 and 8.8) require this wording wherever API content is displayed.
# receive_item() stores it in the notes of the parts and supplier parts it creates from TME data.
TME_ATTRIBUTION = (
    "Data powered by TME.eu Data – no guarantee of data accuracy. "
    "All intellectual property rights to content obtained via the TME API belong to TME, "
    "its subsidiaries, the manufacturers of the goods and/or other creators and owners."
)


ATTRIBUTION_NOTE_TITLE = "TME data attribution"


def _results(data: Any) -> list[dict]:
    if isinstance(data, dict) and "results" in data:
        return data["results"]
    return data if isinstance(data, list) else []


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


class InvenTreeClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        allow_write: bool = False,
        supplier_name: str = "TME",
        verify: bool = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not url or not token:
            raise InvenTreeError(
                "InvenTree is not configured: set INVENTREE_URL and INVENTREE_TOKEN (see README)."
            )
        self.url = url.rstrip("/")
        self.allow_write = allow_write
        self.supplier_name = supplier_name
        self._http = httpx.Client(
            base_url=self.url,
            headers={"Authorization": f"Token {token}", "Accept": "application/json"},
            timeout=30,
            verify=verify,
            transport=transport,
        )
        self._supplier_id: int | None = None

    # --------------------------------------------------------------- basics
    def request(self, method: str, path: str, **kw) -> Any:
        if method.upper() != "GET" and not self.allow_write:
            raise InvenTreeError("Writing to InvenTree is disabled (set INVENTREE_ALLOW_WRITE=1).")
        resp = self._http.request(method, path, **kw)
        if resp.status_code >= 400:
            raise InvenTreeError(f"InvenTree {method} {path} -> {resp.status_code}: {resp.text[:500]}")
        return resp.json() if resp.content else None

    def get(self, path: str, **params) -> Any:
        return self.request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def get_all(self, path: str, **params) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            data = self.get(path, limit=100, offset=offset, **params)
            rows = _results(data)
            out.extend(rows)
            if not isinstance(data, dict) or not data.get("next") or not rows:
                break
            offset += len(rows)
        return out

    def info(self) -> dict:
        root = self.get("/api/")
        me = self.get("/api/user/me/")
        return {
            "server": root.get("server"),
            "version": root.get("version"),
            "api_version": root.get("apiVersion"),
            "user": me.get("username"),
            "write_enabled": self.allow_write,
            "supplier": self.supplier_name,
            "supplier_id": self.supplier_id(create=False),
        }

    # ----------------------------------------------------------- companies
    def company(self, name: str, *, supplier: bool = False, manufacturer: bool = False, create: bool = False) -> int | None:
        rows = self.get_all("/api/company/", name=name)
        for r in rows:
            if r.get("name", "").lower() == name.lower():
                patch = {}
                if supplier and not r.get("is_supplier"):
                    patch["is_supplier"] = True
                if manufacturer and not r.get("is_manufacturer"):
                    patch["is_manufacturer"] = True
                if patch and create:
                    self.request("PATCH", f"/api/company/{r['pk']}/", json=patch)
                return r["pk"]
        if not create:
            return None
        payload = {"name": name, "is_supplier": supplier, "is_manufacturer": manufacturer, "is_customer": False}
        if name.upper() == "TME":
            payload.update({"website": "https://www.tme.eu", "description": "Transfer Multisort Elektronik"})
        return self.request("POST", "/api/company/", json=payload)["pk"]

    def supplier_id(self, create: bool = False) -> int | None:
        if self._supplier_id is None:
            self._supplier_id = self.company(self.supplier_name, supplier=True, create=create)
        return self._supplier_id

    # --------------------------------------------------------------- lookup
    def supplier_parts(self, *, sku: str | None = None, mpn: str | None = None) -> list[dict]:
        params: dict[str, Any] = {"part_detail": "true", "supplier_detail": "true", "manufacturer_part_detail": "true"}
        if sku:
            params["SKU"] = sku
            sid = self.supplier_id()
            if sid:
                params["supplier"] = sid
        if mpn:
            params["MPN"] = mpn
        return self.get_all("/api/company/part/", **params)

    def manufacturer_parts(self, mpn: str) -> list[dict]:
        return self.get_all("/api/company/part/manufacturer/", MPN=mpn, part_detail="true")

    def part(self, pk: int) -> dict:
        return self.get(f"/api/part/{pk}/")

    def search_parts(self, query: str, limit: int = 20) -> list[dict]:
        return _results(self.get("/api/part/", search=query, limit=limit, active="true"))

    def stock_for_part(self, pk: int) -> list[dict]:
        rows = self.get_all("/api/stock/", part=pk, in_stock="true", location_detail="true")
        return [
            {
                "stock_item": r.get("pk"),
                "quantity": _num(r.get("quantity")),
                "location": (r.get("location_detail") or {}).get("pathstring"),
                "batch": r.get("batch") or None,
            }
            for r in rows
        ]

    def part_summary(self, part: dict, with_stock_items: bool = False) -> dict:
        out = {
            "part_id": part.get("pk"),
            "name": part.get("name"),
            "description": part.get("description"),
            "keywords": part.get("keywords"),
            "in_stock": _num(part.get("total_in_stock", part.get("in_stock"))),
            "available": _num(part.get("unallocated_stock", part.get("in_stock"))),
            "url": f"{self.url}/web/part/{part.get('pk')}/",
        }
        if with_stock_items:
            out["stock_items"] = self.stock_for_part(part["pk"])
        return out

    def find(self, *, sku: str | None = None, mpn: str | None = None, query: str | None = None) -> list[dict]:
        """Return matching parts, best evidence first, each tagged with how it matched."""
        found: dict[int, dict] = {}

        def add(part_id: int, how: str, extra: dict | None = None):
            if part_id in found:
                found[part_id]["matched_by"].append(how)
                return
            summary = self.part_summary(self.part(part_id), with_stock_items=True)
            summary["matched_by"] = [how]
            if extra:
                summary.update(extra)
            found[part_id] = summary

        if sku:
            for sp in self.supplier_parts(sku=sku):
                if sp.get("SKU", "").upper() == sku.upper():
                    add(sp["part"], "tme_symbol", {"sku": sp.get("SKU"), "mpn": sp.get("MPN")})
        if mpn:
            target = normalize_mpn(mpn)
            for mp in self.manufacturer_parts(mpn):
                if normalize_mpn(mp.get("MPN", "")) == target:
                    add(mp["part"], "mpn", {"mpn": mp.get("MPN")})
            for sp in self.supplier_parts(mpn=mpn):
                add(sp["part"], "mpn", {"sku": sp.get("SKU"), "mpn": sp.get("MPN")})
            # parts named after their MPN
            for p in self.search_parts(mpn, limit=10):
                if normalize_mpn(p.get("name", "")) == target:
                    add(p["pk"], "name=mpn")
        if query:
            for p in self.search_parts(query, limit=10):
                add(p["pk"], "search")
        return list(found.values())

    def locations(self) -> list[dict]:
        return [
            {"id": r["pk"], "path": r.get("pathstring") or r.get("name"), "items": r.get("items")}
            for r in self.get_all("/api/stock/location/")
        ]

    def categories(self) -> list[dict]:
        return [
            {"id": r["pk"], "path": r.get("pathstring") or r.get("name"), "parts": r.get("part_count")}
            for r in self.get_all("/api/part/category/")
        ]

    # -------------------------------------------------------------- receive
    def add_attribution_note(self, model_type: str, model_id: int) -> bool:
        """Store the TME attribution as a note on a record (InvenTree 1.7+: separate Note model).

        Returns True if a note was created, False if the record already had it.
        """
        rows = _results(self.get("/api/note/", model_type=model_type, model_id=model_id))
        if any(r.get("content") == TME_ATTRIBUTION for r in rows):
            return False
        self.request(
            "POST",
            "/api/note/",
            json={
                "model_type": model_type,
                "model_id": model_id,
                "title": ATTRIBUTION_NOTE_TITLE,
                "content": TME_ATTRIBUTION,
                "primary": not any(r.get("primary") for r in rows),  # don't take over the user's own primary note
            },
        )
        return True

    def _post_with_attribution(self, path: str, payload: dict, actions: list[str], what: str, model_type: str) -> Any:
        """POST a record that holds TME data and store the TME attribution with it.

        Older InvenTree versions have a `notes` field on the record. InvenTree 1.7 has no such
        field (DRF drops the unknown key without an error) and keeps notes in /api/note/, so the
        attribution is checked in the response and added as a note when it didn't arrive.
        If neither way works, the record is still created and the actions say so.
        """
        try:
            created = self.request("POST", path, json={**payload, "notes": TME_ATTRIBUTION})
        except InvenTreeError as e:
            if "notes" not in str(e):
                raise
            created = self.request("POST", path, json=payload)
        if isinstance(created, dict) and created.get("notes") == TME_ATTRIBUTION:
            return created
        try:
            if self.add_attribution_note(model_type, created["pk"]):
                actions.append(f"added TME attribution note to the {what}")
        except InvenTreeError as e:
            actions.append(f"TME attribution not stored on the {what}: {str(e)[:150]}")
        return created

    def receive_item(self, item: dict, *, tme_url: str | None = None) -> dict:
        """Create part / supplier part / manufacturer part when missing, then a stock item.

        qty 0 (or missing) creates the part cards only and books no stock, e.g. to prepare
        the parts of a BOM before they are bought.
        """
        sku = (item.get("tme_symbol") or "").strip()
        mpn = (item.get("mpn") or "").strip()
        qty = float(item.get("qty") or 0)
        actions: list[str] = []

        supplier = self.supplier_id(create=True)
        sp = None
        if sku:
            rows = [r for r in self.supplier_parts(sku=sku) if r.get("SKU", "").upper() == sku.upper()]
            sp = rows[0] if rows else None

        part_id = item.get("part_id") or (sp or {}).get("part")
        if not part_id and mpn:
            matches = self.find(mpn=mpn)
            part_id = matches[0]["part_id"] if matches else None
        if not part_id:
            name = item.get("name") or mpn or sku
            payload = {
                "name": name[:100],
                "description": (item.get("description") or name)[:250],
                "keywords": (item.get("keywords") or "")[:250],
                "component": True,
                "purchaseable": True,
                "active": True,
            }
            if item.get("category_id"):
                payload["category"] = int(item["category_id"])
            if sku or item.get("description"):  # content that came from TME
                part_id = self._post_with_attribution("/api/part/", payload, actions, "part", "part.part")["pk"]
            else:
                part_id = self.request("POST", "/api/part/", json=payload)["pk"]
            actions.append(f"created part {part_id} '{name}'")

        mp_id = None
        if mpn:
            target = normalize_mpn(mpn)
            for mp in self.manufacturer_parts(mpn):
                if mp.get("part") == part_id and normalize_mpn(mp.get("MPN", "")) == target:
                    mp_id = mp["pk"]
                    break
            if mp_id is None and item.get("manufacturer"):
                # Create the manufacturer part explicitly; passing manufacturer+MPN to the
                # supplier-part endpoint returns HTTP 500 on InvenTree 1.7.
                mfr = self.company(item["manufacturer"], manufacturer=True, create=True)
                mp_id = self.request(
                    "POST",
                    "/api/company/part/manufacturer/",
                    json={"part": part_id, "manufacturer": mfr, "MPN": mpn},
                )["pk"]
                actions.append(f"created manufacturer part {mp_id} ({item['manufacturer']} {mpn})")

        if sku and sp is None:
            payload = {
                "part": part_id,
                "supplier": supplier,
                "SKU": sku,
                "description": (item.get("description") or "")[:250],
                "link": tme_url or "",
                "active": True,
            }
            if mp_id:
                payload["manufacturer_part"] = mp_id
            sp = self._post_with_attribution("/api/company/part/", payload, actions, "supplier part", "company.supplierpart")
            actions.append(f"created supplier part {sp['pk']} (TME {sku})")

        if qty <= 0:
            actions.append("no stock booked (qty 0): part card only")
            return {"part_id": part_id, "supplier_part_id": (sp or {}).get("pk"), "actions": actions}

        stock_payload: dict[str, Any] = {"part": part_id, "quantity": qty}
        if sp:
            stock_payload["supplier_part"] = sp["pk"]
        if item.get("location_id"):
            stock_payload["location"] = int(item["location_id"])
        if item.get("unit_price") is not None:
            stock_payload["purchase_price"] = item["unit_price"]
            if item.get("currency"):
                stock_payload["purchase_price_currency"] = item["currency"]
        if item.get("batch"):
            stock_payload["batch"] = str(item["batch"])[:100]
        if item.get("notes"):
            stock_payload["notes"] = str(item["notes"])
        try:
            created = self.request("POST", "/api/stock/", json=stock_payload)
        except InvenTreeError as e:
            if "purchase_price_currency" not in str(e):
                raise
            # Currency not enabled on the server (INVENTREE_CURRENCY_CODES): keep the price in notes.
            stock_payload.pop("purchase_price_currency", None)
            stock_payload.pop("purchase_price", None)
            note = f"Purchase price {item.get('unit_price')} {item.get('currency')} per unit"
            stock_payload["notes"] = (stock_payload.get("notes", "") + "\n" + note).strip()
            created = self.request("POST", "/api/stock/", json=stock_payload)
            actions.append(f"currency {item.get('currency')} not enabled in InvenTree; price saved in notes")
        created = created[0] if isinstance(created, list) else created
        actions.append(f"added stock item {created.get('pk')} qty {qty:g}")
        return {"part_id": part_id, "supplier_part_id": (sp or {}).get("pk"), "actions": actions}


def keywords_for(value: str, package: str, kind: str) -> str:
    words = [w for w in (value, package, kind) if w]
    return re.sub(r"\s+", " ", " ".join(words)).strip()
