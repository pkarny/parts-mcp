"""TME client + tools against a mock of the v2 API (shapes from developers.tme.eu/openapi.json)."""

import base64
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from parts_mcp import server
from parts_mcp.tme import TmeClient

CATALOG = {
    "NTR4101PT1G": {"mpns": ["NTR4101PT1G"], "mfr": "ONSEMI", "min": 5, "mult": 5, "stock": 7461,
                    "tiers": [(5, 0.89), (25, 0.55), (100, 0.31)], "status": []},
    "RC0603FR-07100KL": {"mpns": ["RC0603FR-07100KL"], "mfr": "YAGEO", "min": 100, "mult": 100, "stock": 50000,
                         "tiers": [(100, 0.03), (500, 0.012), (1000, 0.008)], "status": []},
    "RC0603FR-07100KL-R": {"mpns": ["RC0603FR-07100KL"], "mfr": "YAGEO", "min": 5000, "mult": 5000, "stock": 200000,
                           "tiers": [(5000, 0.002)], "status": []},
    "DMG2305UX-7": {"mpns": ["DMG2305UX-7"], "mfr": "DIODES", "min": 1, "mult": 1, "stock": 38,
                    "tiers": [(1, 1.5), (10, 1.1)], "status": ["HARDLY_AVAILABLE"]},
    "BQ21040DBVR": {"mpns": ["BQ21040DBVR"], "mfr": "TEXAS INSTRUMENTS", "min": 1, "mult": 1, "stock": 900,
                    "tiers": [(1, 4.2), (10, 3.5)], "status": []},
}
calls = []


def product_json(sym):
    c = CATALOG[sym]
    return {"symbol": sym, "manufacturer_symbols": c["mpns"], "manufacturer": {"id": 1, "name": c["mfr"]},
            "description": f"desc {sym}", "category": {"id": 2, "name": "cat"}, "minimal_amount": c["min"],
            "multiples": c["mult"], "product_status": c["status"], "unit": {"short_name": "pcs"},
            "packing": {"elements": [{"id": "x", "translation": "tape", "amount": c["mult"]}]}}


def handler(request: httpx.Request) -> httpx.Response:
    calls.append(request)
    path = request.url.path
    if path == "/auth/token":
        expected = "Basic " + base64.b64encode(b"tok:sec").decode()
        assert request.headers["Authorization"] == expected
        assert parse_qs(request.content.decode())["grant_type"] == ["client_credentials"]
        return httpx.Response(200, json={"access_token": "abc", "token_type": "Bearer", "expires_in": 300, "refresh_token": "r"})
    assert request.headers["Authorization"] == "Bearer abc"
    assert request.headers["Accept-Language"] == "en"
    q = parse_qs(request.url.query.decode())
    assert q["country"] == ["PL"]
    for key in ("symbols[]", "mpns[]", "amounts[]"):
        if len(q.get(key, [])) > 50:
            return httpx.Response(400, json={"status": "E_INPUT", "message": "too many"})
    if path == "/products":
        if "symbols[]" in q:
            syms = [s for s in q["symbols[]"] if s in CATALOG]
        else:
            wanted = set(q["mpns[]"])
            syms = [s for s, c in CATALOG.items() if wanted & set(c["mpns"])]
        return httpx.Response(200, json={"status": "OK", "data": {"elements": [product_json(s) for s in syms]}})
    if path == "/products/data":
        assert "amounts[]" not in q or "delivery" in q["scope[]"]
        els = []
        for s in q["symbols[]"]:
            if s in CATALOG:
                c = CATALOG[s]
                els.append({"symbol": s, "stock_quantity": c["stock"], "unit": {"short_name": "pcs"},
                            "prices": {"elements": [{"amount": a, "price": p, "special": False} for a, p in c["tiers"]],
                                       "tax": {"type": "VAT", "rate": "23"}, "currency": q["currency"][0], "type": "NET"}})
        return httpx.Response(200, json={"status": "OK", "data": {"elements": els}})
    if path == "/products/search":
        phrase = q["phrase"][0].upper()
        syms = [s for s, c in CATALOG.items() if any(phrase[:6] in m for m in c["mpns"])]
        return httpx.Response(200, json={"status": "OK", "data": {
            "products": {"elements": [product_json(s) for s in syms]},
            "counters": {"pages": 1, "count": len(syms), "page": 1}}})
    if path == "/products/parameters":
        return httpx.Response(200, json={"status": "OK", "data": {"elements": [
            {"symbol": s, "parameters": {"elements": [{"id": 1, "name": "Resistance", "values": [{"id": 9, "value": "100kΩ"}]}]}}
            for s in q["symbols[]"]]}})
    return httpx.Response(404, json={"status": "E_NOT_FOUND", "message": path})


@pytest.fixture(autouse=True)
def mock_tme(monkeypatch):
    calls.clear()
    client = TmeClient("tok", "sec", country="PL", language="en", currency="PLN", min_interval=0,
                       transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_tme", client)
    yield client


def test_lookup_mpns_exact_fuzzy_missing():
    res = server.tme_lookup_mpns(["RC0603FR-07100KL", "ntr4101pt1g", "BQ21040", "NOPE-123"])
    r = res["results"]
    assert r["RC0603FR-07100KL"]["status"] == "exact"
    assert {c["symbol"] for c in r["RC0603FR-07100KL"]["candidates"]} == {"RC0603FR-07100KL", "RC0603FR-07100KL-R"}
    assert r["ntr4101pt1g"]["status"] == "exact"  # case-insensitive
    assert r["BQ21040"]["status"] == "fuzzy"
    assert r["NOPE-123"]["status"] == "not_found"
    cand = r["ntr4101pt1g"]["candidates"][0]
    assert cand["stock"] == 7461 and cand["tiers"][0] == {"from": 5, "price": 0.89, "special": False}
    assert res["summary"] == {"exact": 2, "fuzzy": 1, "not_found": 1}


def test_quote_end_to_end():
    res = server.tme_quote([
        {"symbol": "NTR4101PT1G", "qty": 3, "ref": "Q1-Q3"},
        {"symbol": "RC0603FR-07100KL", "qty": 14},
        {"symbol": "DMG2305UX-7", "qty": 40},
        {"symbol": "XXX", "qty": 1},
    ])
    lines = {l["symbol"]: l for l in res["lines"]}
    assert lines["NTR4101PT1G"]["order_qty"] == 5 and lines["NTR4101PT1G"]["line_total"] == 4.45
    assert lines["RC0603FR-07100KL"]["order_qty"] == 100
    assert "STOCK_SHORT_38" in lines["DMG2305UX-7"]["flags"]
    assert lines["XXX"]["flags"] == ["UNKNOWN_SYMBOL"]
    assert set(res["needs_attention"]) == {"DMG2305UX-7", "XXX"}
    assert res["currency"] == "PLN" and res["price_type"] == "NET"
    assert res["total"] == round(4.45 + 3.0 + 40 * 1.1, 2)


def test_batching_over_50():
    syms = list(CATALOG) * 30  # 150 entries, 5 unique -> deduped, 1 call
    server.tme_prices_stock(syms)
    data_calls = [c for c in calls if c.url.path == "/products/data"]
    assert len(data_calls) == 1
    many = [f"S{i}" for i in range(120)]
    server.tme_products(symbols=many)
    prod_calls = [c for c in calls if c.url.path == "/products"]
    assert len(prod_calls) == 3


def test_parameters_flatten():
    res = server.tme_parameters(["RC0603FR-07100KL"])
    assert res["parameters"]["RC0603FR-07100KL"] == {"Resistance": "100kΩ"}


def test_export_quickbuy(tmp_path, monkeypatch):
    monkeypatch.setattr(server.S, "export_dir", tmp_path)
    r1 = server.tme_export_quickbuy([{"symbol": "NTR4101PT1G", "qty": 5}, {"symbol": "NTR4101PT1G", "order_qty": 5},
                                     {"symbol": "X", "qty": 0}], "necklace v1", review_rows=[{"symbol": "NTR4101PT1G", "refs": ["Q1", "Q2"]}])
    assert open(r1["quickbuy_file"]).read() == "NTR4101PT1G;10\n"
    assert r1["quickbuy_file"].endswith("necklace-v1.csv")
    assert "Q1, Q2" in open(r1["review_file"]).read()
    assert "not for upload" in r1["note"]
    r2 = server.tme_export_quickbuy([{"symbol": "A", "qty": 1}], "necklace v1")
    assert r2["quickbuy_file"] != r1["quickbuy_file"]  # never overwrites


def test_export_quickbuy_matches_tme_cart_export_byte_for_byte(tmp_path, monkeypatch):
    """tests/data/tme_quickbuy_example.csv is TME's own cart export (Quick Buy cart -> CSV export)
    of three products: `SYMBOL;QTY`, LF, no header, no BOM."""
    example = (Path(__file__).parent / "data" / "tme_quickbuy_example.csv").read_bytes()
    monkeypatch.setattr(server.S, "export_dir", tmp_path)
    res = server.tme_export_quickbuy(
        [{"symbol": "CL10A105KB8NNNC", "qty": 100}, {"symbol": "CL10A106MQ8NNNC", "qty": 50},
         {"symbol": "KPTF-1616RGBC13", "qty": 50}], "example")
    assert Path(res["quickbuy_file"]).read_bytes() == example


def test_token_refresh_on_401(mock_tme):
    state = {"n": 0}

    def flaky(request):
        if request.url.path == "/products" and state["n"] == 0:
            state["n"] += 1
            return httpx.Response(401, json={"status": "E_AUTH", "message": "expired"})
        return handler(request)

    mock_tme._http = httpx.Client(transport=httpx.MockTransport(flaky))
    out = server.tme_products(symbols=["BQ21040DBVR"])
    assert out["products"][0]["symbol"] == "BQ21040DBVR"
    assert sum(1 for c in calls if c.url.path == "/auth/token") == 2
