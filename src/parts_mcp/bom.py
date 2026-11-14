"""BOM reading and consolidation: KiCad netlists (.net), schematics (.kicad_sch via
kicad-cli), and CSV BOM exports."""

from __future__ import annotations

import csv
import io
import math
import re
import subprocess
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .tme import normalize_mpn

# ------------------------------------------------------------- s-expressions
_TOKEN = re.compile(r'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))')


def parse_sexpr(text: str) -> list:
    stack: list[list] = [[]]
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            if text[pos:].strip() == "":
                break
            raise ValueError(f"s-expression parse error at {pos}")
        pos = m.end()
        if m.group(1):
            stack.append([])
        elif m.group(2):
            done = stack.pop()
            stack[-1].append(done)
        elif m.group(3) is not None:
            raw = m.group(3)
            stack[-1].append(re.sub(r"\\(.)", r"\1", raw) if "\\" in raw else raw)
        elif m.group(4) is not None:
            stack[-1].append(m.group(4))
    return stack[0]


def _find(node: list, name: str) -> list | None:
    for child in node:
        if isinstance(child, list) and child and child[0] == name:
            return child
    return None


def _find_all(node: list, name: str) -> list[list]:
    return [c for c in node if isinstance(c, list) and c and c[0] == name]


def _val(node: list | None, default: str = "") -> str:
    if node and len(node) > 1 and isinstance(node[1], str):
        return node[1]
    return default


# ------------------------------------------------------------ field aliases
def _norm_key(k: str) -> str:
    return re.sub(r"[^a-z0-9]", "", k.lower())


MPN_KEYS = {"mpn", "mfrpn", "mfrpartnumber", "manufacturerpartnumber", "manufacturerpn", "partnumber", "mpn1", "mfgpn"}
MFR_KEYS = {"manufacturer", "mfr", "mfg", "manufacturername", "mfrname"}
TME_KEYS = {"tme", "tmesymbol", "tmepn", "tmepartnumber", "tmeno", "tmesku", "tmeorder"}
DESC_KEYS = {"description", "desc"}
QTY_KEYS = {"qty", "quantity", "qnty", "count"}
REF_KEYS = {"reference", "references", "ref", "refs", "designator", "designators"}
VALUE_KEYS = {"value", "val"}
FP_KEYS = {"footprint", "package", "fp"}
DNP_KEYS = {"dnp", "donotpopulate", "dnf", "excludefrombom"}


def _pick(fields: dict[str, str], keys: set[str]) -> str:
    for k, v in fields.items():
        if _norm_key(k) in keys and str(v).strip() not in ("", "~"):
            return str(v).strip()
    return ""


# --------------------------------------------------------------- parsing
def components_from_netlist(text: str) -> list[dict]:
    root = parse_sexpr(text)
    export = root[0] if root and isinstance(root[0], list) else root
    comps_node = _find(export, "components") or []
    comps = []
    for comp in _find_all(comps_node, "comp"):
        fields: dict[str, str] = {}
        fnode = _find(comp, "fields")
        if fnode:
            for f in _find_all(fnode, "field"):
                name = _val(_find(f, "name"))
                value = next((x for x in f[1:] if isinstance(x, str)), "")
                if name:
                    fields[name] = value
        flags = set()
        for prop in _find_all(comp, "property"):
            pname = _val(_find(prop, "name"))
            pval = _val(_find(prop, "value"), "")
            if pname:
                fields.setdefault(pname, pval)
                if _norm_key(pname) in DNP_KEYS and pval.lower() not in ("no", "false", "0"):
                    flags.add(_norm_key(pname))
        comps.append(
            {
                "ref": _val(_find(comp, "ref")),
                "value": _val(_find(comp, "value")),
                "footprint": _val(_find(comp, "footprint")),
                "fields": fields,
                "flags": flags,
            }
        )
    return comps


def components_from_csv(text: str) -> list[dict]:
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    comps = []
    for row in reader:
        row = {k: (v or "").strip() for k, v in row.items() if k}
        refs_raw = _pick(row, REF_KEYS)
        refs = [r for r in re.split(r"[\s,;]+", refs_raw) if r]
        qty_raw = _pick(row, QTY_KEYS)
        qty = int(float(qty_raw)) if qty_raw.replace(".", "", 1).isdigit() else len(refs) or 1
        flags = set()
        dnp = _pick(row, DNP_KEYS)
        if dnp and dnp.lower() not in ("no", "false", "0"):
            flags.add("dnp")
        base = {
            "value": _pick(row, VALUE_KEYS),
            "footprint": _pick(row, FP_KEYS),
            "fields": row,
            "flags": flags,
        }
        if refs and len(refs) == qty:
            comps.extend({**base, "ref": r} for r in refs)
        else:
            # quantity column without matching refs: one pseudo component per unit
            label = refs_raw or base["value"] or "?"
            comps.extend({**base, "ref": f"{label}#{i + 1}"} for i in range(max(qty, 1)))
    return comps


def export_netlist_with_kicad_cli(sch: Path, kicad_cli: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.net"
        cmd = [kicad_cli, "sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(out), str(sch)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
        except FileNotFoundError as e:
            raise RuntimeError(f"kicad-cli not found at {kicad_cli}; set KICAD_CLI") from e
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"kicad-cli failed: {e.stderr or e.stdout}") from e
        return out.read_text(encoding="utf-8")


def components_from_kicad_sch(text: str) -> list[dict]:
    """Direct schematic parse (single sheet). Used when kicad-cli is unavailable."""
    root = parse_sexpr(text)
    sch = root[0] if root and isinstance(root[0], list) else root
    if _find_all(sch, "sheet"):
        raise ValueError("hierarchical schematic: install KiCad (kicad-cli) or export a netlist/BOM")
    comps: dict[str, dict] = {}
    for sym in _find_all(sch, "symbol"):
        if not _find(sym, "lib_id"):
            continue
        props = {}
        for prop in _find_all(sym, "property"):
            if len(prop) >= 3 and isinstance(prop[1], str) and isinstance(prop[2], str):
                props[prop[1]] = prop[2]
        ref = props.get("Reference", "")
        inst = _find(sym, "instances")
        if inst:  # KiCad 7+: the reference that counts is in the instance path
            for proj in _find_all(inst, "project"):
                for p in _find_all(proj, "path"):
                    ref = _val(_find(p, "reference"), ref)
        flags = set()
        if _val(_find(sym, "in_bom"), "yes") == "no":
            flags.add("excludefrombom")
        if _val(_find(sym, "dnp"), "no") == "yes":
            flags.add("dnp")
        if ref and ref not in comps:  # multi-unit symbols appear once per unit
            comps[ref] = {
                "ref": ref,
                "value": props.get("Value", ""),
                "footprint": props.get("Footprint", ""),
                "fields": props,
                "flags": flags,
            }
    return list(comps.values())


def read_components(path: Path, kicad_cli: str) -> list[dict]:
    suffix = path.suffix.lower()
    if suffix == ".kicad_sch":
        if Path(kicad_cli).exists():
            return components_from_netlist(export_netlist_with_kicad_cli(path, kicad_cli))
        return components_from_kicad_sch(path.read_text(encoding="utf-8"))
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if suffix in (".net", ".xml") or text.lstrip().startswith("(export"):
        return components_from_netlist(text)
    if suffix in (".csv", ".tsv", ".txt"):
        return components_from_csv(text)
    raise ValueError(f"unsupported BOM file type: {path.name} (use .net, .kicad_sch or .csv)")


# ------------------------------------------------------------ classifying
EXCLUDE_FP = re.compile(
    r"(^|:)(TestPoint|MountingHole|Fiducial|NetTie|Symbol|Logo)|ContactPad|TestPoint_Pad|SolderWirePad|SolderJumper",
    re.I,
)
EXCLUDE_REF = re.compile(r"^(#|TP\d|H\d|MH\d|FID\d|NT\d|LOGO|G\d)", re.I)
PACKAGE = re.compile(
    r"(?<![0-9])(0201|0402|0603|0805|1206|1210|2010|2512)(?![0-9])|"
    r"(SOT-?\d+(?:-\d+)?|SOD-?\d+\w*|SC-?\d+(?:-\d+)?|DFN[-\w.]*|QFN[-\w.]*|SOIC-?\d+|TSSOP-?\d+|MSOP-?\d+|"
    r"SMA|SMB|SMC|TO-?\d+\w*|DO-?\d+\w*)",
    re.I,
)


def kind_of(ref: str) -> str:
    prefix = re.match(r"[A-Za-z]+", ref or "")
    p = prefix.group(0).upper() if prefix else ""
    if p in ("R", "RN", "C", "L", "FB"):
        return "passive"
    if p in ("D", "LED", "Q", "TVS", "ZD"):
        return "semi"
    if p in ("U", "IC", "M", "MOD"):
        return "ic"
    if p in ("Y", "X", "XTAL"):
        return "crystal"
    if p in ("J", "P", "CN", "CONN", "SW", "S", "BT", "F", "K", "JP"):
        return "mech"
    return "other"


def package_of(footprint: str, value: str = "") -> str:
    m = PACKAGE.search(footprint or "") or PACKAGE.search(value or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2)).upper()


def spares(kind: str, package: str, need: int, policy: str = "default") -> int:
    if policy == "none" or need <= 0:
        return 0
    if kind == "passive":
        if package in ("0201", "0402", "0603"):
            return max(10, math.ceil(need * 0.2))
        return max(5, math.ceil(need * 0.1))
    if kind == "semi":
        return max(2, math.ceil(need * 0.1))
    if kind in ("ic", "crystal", "mech"):
        return 1 if need < 10 else math.ceil(need * 0.1)
    return 1 if need < 10 else math.ceil(need * 0.05)


def _natural(ref: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", ref)]


# ----------------------------------------------------------- consolidating
def consolidate(sources: list[dict], spare_policy: str = "default") -> dict[str, Any]:
    """sources: [{"label": str, "boards": int, "components": [...]}]"""
    lines: "OrderedDict[str, dict]" = OrderedDict()
    excluded: list[dict] = []
    for src in sources:
        boards = int(src.get("boards", 1))
        label = src["label"]
        for c in src["components"]:
            ref, fp, value, fields = c["ref"], c["footprint"], c["value"], c["fields"]
            reason = None
            if c["flags"]:
                reason = ",".join(sorted(c["flags"]))
            elif not fp and not _pick(fields, MPN_KEYS | TME_KEYS):
                reason = "no footprint (virtual symbol)"
            elif EXCLUDE_REF.match(ref) or EXCLUDE_FP.search(fp):
                reason = "test point / pad / mechanical footprint"
            if reason:
                excluded.append({"source": label, "ref": ref, "value": value, "footprint": fp, "reason": reason})
                continue
            mpn = _pick(fields, MPN_KEYS)
            tme = _pick(fields, TME_KEYS)
            if mpn:
                key = "MPN:" + normalize_mpn(mpn)
            elif tme:
                key = "TME:" + tme.upper()
            elif kind_of(ref) == "mech" and fp:
                # connector values are usually labels ("XIAO left: D0-D6"): group by footprint
                key = "FP:" + fp.split(":")[-1].upper()
            else:
                key = "GEN:" + value.strip().upper() + "|" + (package_of(fp, value) or fp.split(":")[-1].upper())
            line = lines.get(key)
            if line is None:
                line = lines[key] = {
                    "key": key,
                    "mpn": mpn,
                    "manufacturer": _pick(fields, MFR_KEYS),
                    "tme": tme,
                    "value": value,
                    "footprint": fp,
                    "package": package_of(fp, value),
                    "description": _pick(fields, DESC_KEYS),
                    "kind": kind_of(ref),
                    "refs": [],
                    "per_source": {},
                    "need": 0,
                }
            line["refs"].append(f"{label}:{ref}" if len(sources) > 1 else ref)
            line["per_source"][label] = line["per_source"].get(label, 0) + boards
            line["need"] += boards
            for k_src, k_dst in ((MFR_KEYS, "manufacturer"), (TME_KEYS, "tme"), (DESC_KEYS, "description")):
                if not line[k_dst]:
                    line[k_dst] = _pick(fields, k_src)

    out = []
    for line in lines.values():
        line["refs"] = sorted(line["refs"], key=_natural)
        line["spares"] = spares(line["kind"], line["package"], line["need"], spare_policy)
        line["suggested_qty"] = line["need"] + line["spares"]
        out.append(line)
    out.sort(key=lambda l: (l["kind"], l["refs"][0] if l["refs"] else ""))
    return {
        "lines": out,
        "excluded": excluded,
        "summary": {
            "lines": len(out),
            "parts_needed": sum(l["need"] for l in out),
            "with_mpn": sum(1 for l in out if l["mpn"]),
            "with_tme_symbol": sum(1 for l in out if l["tme"]),
            "generic": sum(1 for l in out if not l["mpn"] and not l["tme"]),
            "excluded": len(excluded),
        },
    }
