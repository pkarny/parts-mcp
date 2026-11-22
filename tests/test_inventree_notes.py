"""TME attribution in notes of records created by inv_receive (no real InvenTree needed)."""

import json

import httpx

from parts_mcp.inventree import TME_ATTRIBUTION, InvenTreeClient


def make_client(*, reject_notes_on: str | None = None):
    posts: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if method == "GET" and path == "/api/company/":
            row = {"pk": 1, "name": "TME", "is_supplier": True, "is_manufacturer": False}
            return httpx.Response(200, json={"results": [row], "next": None})
        if method == "GET":
            return httpx.Response(200, json={"results": [], "next": None})
        body = json.loads(request.content)
        if path == reject_notes_on and "notes" in body:
            return httpx.Response(400, json={"notes": ["This field may not be set."]})
        posts.append((path, body))
        pk = {"/api/part/": 10, "/api/company/part/": 20, "/api/stock/": 30}[path]
        return httpx.Response(201, json={"pk": pk})

    client = InvenTreeClient(
        "http://inventree.test", "token", allow_write=True, transport=httpx.MockTransport(handler)
    )
    return client, posts


ITEM = {"tme_symbol": "TEST-100K", "description": "Resistor 100k 0603 1%", "qty": 100}


def test_part_and_supplier_part_get_attribution():
    client, posts = make_client()
    res = client.receive_item(dict(ITEM))
    bodies = dict(posts)
    assert bodies["/api/part/"]["notes"] == TME_ATTRIBUTION
    assert bodies["/api/company/part/"]["notes"] == TME_ATTRIBUTION
    assert "notes" not in bodies["/api/stock/"]  # stock item holds no TME text
    assert res["supplier_part_id"] == 20
    assert "Data powered by TME.eu Data" in TME_ATTRIBUTION


def test_part_without_tme_data_gets_no_attribution():
    client, posts = make_client()
    client.receive_item({"name": "Hand-made adapter", "qty": 1})
    assert "notes" not in dict(posts)["/api/part/"]


def test_rejected_notes_do_not_break_delivery():
    client, posts = make_client(reject_notes_on="/api/company/part/")
    res = client.receive_item(dict(ITEM))
    bodies = dict(posts)
    assert bodies["/api/part/"]["notes"] == TME_ATTRIBUTION
    assert "notes" not in bodies["/api/company/part/"]
    assert any("attribution not stored" in a for a in res["actions"])
    assert any("added stock item" in a for a in res["actions"])
