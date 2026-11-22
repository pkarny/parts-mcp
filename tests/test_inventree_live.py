"""Integration test against a real (throwaway) InvenTree instance.

Run with: INVENTREE_TEST_URL=http://127.0.0.1:8000 INVENTREE_TEST_TOKEN=... pytest tests/test_inventree_live.py
"""

import os
import uuid

import pytest

from parts_mcp import server
from parts_mcp.inventree import TME_ATTRIBUTION, InvenTreeClient, InvenTreeError

URL = os.environ.get("INVENTREE_TEST_URL")
TOKEN = os.environ.get("INVENTREE_TEST_TOKEN")
pytestmark = pytest.mark.skipif(not (URL and TOKEN), reason="no test InvenTree instance")


@pytest.fixture
def rw(monkeypatch):
    client = InvenTreeClient(URL, TOKEN, allow_write=True)
    monkeypatch.setattr(server, "_inv", client)
    return client


def test_readonly_blocks_writes():
    ro = InvenTreeClient(URL, TOKEN, allow_write=False)
    with pytest.raises(InvenTreeError):
        ro.request("POST", "/api/company/", json={"name": "x"})
    assert ro.info()["write_enabled"] is False


def test_receive_then_find_then_check_bom(rw):
    tag = uuid.uuid4().hex[:6].upper()
    sym, mpn = f"TEST-{tag}", f"MPN-{tag}"
    loc = rw.request("POST", "/api/stock/location/", json={"name": f"Drawer {tag}"})["pk"]

    item = {"tme_symbol": sym, "mpn": mpn, "manufacturer": "ACME", "description": "100k 0603 1% test",
            "qty": 100, "location_id": loc, "unit_price": 0.03, "currency": "PLN", "batch": "TME-ORDER-1",
            "value": "100k", "package": "0603", "kind": "passive"}
    dry = server.inv_receive([item], confirm=False)
    assert dry["dry_run"] and dry["plan"][0]["will_create_part"] is True

    done = server.inv_receive([item], confirm=True)
    assert "error" not in done, done
    res = done["results"][0]
    assert any("created part" in a for a in res["actions"])
    assert any("created supplier part" in a for a in res["actions"])

    # TME attribution must really be stored by this InvenTree version (TME API terms 8.7, 8.8).
    # InvenTree 1.7 keeps notes in /api/note/ (parts and supplier parts have no `notes` field).
    assert not any("attribution not stored" in a for a in res["actions"]), res["actions"]
    for model_type, model_id in (("part.part", res["part_id"]), ("company.supplierpart", res["supplier_part_id"])):
        notes = rw.get("/api/note/", model_type=model_type, model_id=model_id)
        rows = notes["results"] if isinstance(notes, dict) else notes
        assert any(n["content"] == TME_ATTRIBUTION for n in rows), f"{model_type} {model_id} lacks the TME attribution"

    # second delivery of the same symbol reuses part + supplier part
    again = server.inv_receive([{**item, "qty": 50}], confirm=True)["results"][0]
    assert again["part_id"] == res["part_id"]
    assert not any("created" in a for a in again["actions"])

    by_sku = server.inv_find(tme_symbol=sym)["parts"]
    assert by_sku[0]["in_stock"] == 150 and "tme_symbol" in by_sku[0]["matched_by"]
    assert by_sku[0]["stock_items"][0]["location"] == f"Drawer {tag}"
    by_mpn = server.inv_find(mpn=mpn.lower())["parts"]
    assert by_mpn and by_mpn[0]["part_id"] == res["part_id"]

    # manufacturer part was created via supplier part (manufacturer + MPN)
    mps = rw.manufacturer_parts(mpn)
    assert mps and mps[0]["part"] == res["part_id"]

    check = server.inv_check_bom([
        {"key": "a", "mpn": mpn, "need": 40, "spares": 10},
        {"key": "b", "mpn": mpn, "need": 200, "spares": 10},
        {"key": "c", "mpn": "UNKNOWN-XYZ-" + tag, "need": 5, "spares": 1},
        {"key": "d", "value": "100k", "package": "0603", "need": 2, "spares": 10},
    ])
    lines = {l["key"]: l for l in check["lines"]}
    assert lines["a"]["suggested_buy"] == 0 and lines["a"]["status"] == "exact"
    assert lines["b"]["suggested_buy"] == 200 - 150 + 10
    assert lines["c"]["status"] == "none" and lines["c"]["suggested_buy"] == 6
    assert lines["d"]["status"] == "candidates" and lines["d"]["suggested_buy"] is None

    structure = server.inv_structure()
    assert any(l["id"] == loc for l in structure["locations"])
