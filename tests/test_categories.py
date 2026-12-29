"""Categories the user can change, and things that are probably gone."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from extraction_helpers import INVOICE_LINES, FakeLLM, extraction, line, text_pdf
from mcp.server.mcpserver.exceptions import ToolError

from inventory_mcp import approvals, categories, db, server
from inventory_mcp.extract.pipeline import process_invoice
from inventory_mcp.models import CATEGORIES
from test_web import SAME, web  # noqa: F401


def years_ago(years: float) -> str:
    return (date.today() - timedelta(days=round(years * 365.25))).isoformat()


def known() -> dict[str, dict]:
    with db.connection() as conn:
        return {c["name"]: c for c in categories.listing(conn)}


def suggested(**kwargs) -> dict[str, str]:
    """Name of each suggested item, with the reason."""
    return {
        item["name"]: group["reason"]
        for group in server.probably_gone(**kwargs)["groups"] for item in group["items"]
    }


def test_starts_with_the_usual_ones(db_file: Path) -> None:
    assert set(known()) == set(CATEGORIES)
    assert list(known())[-1] == "other"


def test_add_describe_and_use(db_file: Path) -> None:
    server.save_category(" RC  Models", description="model planes")
    entry = server.save_category("rc models", years=4)
    assert entry == {"name": "rc models", "description": "model planes", "years": 4, "items": 0}
    assert server.inventory_overview()["all_categories"]["rc models"] == "model planes"
    assert server.search_items(category="RC models") == []  # known, just empty
    server.add_item("Boat", category="Boats")  # typed for the first time
    assert known()["boats"]["items"] == 1


def test_add_item_points_to_the_users_list() -> None:
    assert "all_categories" in server.add_item.__doc__
    assert "household supplies" not in server.add_item.__doc__  # no fixed list


def test_rename_moves_items_and_what_waits(db_file: Path) -> None:
    drill = server.add_item("Drill", category="tools")
    with db.connection() as conn:
        approvals.add_pending(
            conn, "new_item", {"invoice_id": 1, "invoice": {}, "items": [{"name": "Saw", "category": "tools"}]},
            "x", 0.5)
    server.save_category("tools", new_name="workshop")
    assert "tools" not in known() and known()["workshop"]["years"] == 20
    assert server.get_item(drill["id"])["item"]["category"] == "workshop"
    assert server.list_pending()[0]["payload"]["items"][0]["category"] == "workshop"


def test_taken_name_merges(db_file: Path) -> None:
    server.save_category("garden", description="plants")
    server.add_item("Drill", category="tools")
    server.save_category("tools", new_name="garden")
    assert known()["garden"] == {"name": "garden", "description": "plants", "years": 10, "items": 1}


def test_remove(db_file: Path) -> None:
    drill = server.add_item("Drill", category="tools")
    assert server.remove_category("Tools", move_to="garden")["items_moved"] == 1
    assert server.get_item(drill["id"])["item"]["category"] == "garden"
    server.remove_category("garden")
    assert server.get_item(drill["id"])["item"]["category"] == "other"


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda: server.save_category("other", new_name="misc"), "cannot be renamed"),
        (lambda: server.remove_category("other"), "cannot be removed"),
        (lambda: server.remove_category("nope"), "no category"),
        (lambda: server.remove_category("tools", move_to="nope"), "no category"),
        (lambda: server.remove_category("tools", move_to="tools"), "another"),
        (lambda: server.save_category("nope", new_name="x"), "no category"),
        (lambda: server.save_category("food and drink"), "reserved"),
        (lambda: server.save_category("  "), "needs a name"),
        (lambda: server.save_category("x" * 51), "at most"),
        (lambda: server.save_category("x", description="y" * 201), "at most"),
        (lambda: server.save_category("x", years=0), "years"),
        (lambda: server.save_category("x", years=3, never_gone=True), "either"),
    ],
)
def test_mistakes_change_nothing(db_file: Path, change, message: str) -> None:
    before = known()
    with pytest.raises(ToolError, match=message):
        change()
    assert known() == before


def test_the_scan_sorts_into_the_users_categories(db_file: Path, tmp_path: Path) -> None:
    server.save_category("rc models", description="model planes and their parts")
    server.remove_category("garden")
    path = tmp_path / "a.pdf"
    path.write_bytes(text_pdf(*INVOICE_LINES))
    with db.connection() as conn:
        id = conn.execute("INSERT INTO invoices (source, pdf_path) VALUES ('email', ?)", (str(path),)).lastrowid
    reply = extraction()
    reply["items"][0]["category"], reply["items"][1]["category"] = "rc models", "garden"
    llm = FakeLLM(reply)
    assert process_invoice(id, client=llm.client()) == "inserted"
    body = llm.body()
    assert "rc models: model planes and their parts" in body["messages"][0]["content"]
    offered = body["response_format"]["json_schema"]["schema"]["$defs"]["Line"]["properties"]["category"]
    assert "rc models" in offered["anyOf"][0]["enum"] and "garden" not in offered["anyOf"][0]["enum"]
    assert {i["name"]: i["category"] for i in server.search_items(status="any", year=2026)} == {
        "Cordless drill": "rc models", "Drill bits": None}


@pytest.mark.parametrize(
    "name, category, years, gone",
    [
        ("Tempered glass for Huawei Honor 5X", "phones and tablets", 4, True),
        ("Kryt na mobil pre iPhone 13", "phones and tablets", 4, True),
        ("Puzdro na Samsung Galaxy A5", "phones and tablets", 2, False),
        ("Phone X", "phones and tablets", 4, False),
        ("Phone X", "phones and tablets", 7, True),
        ("4000mAh 6S Lipo Pack", "toys and games", 6, True),
        ("PLA Basic Black 1kg", "other", 3, True),
        ("Atramentová tlačiareň", "office", 3, False),  # a printer, not its ink
        ("Raspberry Pi case", "computers", 4, False),
        ("Drill", "tools", 12, False),
        ("Novel", "books", 40, False),
    ],
)
def test_guess_by_kind_and_age(db_file: Path, name, category, years, gone) -> None:
    server.add_item(name, category=category, purchase_date=years_ago(years))
    assert (name in suggested()) is gone


def test_answers_are_remembered(db_file: Path) -> None:
    old = [server.add_item(f"Phone {n}", category="phones and tablets", purchase_date=years_ago(7 + n))["id"]
           for n in range(3)]
    server.add_item("Lost date", category="phones and tablets")
    assert list(suggested()) == ["Phone 2", "Phone 1", "Phone 0"]  # most doubtful first
    result = server.probably_gone(limit=1)
    assert result["total"] == 3 and len(result["groups"][0]["items"]) == 1
    found = {row["name"]: row.get("maybe_gone") for row in server.search_items("phone")}
    assert "6 years" in found["Phone 0"] and found["Lost date"] is None
    server.update_items([old[0]], still_have=True)
    server.update_items([old[1]], status="disposed")
    assert list(suggested()) == ["Phone 2"]
    assert server.inventory_overview()["probably_gone"] == 1
    with db.connection() as conn:
        conn.execute("UPDATE items SET kept_on = ? WHERE id = ?", (years_ago(2.1), old[0]))
    assert "Phone 0" in suggested()  # asked again after two years
    with pytest.raises(ToolError, match="still_have"):
        server.update_items(old, still_have=True, status="sold")


def test_years_are_the_users_choice(db_file: Path) -> None:
    server.add_item("Drill", category="tools", purchase_date=years_ago(5))
    assert suggested() == {}
    server.save_category("tools", years=4)
    assert suggested() == {"Drill": "tools: usually kept for about 4 years"}
    server.save_category("tools", never_gone=True)
    assert suggested() == {}
    server.save_category("tools", description="for the workshop")
    assert known()["tools"]["years"] is None  # not touched


def test_category_page(web) -> None:  # noqa: F811
    server.add_item("Drill", category="tools")
    page = web("GET", "/categories").text
    assert "1 purchase<" in page and 'value="tools"' in page

    def post(**data):
        return web("POST", "/categories", headers=SAME, data=data)

    assert post(action="add", name="<b>RC</b>", description="planes", years="").status_code == 303
    assert "&lt;b&gt;rc&lt;/b&gt;" in web("GET", "/categories").text and known()["<b>rc</b>"]["years"] is None
    assert post(action="add", name="tools").status_code == 422
    assert post(action="save", name="tools", new_name="workshop", years="x").status_code == 422
    assert post(action="save", name="tools", new_name="workshop", description="", years="15").status_code == 303
    assert known()["workshop"] == {"name": "workshop", "description": None, "years": 15, "items": 1}
    assert post(action="remove", name="workshop").status_code == 422  # not empty
    assert post(action="save", name="workshop", new_name="garden", years="15").status_code == 303
    assert "workshop" not in known() and known()["garden"]["items"] == 1
    assert post(action="remove", name="office").status_code == 303 and "office" not in known()
    assert web("POST", "/categories", data={"action": "remove", "name": "books"}).status_code == 403


def test_gone_filter_and_answer_on_the_pages(web) -> None:  # noqa: F811
    old = server.add_item("Phone X", category="phones and tablets", purchase_date=years_ago(8))
    server.add_item("Phone Y", category="phones and tablets", purchase_date=years_ago(1))
    assert "Probably gone" in web("GET", "/").text
    page = web("GET", "/?doubt=1").text
    assert "Phone X" in page and "Phone Y" not in page and "usually kept for about 6 years" in page
    assert "Do you still have it?" in web("GET", f"/items/{old['id']}").text
    assert web("POST", f"/items/{old['id']}/mark", headers=SAME,
               data={"what": "kept", "comment": ""}).status_code == 303
    assert "Do you still have it?" not in web("GET", f"/items/{old['id']}").text
    assert "Probably gone" not in web("GET", "/").text
