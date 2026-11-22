"""TME attribution stored with the records created by inv_receive (no real InvenTree needed).

InvenTree 1.7 has no `notes` field on parts and supplier parts: notes live in /api/note/.
Older versions echo a `notes` field in the POST response.
"""

import json

import httpx

from parts_mcp.inventree import TME_ATTRIBUTION, InvenTreeClient


def make_client(*, reject_notes_on: str | None = None, legacy_notes_field: bool = False,
                existing_notes: list[dict] | None = None, notes_api_status: int = 201):
    posts: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if method == "GET" and path == "/api/company/":
            row = {"pk": 1, "name": "TME", "is_supplier": True, "is_manufacturer": False}
            return httpx.Response(200, json={"results": [row], "next": None})
        if method == "GET" and path == "/api/note/":
            return httpx.Response(200, json={"results": existing_notes or [], "next": None})
        if method == "GET":
            return httpx.Response(200, json={"results": [], "next": None})
        body = json.loads(request.content)
        if path == reject_notes_on and "notes" in body:
            return httpx.Response(400, json={"notes": ["This field may not be set."]})
        if path == "/api/note/" and notes_api_status >= 400:
            return httpx.Response(notes_api_status, json={"detail": "You do not have permission to perform this action."})
        posts.append((path, body))
        pk = {"/api/part/": 10, "/api/company/part/": 20, "/api/stock/": 30, "/api/note/": 40}[path]
        created = {"pk": pk}
        if legacy_notes_field and "notes" in body:
            created["notes"] = body["notes"]
        return httpx.Response(201, json=created)

    client = InvenTreeClient(
        "http://inventree.test", "token", allow_write=True, transport=httpx.MockTransport(handler)
    )
    return client, posts


ITEM = {"tme_symbol": "TEST-100K", "description": "Resistor 100k 0603 1%", "qty": 100}


def note_posts(posts):
    return [b for p, b in posts if p == "/api/note/"]


def test_part_and_supplier_part_get_attribution_note():
    client, posts = make_client()
    res = client.receive_item(dict(ITEM))
    notes = note_posts(posts)
    assert [(n["model_type"], n["model_id"]) for n in notes] == [("part.part", 10), ("company.supplierpart", 20)]
    assert all(n["content"] == TME_ATTRIBUTION and n["primary"] is True for n in notes)
    assert all(b.get("notes") is None for p, b in posts if p == "/api/stock/")  # stock item holds no TME text
    assert res["supplier_part_id"] == 20
    assert sum("TME attribution note" in a for a in res["actions"]) == 2
    assert "Data powered by TME.eu Data" in TME_ATTRIBUTION


def test_older_inventree_with_notes_field_needs_no_note():
    client, posts = make_client(legacy_notes_field=True)
    client.receive_item(dict(ITEM))
    bodies = dict(posts)
    assert bodies["/api/part/"]["notes"] == TME_ATTRIBUTION
    assert bodies["/api/company/part/"]["notes"] == TME_ATTRIBUTION
    assert note_posts(posts) == []


def test_existing_primary_note_is_not_taken_over():
    existing = [{"pk": 5, "primary": True, "content": "my own notes"}]
    client, posts = make_client(existing_notes=existing)
    client.receive_item(dict(ITEM))
    assert all(n["primary"] is False for n in note_posts(posts))


def test_attribution_note_is_not_duplicated():
    existing = [{"pk": 5, "primary": True, "content": TME_ATTRIBUTION}]
    client, posts = make_client(existing_notes=existing)
    assert client.add_attribution_note("part.part", 10) is False
    assert note_posts(posts) == []


def test_qty_zero_creates_part_cards_without_stock():
    client, posts = make_client()
    res = client.receive_item({**ITEM, "qty": 0})
    assert [p for p, _ in posts] == ["/api/part/", "/api/note/", "/api/company/part/", "/api/note/"]  # no /api/stock/
    assert res["supplier_part_id"] == 20
    assert any("no stock booked" in a for a in res["actions"])


def test_part_without_tme_data_gets_no_attribution():
    client, posts = make_client()
    client.receive_item({"name": "Hand-made adapter", "qty": 1})
    assert "notes" not in dict(posts)["/api/part/"]
    assert note_posts(posts) == []


def test_rejected_notes_field_still_gets_note_and_delivery_goes_on():
    client, posts = make_client(reject_notes_on="/api/company/part/")
    res = client.receive_item(dict(ITEM))
    assert "notes" not in dict(posts)["/api/company/part/"]
    assert ("company.supplierpart", 20) in [(n["model_type"], n["model_id"]) for n in note_posts(posts)]
    assert any("added stock item" in a for a in res["actions"])


def test_note_failure_does_not_break_delivery():
    client, posts = make_client(notes_api_status=403)
    res = client.receive_item(dict(ITEM))
    assert any("attribution not stored" in a for a in res["actions"])
    assert any("added stock item" in a for a in res["actions"])
