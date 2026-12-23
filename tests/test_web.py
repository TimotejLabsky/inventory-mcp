"""The web pages, in-process, as the reverse proxy would call them."""

from __future__ import annotations

import html
import json
import re
from datetime import date, timedelta
from pathlib import Path

import anyio
import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventory_mcp import approvals, db, server, store

EVIL = "<script>alert(1)</script>"
SAME = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def web(db_file: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WEB_UI_USER_HEADER", "Remote-User")
    monkeypatch.setenv("ACCOUNTS_FILE", str(db_file.parent / "none.yaml"))
    monkeypatch.setenv("GMAIL_TOKENS_FILE", str(db_file.parent / "none.json"))

    def send(method: str, path: str, *, user: str | None = "tim", headers=None, **kwargs):
        async def main() -> httpx.Response:
            app = server.mcp.streamable_http_app(host="0.0.0.0", transport_security=None)
            sent = {**({"Remote-User": user} if user else {}), **(headers or {})}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://inventory.test"
            ) as client:
                return await client.request(method, path, headers=sent, **kwargs)

        return anyio.run(main)

    return send


def add_invoice(path: str | None = None, **fields) -> int:
    values = {"source": "email", "created_at": "2026-12-01T03:16:00+00:00", "pdf_path": path, **fields}
    with db.connection() as conn:
        return conn.execute(
            f"INSERT INTO invoices ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
            tuple(values.values()),
        ).lastrowid


def add_pending(reason: str = "total is missing", **invoice) -> tuple[int, int]:
    invoice_id = add_invoice()
    fields = {"vendor": "Shop", "invoice_no": "7", "date": "2026-11-03", "total": 10.0,
              "currency": "EUR", **invoice}
    payload = {"invoice_id": invoice_id, "invoice": fields,
               "items": [{"name": "Drill", "price": 10.0}, {"name": "Bits", "price": None}]}
    with db.connection() as conn:
        return approvals.add_pending(conn, "new_item", payload, reason, 0.4), invoice_id


def test_needs_the_proxy_header(web, monkeypatch) -> None:
    for method, path in (("GET", "/"), ("GET", "/items/1"), ("POST", "/scan"), ("GET", "/invoices/1/pdf")):
        assert web(method, path, user=None, headers=SAME).status_code == 403
    monkeypatch.delenv("WEB_UI_USER_HEADER")
    assert "switched off" in web("GET", "/").text
    assert web("GET", "/found").status_code == 404


def test_items_show_when_bought_and_found(web) -> None:
    assert "Nothing here yet" in web("GET", "/").text
    item = server.add_item("Cordless drill", purchase_date="2025-11-03", price=89.99, vendor="Shop")
    invoice_id = add_invoice()
    with db.connection() as conn:
        store.link_items(conn, invoice_id, [item["id"]])
    page = web("GET", "/").text
    for text in ("November 2025", "3 Nov 2025", "1 Dec 2026", "€89.99", "Warranty"):
        assert text in page
    assert "December 2026" in web("GET", "/?by=found").text
    assert "Cordless drill" in web("GET", "/?q=drill&year=2025&status=active").text
    assert "No item matches" in web("GET", "/?q=50%25").text


def test_untrusted_text_is_escaped(web) -> None:
    item = server.add_item(EVIL, vendor=EVIL, notes=f'"{EVIL}', price=1)
    pending_id, _ = add_pending(reason=EVIL, vendor=EVIL)
    add_invoice(vendor=EVIL)
    for path in ("/", f"/items/{item['id']}", "/pending", f"/pending/{pending_id}", "/found"):
        response = web("GET", path)
        assert response.status_code == 200, path
        assert EVIL not in response.text, path
        assert response.text.count("<script") == 1, path  # our own htmx
        assert "default-src 'none'" in response.headers["content-security-policy"]


def test_edit_item(web) -> None:
    item = server.add_item("Drill", location="Garage", price=5)
    path = f"/items/{item['id']}"
    response = web("POST", path, headers=SAME, data={"name": "Saw", "price": "1 234,50", "location": ""})
    assert response.status_code == 303
    saved = server.get_item(item["id"])["item"]
    assert (saved["name"], saved["price"], saved["location"]) == ("Saw", 1234.5, None)

    response = web("POST", path, headers=SAME, data={"name": "Typed", "price": "cheap"})
    assert response.status_code == 422
    assert "price is not a number" in response.text and 'value="Typed"' in response.text
    assert server.get_item(item["id"])["item"]["name"] == "Saw"
    assert web("POST", "/items/999", headers=SAME, data={"name": "x"}).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [{}, {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "cross-site"},
     {"Origin": "https://evil.test"}],
)
def test_forms_from_other_sites_are_refused(web, headers) -> None:
    item = server.add_item("Drill")
    response = web("POST", f"/items/{item['id']}", headers=headers, data={"name": "Hacked"})
    assert response.status_code == 403
    assert server.get_item(item["id"])["item"]["name"] == "Drill"


def test_approve_with_corrections(web) -> None:
    pending_id, invoice_id = add_pending()
    form = {
        "action": "approve", "invoice.vendor": "Better shop", "invoice.invoice_no": "7",
        "invoice.date": "2026-11-04", "invoice.total": "12,50", "invoice.currency": "EUR",
        "item.0.name": "Drill X", "item.0.price": "12.50", "item.0.warranty_months": "36",
        "item.1.name": "Bits", "item.1.drop": "on", "item.2.name": "",
    }
    path = f"/pending/{pending_id}"
    bad = web("POST", path, headers=SAME, data={**form, "item.0.warranty_months": "long"})
    assert bad.status_code == 422 and 'value="Better shop"' in bad.text
    assert web("POST", path, headers=SAME, data=form).status_code == 303
    [item] = server.search_items("Drill X")
    assert (item["vendor"], item["purchase_date"], item["warranty_until"]) == (
        "Better shop", "2026-11-04", "2029-11-04"
    )
    assert server.get_item(item["id"])["invoices"][0]["id"] == invoice_id
    assert server.search_items("Bits") == []
    assert web("POST", path, headers=SAME, data=form).status_code == 409


def test_reject(web) -> None:
    pending_id, _ = add_pending()
    web("POST", f"/pending/{pending_id}", headers=SAME, data={"action": "reject"})
    assert "Nothing to approve" in web("GET", "/pending").text
    assert server.spend_report()["count"] == 0


def test_odd_payload_still_opens(web) -> None:
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO pending (payload_json, status, created_at) VALUES (?, 'open', ?)",
            (json.dumps({"items": ["x", {"name": None}]}), "2026-12-01T00:00:00+00:00"),
        )
    assert web("GET", "/pending").status_code == 200
    assert web("GET", "/pending/1").status_code == 200


def test_found_log_tells_what_became_of_each(web) -> None:
    add_pending()
    add_invoice(vendor="A", extracted_json='{"outcome": "duplicate"}')
    add_invoice(vendor="D", extracted_json='{"outcome": "nothing"}')
    add_invoice(vendor="B", extracted_json='{"outcome": "pending"}')
    add_invoice(vendor="C")
    page = web("GET", "/found").text
    for text in ("To approve", "Already on file", "Nothing to add", "Rejected", "Not read yet", "not ready yet"):
        assert text in page


def test_pdf_only_from_the_archive(web, db_file: Path) -> None:
    archive = db_file.parent / "invoices" / "2026"
    archive.mkdir(parents=True)
    (archive / "a.pdf").write_bytes(b"%PDF-1.4")
    (db_file.parent / "secret.pdf").write_bytes(b"secret")
    good = add_invoice(str(archive / "a.pdf"))
    bad = add_invoice(str(archive / ".." / ".." / "secret.pdf"))
    response = web("GET", f"/invoices/{good}/pdf")
    assert response.content == b"%PDF-1.4"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["x-content-type-options"] == "nosniff"
    for invoice_id in (bad, add_invoice(None), 999):
        assert web("GET", f"/invoices/{invoice_id}/pdf").status_code == 404


def test_theme_is_remembered(web) -> None:
    assert 'data-theme="auto"' in web("GET", "/").text
    referer = {"Referer": "https://evil.test//evil.test/found?x=1"}
    response = web("POST", "/theme", headers={**SAME, **referer}, data={"theme": "dark"})
    assert response.headers["location"] == "/evil.test/found?x=1"  # a path here, not a site
    cookie = response.headers["set-cookie"]
    assert "inventory_theme=dark" in cookie and "Secure" in cookie and "HttpOnly" in cookie
    assert 'data-theme="dark"' in web("GET", "/", headers={"Cookie": "inventory_theme=dark"}).text
    assert 'data-theme="auto"' in web("GET", "/", headers={"Cookie": 'inventory_theme="x'}).text
    assert web("POST", "/theme", headers=SAME, data={"theme": "pink"}).status_code == 400


def test_static_files(web) -> None:
    assert "htmx" in web("GET", "/htmx.js").text
    assert "<svg" in web("GET", "/icon.svg").text
    assert web("GET", "/style.css").headers["content-type"].startswith("text/css")


def test_repeat_buys_become_one_row(web) -> None:
    server.add_item("Smoke alarm", purchase_date="2026-01-05", price=20, quantity=2, vendor="A")
    server.add_item("smoke  alarm", purchase_date="2026-03-05", price=12.5, vendor="B")
    server.add_item("Smoke alarm", purchase_date="2026-02-05", price=9, status="broken")
    server.add_item("Smoke alarm", purchase_date="2026-02-05", price=300, currency="CZK")
    page = web("GET", "/").text
    assert page.count("Bought 2 times") == 1
    assert "3 pieces" in page and "\u20ac32.50" in page
    assert "5 items" in page


def test_categories(web) -> None:
    server.add_item("Drill", category="Tools", price=5)
    server.add_item("Lamp", category="lighting and electrical", price=7)
    server.add_item("Thing")
    page = web("GET", "/?by=category").text
    assert page.index("<h2>Lighting") < page.index("<h2>Tools") < page.index("<h2>No category")
    only = web("GET", "/?category=tools").text
    assert "Drill" in only and "Lamp</a>" not in only
    none = web("GET", "/?category=-").text
    assert "Thing" in none and "Drill" not in none


def test_quantity_can_be_edited(web) -> None:
    item = server.add_item("Bulb")
    path = f"/items/{item['id']}"
    web("POST", path, headers=SAME, data={"quantity": "4", "category": " My Own "})
    saved = server.get_item(item["id"])["item"]
    assert (saved["quantity"], saved["category"]) == (4, "my own")
    assert web("POST", path, headers=SAME, data={"quantity": "0.5"}).status_code == 422


def shown(page: str) -> set[str]:
    return set(re.findall(r'<div class="what"><a href="/items/\d+">([^<]+)</a>', page))


def test_filters_combine_and_show_counts(web) -> None:
    today = date.today()
    soon = (today + timedelta(days=20)).isoformat()
    server.add_item("Stôl", category="furniture", vendor="Alfa s.r.o.", price=150, purchase_date="2025-02-01", warranty_until="2099-01-01")
    server.add_item("Lamp", category="furniture", vendor="Alfa", price=30, purchase_date="2024-02-01", quantity=3)
    server.add_item("Drill", category="tools", vendor="Beta", price=90, purchase_date="2025-05-01", warranty_until=soon)
    server.add_item("Mystery")

    assert shown(web("GET", "/?q=stol").text) == {"Stôl"}  # accents do not matter
    assert shown(web("GET", "/?category=tools&category=furniture&year=2025").text) == {"Stôl", "Drill"}
    assert shown(web("GET", "/?shop=alfa&max=100").text) == {"Lamp"}
    assert shown(web("GET", "/?min=100").text) == {"Stôl"}
    assert shown(web("GET", "/?warranty=soon").text) == {"Drill"}
    assert shown(web("GET", "/?missing=1").text) == {"Mystery"}
    assert len(shown(web("GET", "/?new=1").text)) == 4
    assert len(shown(web("GET", "/?min=abc&by=nonsense&new=x").text)) == 4
    assert shown(web("GET", "/?year=-").text) == {"Mystery"}

    page = web("GET", "/?category=furniture").text
    # Its own list keeps the other choices; the other lists count what is left.
    assert re.search(r'value="tools"><span>Tools</span><small>1<', page)
    assert re.search(r'value="alfa"><span title="Alfa[^"]*">Alfa[^<]*</span><small>4<', page)
    assert re.search(r'value="beta"><span title="Beta">Beta</span><small>0<', page)
    assert "(1)" in page and "Clear filters" in page
    pushed = web("GET", "/?q=&category=tools&min=&max=&by=bought").headers["hx-push-url"]
    assert pushed == "/?category=tools"


def test_quick_filters_switch_on_and_off(web) -> None:
    server.add_item("Sofa", price=500, category="furniture")
    server.add_item("Pen", price=1, category="office")
    page = web("GET", "/?category=furniture&by=price").text
    href = re.search(r'<a href="([^"]+)">100 and more <small>1<', page)[1]
    assert html.unescape(href) == "/?category=furniture&min=100&by=price"
    page = web("GET", html.unescape(href)).text
    assert 'href="/?category=furniture&amp;by=price" class="on" aria-current="true">100 and more' in page


def test_price_order(web) -> None:
    for name, price in (("Cheap", 5), ("Dear", 500), ("Unpriced", None), ("Middle", 50)):
        server.add_item(name, price=price)
    page = web("GET", "/?by=price").text
    assert page.index(">Dear<") < page.index(">Middle<") < page.index(">Cheap<") < page.index(">Unpriced<")


def test_tags(web) -> None:
    drill = server.add_item("Drill", quantity=2)
    server.add_item("Lamp", tags=["workshop", "gift"])
    server.add_item("Chair")
    path = f"/items/{drill['id']}"
    assert "In use: gift, workshop" in web("GET", path).text
    web("POST", path, headers=SAME, data={"tags": f" Workshop, {EVIL},workshop"})
    assert server.get_item(drill["id"])["item"]["tags"] == f"{EVIL}, workshop"
    page = web("GET", "/?tag=workshop").text
    assert shown(page) == {"Drill", "Lamp"} and EVIL not in page
    assert re.search(r'value="workshop" checked><span>workshop</span><small>3<', page)
    assert re.search(r'value="gift"><span>gift</span><small>1<', page)
    assert shown(web("GET", "/?tag=-").text) == {"Chair"}
    assert EVIL not in web("GET", path).text


def test_buttons_on_an_item(web) -> None:
    item = server.add_item("Capacitor", quantity=20)
    path = f"/items/{item['id']}"
    mark = lambda **data: web("POST", f"{path}/mark", headers=SAME, data=data)  # noqa: E731
    state = lambda: [server.get_item(item["id"])["item"][f] for f in ("remaining", "status")]  # noqa: E731
    assert mark(what="used", pieces="8").status_code == 303
    assert state() == [12, "active"]
    assert "12 of 20 left" in web("GET", "/").text and "12 left" in web("GET", path).text
    assert mark(what="used", pieces="13").status_code == mark(what="used", pieces="x").status_code == 422
    assert mark(what="nonsense").status_code == 400
    assert mark(what="disposed").status_code == 303
    assert state() == [0, "disposed"]
    page = web("GET", path).text
    assert "I have it again" in page and "Sold</option>" not in page.split("Details")[0]
    # The details form sends every field back; that must not change the count.
    assert web("POST", path, headers=SAME, data={"name": "Cap", "quantity": "20", "remaining": "0",
                                                 "status": "disposed"}).status_code == 303
    assert state() == [0, "disposed"]
    mark(what="active")
    assert state() == [20, "active"]
    assert web("POST", f"{path}/mark", data={"what": "sold"}).status_code == 403
    assert web("POST", "/items/999/mark", headers=SAME, data={"what": "sold"}).status_code == 404


# --- possible duplicates ----------------------------------------------------------


def add_copies(*references: str | None) -> list[int]:
    """Entries waiting for approval, each pointing at a document it may repeat.

    "waiting" is the entry before it and "filed" an invoice whose item is there.
    """
    old = add_invoice(vendor="Shop", invoice_no="6", date="2026-11-01", total=10.0, currency="EUR")
    drill = server.add_item("Old drill", price=10)
    with db.connection() as conn:
        store.link_items(conn, old, [drill["id"]])
    ids, before = [], old
    for number, reference in enumerate(references):
        pending_id, invoice_id = add_pending("possible duplicate; total is missing", invoice_no=f"N{number}")
        target = {"waiting": before, "filed": old}.get(reference)
        if target:
            with db.connection() as conn:
                conn.execute("UPDATE pending SET payload_json = json_set(payload_json, "
                             "'$.possible_duplicate_of', json(?)) WHERE id = ?",
                             (json.dumps({"invoice_id": target}), pending_id))
        ids.append(pending_id)
        before = invoice_id
    return ids


def test_possible_duplicates_are_one_entry(web) -> None:
    first, second, alone = add_copies(None, "waiting", None)
    page = web("GET", "/pending").text
    assert page.count("Possible duplicate</strong>") == 1 and "2 documents to compare" in page
    assert f"/pending/group/{first}" in page and f"/pending/{alone}" in page
    assert f'/pending/{second}"' not in page
    group = web("GET", f"/pending/group/{second}").text  # by any of its entries
    assert "Same order, add document 1" in group and "add nothing" not in group
    assert re.search(r'class="differs"><th scope="row">Number', group)
    assert not re.search(r'class="differs"><th scope="row">Shop', group)
    assert f"/pending/group/{first}" in web("GET", f"/pending/{second}").text
    assert "Compare and decide" not in web("GET", f"/pending/{alone}").text
    assert web("GET", f"/pending/group/{alone}").status_code == 409
    listed = {entry["id"]: entry["possible_duplicate"] for entry in server.list_pending()}
    assert listed[alone] is None and listed[first]["decide_together"] == [first, second]
    assert [d["pending_id"] for d in listed[first]["others"]] == [second]


@pytest.mark.parametrize(
    ("references", "decision", "ticked", "added"),
    [
        ((None, "waiting"), "keep.1", (), 1),
        ((None, "waiting"), "different", (), 2),
        (("filed",), "none", (), 0),
        (("filed",), "different", (), 1),
        (("filed", "filed", "waiting"), "pick", (0, 2), 2),
    ],
)
def test_group_is_decided_at_once(web, references, decision, ticked, added) -> None:
    ids = add_copies(*references)
    if decision == "keep.1":
        decision = f"keep.{ids[1]}"
    form = {"shown": ",".join(map(str, ids)), "decision": decision, **{f"add.{ids[i]}": "on" for i in ticked}}
    url = f"/pending/group/{ids[0]}"
    assert web("POST", url, data=form).status_code == 403  # not from our page
    before = len(server.search_items("drill", limit=100))
    assert web("POST", url, headers=SAME, data=form).status_code == 303
    assert len(server.search_items("drill", limit=100)) == before + added
    assert server.list_pending() == []
    copies = web("GET", "/found").text.count("Already on file")
    assert copies == len(ids) - added
    assert web("POST", url, headers=SAME, data=form).status_code == 409


def test_group_decisions_that_are_refused(web) -> None:
    ids = add_copies(None, "waiting")
    url, shown_ids = f"/pending/group/{ids[0]}", ",".join(map(str, ids))
    for form, status in (
        ({"decision": "none", "shown": shown_ids}, 422),  # nothing would be left
        ({"decision": "different", "shown": str(ids[0])}, 409),  # another one arrived
        ({"decision": "keep.999", "shown": shown_ids}, 400),
        ({"shown": shown_ids}, 400),
    ):
        assert web("POST", url, headers=SAME, data=form).status_code == status
    other = add_pending()[0]
    for add, same in (([ids[0], other], []), ([ids[0]], [ids[0]]), ([], []), ([], ids), ([999], [])):
        with pytest.raises(ToolError):
            server.resolve_duplicates(add, same)
    # One that cannot be added undoes the other as well.
    with db.connection() as conn:
        conn.execute("UPDATE pending SET payload_json = json_set(payload_json, '$.items', json('[]')) "
                     "WHERE id = ?", (ids[1],))
    with pytest.raises(ToolError):
        server.resolve_duplicates(add=ids)
    assert len(server.list_pending()) == 3 and len(server.search_items("drill")) == 1


def test_group_follows_a_copy_to_its_original(web) -> None:
    (entry,) = add_copies("filed")
    copy = add_invoice(vendor="Shop", extracted_json='{"outcome": "duplicate", "duplicate_of": {"invoice_id": 1}}')
    loop = add_invoice(vendor="Shop")
    with db.connection() as conn:
        conn.execute("UPDATE invoices SET extracted_json = json_object('outcome', 'duplicate', "
                     "'duplicate_of', json_object('invoice_id', id)) WHERE id = ?", (loop,))
    hand = server.add_item(EVIL, price=10, vendor="Shop")

    def point_at(reference) -> list[dict]:
        with db.connection() as conn:
            conn.execute("UPDATE pending SET payload_json = json_set(payload_json, "
                         "'$.possible_duplicate_of', json(?)) WHERE id = ?", (json.dumps(reference), entry))
        found = server.list_pending()[0]["possible_duplicate"]
        return found["others"] if found else []

    assert point_at({"invoice_id": copy})[0]["invoice_id"] == 1
    assert point_at({"invoice_id": loop})[0]["state"] == "not added"
    assert point_at({"item_id": hand["id"]})[0]["items"][0]["id"] == hand["id"]
    page = web("GET", f"/pending/group/{entry}").text
    assert "Added by hand" in page and EVIL not in page
    assert web("POST", f"/pending/group/{entry}", headers=SAME,
               data={"shown": str(entry), "decision": "none"}).status_code == 303
    assert server.list_pending() == []


def test_missing_original_leaves_a_plain_entry(web) -> None:
    (entry,) = add_copies("filed")
    for gone in ({"invoice_id": 999}, {"item_id": 999}, {}, "odd"):
        with db.connection() as conn:
            conn.execute("UPDATE pending SET payload_json = json_set(payload_json, "
                         "'$.possible_duplicate_of', json(?)) WHERE id = ?", (json.dumps(gone), entry))
        assert server.list_pending()[0]["possible_duplicate"] is None
        assert "Possible duplicate; total is missing" in web("GET", "/pending").text
        assert web("GET", f"/pending/{entry}").status_code == 200


def test_long_filter_lists_unfold_and_stay_open(web) -> None:
    for number in range(9):
        server.add_item(f"Thing {number}", vendor=f"Shop {number}, s. r. o.", quantity=20 - number)
    page = web("GET", "/").text
    assert "Show 3 more" in page and "Show fewer" in page
    box = r'id="more-shop" name="more" value="shop"( checked)?>'
    assert re.search(box, page)[1] is None
    assert '<span title="Shop 0, s. r. o.">Shop 0</span>' in page
    for query in ("?more=shop", "?shop=shop8"):  # opened before, or a ticked one would be hidden
        assert re.search(box, web("GET", f"/{query}").text)[1]
    opened = web("GET", "/?more=shop&q=thing")
    assert "more" not in opened.headers["HX-Push-Url"] and "Clear filters" in opened.text
    # Two more are not worth a line of their own.
    server.update_item(9, vendor="Shop 0")
    assert 'id="more-shop"' not in web("GET", "/").text


@pytest.mark.parametrize(
    ("name", "short"),
    [("ČAJKA, s.r.o.", "ČAJKA"), ("Webshop, s. r. o.", "Webshop"), ("Baumarkt spol. s r.o.", "Baumarkt"),
     ("Uniform Sp z.o.o.", "Uniform"), ("Muster GmbH", "Muster"), ("Glass", "Glass"), ("a.s.", "a.s."),
     ("Ireland UC", "Ireland"), ("Duco", "Duco")],
)
def test_short_shop_names(name: str, short: str) -> None:
    assert store.short_vendor(name) == short


def test_what_i_have_and_what_is_gone(web) -> None:
    lamp = server.add_item("Lamp", quantity=5, vendor="Alfa")
    server.use_item(lamp["id"], 2)
    server.add_item("Phone", vendor="Alfa", given_to=EVIL)
    server.add_item("Chair", vendor="Beta", status="sold")
    have, gone, everything = (web("GET", f"/{q}").text for q in ("", "?view=gone", "?view=all"))
    assert shown(have) == {"Lamp"} and "<b>3 items</b>" in have
    assert shown(gone) == {"Phone", "Chair"} and shown(everything) == {"Lamp", "Phone", "Chair"}
    assert 'class="gone"' in everything and 'class="gone"' not in gone
    assert "Given to " in gone and EVIL not in gone and '<span class="state">Sold</span>' in gone
    for page in (have, gone, everything):
        assert re.findall(r'<label for="view-\w+">[^<]+<small>(\d+)<', page) == ["3", "2", "5"]
    # The switch survives a filter, and an old link to sold things still works.
    assert web("GET", "/?view=gone&shop=beta").headers["HX-Push-Url"] == "/?shop=beta&view=gone"
    assert shown(web("GET", "/?status=sold").text) == {"Chair"}
    assert shown(web("GET", "/?view=have&status=sold").text) == {"Lamp"}
    assert shown(web("GET", "/?view=odd").text) == {"Lamp"}


def test_give_away_and_comment_on_a_page(web) -> None:
    item = server.add_item("Bulb", quantity=6)
    path = f"/items/{item['id']}"
    mark = lambda **data: web("POST", f"{path}/mark", headers=SAME, data=data).status_code  # noqa: E731
    now = lambda: server.get_item(item["id"])["item"]  # noqa: E731
    assert mark(what="used", pieces="2", comment=f"Hall {EVIL}") == 303
    assert mark(what="comment", comment="Warm white") == 303
    assert mark(what="comment", comment=" ") == 422
    assert now()["remaining"] == 4 and "used 2, Hall" in now()["notes"]
    page = web("GET", path).text
    assert "Warm white</li>" in page and EVIL not in page
    # Saving the details keeps the comments, whatever line ends the browser sends.
    notes = now()["notes"]
    assert web("POST", path, headers=SAME, data={"notes": notes.replace("\n", "\r\n")}).status_code == 303
    assert now()["notes"] == notes
    assert mark(what="given away", given_to="Jana", comment="Birthday") == 303
    assert now()["notes"].endswith(": given to Jana, Birthday")
    page = web("GET", path).text
    assert "Given to Jana</span>" in page
    assert mark(what="active") == 303
    assert (now()["remaining"], now()["given_to"]) == (6, None)


def test_approve_something_for_someone_else(web) -> None:
    pending_id, _ = add_pending()
    assert "For someone else" in web("GET", f"/pending/{pending_id}").text
    data = {"action": "approve", "invoice.vendor": "Shop", "invoice.currency": "EUR", "invoice.total": "15",
            "item.0.name": "Drill", "item.0.price": "10", "item.0.status": "given away", "item.0.given_to": "Jana",
            "item.1.name": "Bits", "item.1.price": "5", "item.1.given_to": "Eva"}
    assert web("POST", f"/pending/{pending_id}", headers=SAME, data=data).status_code == 303
    assert [i["name"] for i in server.search_items(given_to="Jana")] == ["Drill"]
    assert shown(web("GET", "/").text) == {"Bits"}


def test_cancelled_order_is_a_question_of_its_own(web, db_file) -> None:
    lamp = server.add_item("Lamp", vendor="Alfa", price=10, currency="EUR", purchase_date="2026-10-01")
    server.add_item("Chair", vendor="Alfa", purchase_date="2026-10-01")
    with db.connection() as conn:
        for _ in range(2):
            invoice = conn.execute("INSERT INTO invoices (source) VALUES ('email')").lastrowid
            approvals.add_pending(conn, "return", {
                "invoice_id": invoice, "items": [], "cancelled_items": [lamp["id"]],
                "invoice": {"vendor": f"Alfa {EVIL}", "invoice_no": "10025001", "date": "2026-10-20", "currency": "EUR"},
                "returned": [{"name": "Lamp", "model": None, "quantity": 1, "price": 10.0}],
            }, "the shop cancelled or refunded this order", None)
    page = web("GET", "/pending/1").text
    assert "Was this order cancelled?" in page and "order 10025001 was cancelled" in page
    assert "I did not get it" in page and "I have it" in page
    assert "Chair" not in page and EVIL not in page
    data = {"action": "return", f"returned.{lamp['id']}": "on"}
    assert web("POST", "/pending/1", headers=SAME, data=data).status_code == 303
    assert server.get_item(lamp["id"])["item"]["status"] == "returned"
    assert "Nothing from this order" in web("GET", "/pending/2").text


def test_choose_what_was_returned(web, db_file) -> None:
    lamp = server.add_item(f"Lamp {EVIL}", vendor="Alfa", price=10, currency="EUR", purchase_date="2026-10-01")
    server.add_item("Chair", vendor="Beta", purchase_date="2026-10-01")
    with db.connection() as conn:
        for _ in range(2):
            invoice = conn.execute("INSERT INTO invoices (source) VALUES ('email')").lastrowid
            approvals.add_pending(conn, "return", {
                "invoice_id": invoice, "items": [],
                "invoice": {"vendor": "Alfa", "invoice_no": "D-1", "date": "2026-10-20", "currency": "EUR"},
                "returned": [{"name": f"Lamp {EVIL}", "model": None, "quantity": 1, "price": 5.0}],
            }, "something was returned", 0.5)
    assert "Lamp" in web("GET", "/pending").text
    page = web("GET", "/pending/1").text
    assert f'name="returned.{lamp["id"]}" checked' in page and "Chair" not in page and EVIL not in page
    post = lambda n, **data: web("POST", f"/pending/{n}", headers=SAME, data=data)  # noqa: E731
    assert post(1, action="return").status_code == 422
    assert post(1, action="approve").status_code == 422
    assert post(1, **{"action": "return", f"returned.{lamp['id']}": "on"}).status_code == 303
    assert server.get_item(lamp["id"])["item"]["status"] == "returned"
    assert "Return<" in web("GET", "/found").text
    assert "You have nothing from this shop" in web("GET", "/pending/2").text
    assert post(2, action="reject").status_code == 303
    assert server.list_pending() == []
