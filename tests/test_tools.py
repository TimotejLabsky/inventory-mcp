"""T1.3 — tool behaviour on a tmp database: round-trips, aggregation math,
warranty window boundaries and add_item validation.

Tools are called directly (the ``@mcp.tool()`` decorator returns the original
function); the wire-level path is covered in ``test_server_http.py``.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventory_mcp import db, server


def _set_warranty(item: dict, days_from_today: int | None) -> None:
    """Force an item's warranty_until relative to today (None → NULL)."""
    target = None if days_from_today is None else (date.today() + timedelta(days=days_from_today)).isoformat()
    with db.connection() as conn:
        conn.execute("UPDATE items SET warranty_until = ? WHERE id = ?", (target, item["id"]))


# --- round-trip ----------------------------------------------------------------


def test_add_search_get_roundtrip(db_file: Path) -> None:
    item = server.add_item(
        name="Bosch Drill",
        category="tools",
        brand="Bosch",
        vendor="Example Shop",
        price=89.99,
        purchase_date="2026-11-03",
        serial="X123",
        location="garage",
    )
    assert item["id"] is not None
    assert item["name"] == "Bosch Drill"

    results = server.search_items("drill")
    assert [row["id"] for row in results] == [item["id"]]

    got = server.get_item(item["id"])
    assert got["item"]["name"] == "Bosch Drill"
    assert got["item"]["serial"] == "X123"
    assert got["item"]["vendor"] == "Example Shop"
    assert got["invoices"] == []


def test_search_matches_name_brand_serial_vendor_notes(db_file: Path) -> None:
    server.add_item(name="USB Cable", brand="Anker", notes="gift from example@example.com")
    server.add_item(name="HDMI Cable", brand="Ugreen")
    assert {row["name"] for row in server.search_items("anker")} == {"USB Cable"}
    assert {row["name"] for row in server.search_items("gift")} == {"USB Cable"}
    assert len(server.search_items("cable")) == 2
    assert server.search_items("zzz-nothing") == []


def test_search_is_case_insensitive(db_file: Path) -> None:
    server.add_item(name="ThinkPad X1")
    assert len(server.search_items("thinkpad")) == 1
    assert len(server.search_items("THINKPAD")) == 1


def test_search_filters_by_category_and_status(db_file: Path) -> None:
    server.add_item(name="Drill", category="tools", status="active")
    server.add_item(name="Old Drill", category="tools", status="sold")
    server.add_item(name="Monitor", category="electronics", status="active")

    assert {row["name"] for row in server.search_items("drill", category="tools", status="any")} == {
        "Drill",
        "Old Drill",
    }
    assert {row["name"] for row in server.search_items("drill", status="active")} == {"Drill"}
    assert server.search_items("drill", category="electronics") == []
    assert {row["name"] for row in server.search_items("drill", category="TOOLS", status="any")} == {
        "Drill",
        "Old Drill",
    }


def test_search_respects_limit(db_file: Path) -> None:
    for i in range(5):
        server.add_item(name=f"Item {i}")
    assert len(server.search_items("item", limit=2)) == 2
    assert len(server.search_items("item")) == 5  # default limit


def test_search_escapes_like_wildcards(db_file: Path) -> None:
    server.add_item(name="100% cotton shirt")
    server.add_item(name="a_b widget")
    server.add_item(name="xyz")
    assert {row["name"] for row in server.search_items("100% cotton")} == {"100% cotton shirt"}
    # A bare "%" must match only literal percent signs, not every row.
    assert {row["name"] for row in server.search_items("%")} == {"100% cotton shirt"}
    # A bare "_" must match only literal underscores, not any single character.
    assert {row["name"] for row in server.search_items("_")} == {"a_b widget"}


def test_search_requires_query(db_file: Path) -> None:
    with pytest.raises(ToolError, match="at least one filter"):
        server.search_items("   ")


def test_get_item_not_found(db_file: Path) -> None:
    with pytest.raises(ToolError, match="not found"):
        server.get_item(424242)


def test_get_item_includes_linked_invoices(db_file: Path) -> None:
    item = server.add_item(name="Drill")
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO invoices (item_id, source, vendor, invoice_no, date, total, currency, dedupe_key)
            VALUES (?, 'email', 'Example Shop', '12345', '2026-11-03', 89.99, 'EUR', 'key-1')
            """,
            (item["id"],),
        )
    got = server.get_item(item["id"])
    assert len(got["invoices"]) == 1
    assert got["invoices"][0]["invoice_no"] == "12345"
    assert got["invoices"][0]["total"] == pytest.approx(89.99)


# --- add_item validation -------------------------------------------------------


@pytest.mark.parametrize("bad_name", ["", "   ", None])
def test_add_item_requires_name(db_file: Path, bad_name: object) -> None:
    with pytest.raises(ToolError, match="name is required"):
        server.add_item(name=bad_name)  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["purchase_date", "warranty_until"])
@pytest.mark.parametrize("bad", ["not-a-date", "2026-13-45", "03-11-2026", "2026-02-30"])
def test_add_item_rejects_bad_dates(db_file: Path, field: str, bad: str) -> None:
    with pytest.raises(ToolError, match="ISO date"):
        server.add_item(name="x", **{field: bad})


def test_add_item_rejects_unknown_status(db_file: Path) -> None:
    with pytest.raises(ToolError, match="status"):
        server.add_item(name="x", status="broken-ish")


def test_add_item_status_is_normalized(db_file: Path) -> None:
    item = server.add_item(name="x", status="ACTIVE")
    assert item["status"] == "active"


def test_add_item_rejects_negative_price(db_file: Path) -> None:
    with pytest.raises(ToolError, match="price"):
        server.add_item(name="x", price=-0.01)


def test_add_item_warranty_defaults_to_purchase_plus_two_years(db_file: Path) -> None:
    item = server.add_item(name="x", purchase_date="2026-11-03")
    assert item["warranty_until"] == "2028-11-03"


def test_add_item_warranty_default_leap_day(db_file: Path) -> None:
    # 2024-02-29 + 2y → 2026-02-28 (2026 is not a leap year).
    item = server.add_item(name="x", purchase_date="2024-02-29")
    assert item["warranty_until"] == "2026-02-28"


def test_add_item_keeps_explicit_warranty(db_file: Path) -> None:
    item = server.add_item(name="x", purchase_date="2026-01-01", warranty_until="2027-01-01")
    assert item["warranty_until"] == "2027-01-01"


def test_add_item_defaults_currency_to_eur(db_file: Path) -> None:
    item = server.add_item(name="x")
    assert item["currency"] == "EUR"
    assert item["status"] == "active"


# --- spend_report ---------------------------------------------------------------


@pytest.fixture
def seeded(db_file: Path) -> Path:
    """Four items with known prices/dates/categories/vendors for aggregation math."""
    server.add_item(name="Drill", category="tools", vendor="Example Shop", price=100.0, purchase_date="2026-03-01")
    server.add_item(name="Driver", category="tools", vendor="Heureka", price=50.5, purchase_date="2026-06-15")
    server.add_item(name="Monitor", category="electronics", vendor="Example Shop", price=200.0, purchase_date="2025-01-10")
    server.add_item(name="Cable", category="misc", price=25.0)  # no date, no vendor
    return db_file


def test_spend_report_unfiltered(seeded: Path) -> None:
    report = server.spend_report()
    assert report["count"] == 4
    assert report["totals"] == {"EUR": 375.5}
    assert len(report["items"]) == 4
    assert report["filters"] == {"year": None, "category": None, "vendor": None, "tag": None}


def test_spend_report_by_year(seeded: Path) -> None:
    report = server.spend_report(year=2026)
    assert report["count"] == 2
    assert report["totals"] == {"EUR": 150.5}
    assert {row["name"] for row in report["items"]} == {"Drill", "Driver"}


def test_spend_report_by_category(seeded: Path) -> None:
    report = server.spend_report(category="tools")
    assert report["count"] == 2
    assert report["totals"] == {"EUR": 150.5}


def test_spend_report_by_vendor_is_case_insensitive(seeded: Path) -> None:
    report = server.spend_report(vendor="example shop")
    assert report["count"] == 2
    assert report["totals"] == {"EUR": 300.0}


def test_spend_report_combined_filters(seeded: Path) -> None:
    report = server.spend_report(year=2025, vendor="Example Shop", category="electronics")
    assert report["count"] == 1
    assert report["totals"] == {"EUR": 200.0}


def test_spend_report_groupings(seeded: Path) -> None:
    report = server.spend_report()
    by_category = {row["category"]: row for row in report["by_category"]}
    assert by_category["tools"]["count"] == 2
    assert by_category["tools"]["totals"] == {"EUR": 150.5}
    assert by_category["electronics"]["totals"] == {"EUR": 200.0}

    by_vendor = {row["vendor"]: row for row in report["by_vendor"]}
    assert by_vendor["Example Shop"]["count"] == 2
    assert by_vendor["Example Shop"]["totals"] == {"EUR": 300.0}
    assert by_vendor["Heureka"]["totals"] == {"EUR": 50.5}
    assert by_vendor[None]["count"] == 1  # Cable has no vendor
    assert by_vendor[None]["totals"] == {"EUR": 25.0}


def test_spend_report_items_carry_row_details(seeded: Path) -> None:
    report = server.spend_report(year=2026)
    drill = next(row for row in report["items"] if row["name"] == "Drill")
    assert drill["purchase_date"] == "2026-03-01"
    assert drill["price"] == pytest.approx(100.0)
    assert drill["currency"] == "EUR"


def test_spend_report_never_adds_up_currencies(db_file: Path) -> None:
    server.add_item(name="A", category="tools", vendor="Shop", price=100, currency="EUR")
    server.add_item(name="B", category="tools", vendor="Shop", price=1000, currency="czk")
    server.add_item(name="C", category="tools", vendor="Shop", currency="USD")  # no price
    report = server.spend_report()
    expected = {"CZK": 1000, "EUR": 100}
    assert report["totals"] == expected
    assert report["by_category"] == [{"category": "tools", "count": 3, "totals": expected}]
    assert report["by_vendor"] == [{"vendor": "Shop", "count": 3, "totals": expected}]
    assert "total" not in report


def test_spend_report_no_matches(seeded: Path) -> None:
    report = server.spend_report(year=1999)
    assert report["count"] == 0
    assert report["totals"] == {}
    assert report["items"] == []
    assert report["by_category"] == []
    assert report["by_vendor"] == []


# --- warranties_expiring --------------------------------------------------------


def test_warranties_expiring_window_boundaries(db_file: Path) -> None:
    """Window is inclusive on both ends: today and today+days are in;
    yesterday and today+days+1 are out; NULL warranty is skipped."""
    yesterday = server.add_item(name="expired-yesterday")
    today = server.add_item(name="expires-today")
    month = server.add_item(name="expires-in-30")
    edge = server.add_item(name="expires-in-60")
    beyond = server.add_item(name="expires-in-61")
    never = server.add_item(name="no-warranty")
    _set_warranty(yesterday, -1)
    _set_warranty(today, 0)
    _set_warranty(month, 30)
    _set_warranty(edge, 60)
    _set_warranty(beyond, 61)
    _set_warranty(never, None)

    result = server.warranties_expiring(days=60)
    assert [row["name"] for row in result] == ["expires-today", "expires-in-30", "expires-in-60"]
    days_left = {row["name"]: row["days_left"] for row in result}
    assert days_left["expires-today"] == 0
    assert days_left["expires-in-30"] == 30
    assert days_left["expires-in-60"] == 60


def test_warranties_expiring_zero_window(db_file: Path) -> None:
    today = server.add_item(name="today")
    tomorrow = server.add_item(name="tomorrow")
    _set_warranty(today, 0)
    _set_warranty(tomorrow, 1)
    assert [row["name"] for row in server.warranties_expiring(days=0)] == ["today"]


def test_warranties_expiring_custom_window(db_file: Path) -> None:
    item = server.add_item(name="far-out")
    _set_warranty(item, 90)
    assert server.warranties_expiring(days=60) == []
    assert [row["name"] for row in server.warranties_expiring(days=90)] == ["far-out"]


def test_warranties_expiring_sorted_by_date(db_file: Path) -> None:
    later = server.add_item(name="later")
    sooner = server.add_item(name="sooner")
    _set_warranty(later, 50)
    _set_warranty(sooner, 5)
    assert [row["name"] for row in server.warranties_expiring(days=60)] == ["sooner", "later"]


def test_warranties_expiring_skips_what_is_gone(db_file: Path) -> None:
    for status in ("active", "broken", "used up", "sold", "disposed"):
        item = server.add_item(name=status, status=status)
        _set_warranty(item, 10)
    assert {row["name"] for row in server.warranties_expiring()} == {"active", "broken"}


def test_warranties_expiring_rejects_bad_days(db_file: Path) -> None:
    with pytest.raises(ToolError, match="days"):
        server.warranties_expiring(days=-1)
    with pytest.raises(ToolError, match="days"):
        server.warranties_expiring(days=10**9)


# --- update_item ----------------------------------------------------------------


@pytest.fixture
def drill(db_file: Path) -> dict:
    item = server.add_item(
        name="Drill", brand="Bosch", price=89.99, purchase_date="2026-01-01", location="garage"
    )
    with db.connection() as conn:
        conn.execute("UPDATE items SET updated_at = '2000-01-01T00:00:00+00:00'")
    return {**item, "updated_at": "2000-01-01T00:00:00+00:00"}


def test_update_item_changes_only_supplied_fields(drill: dict) -> None:
    updated = server.update_item(drill["id"], status="SOLD", price=0)
    assert updated["updated_at"] > drill["updated_at"]
    assert updated == {**drill, "status": "sold", "remaining": 0, "price": 0, "updated_at": updated["updated_at"]}
    assert server.get_item(drill["id"])["item"] == updated


def test_update_item_clears_fields(drill: dict) -> None:
    updated = server.update_item(drill["id"], clear=["location", "price"], brand="Makita")
    assert (updated["location"], updated["price"], updated["brand"]) == (None, None, "Makita")
    assert updated["purchase_date"] == "2026-01-01"


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"name": " "},
        {"price": -1},
        {"price": float("nan")},
        {"purchase_date": "01.02.2026"},
        {"status": "lost"},
        {"currency": "euro"},
        {"clear": ["name"]},
        {"clear": ["id"]},
        {"clear": ["brand"], "brand": "x"},
    ],
)
def test_update_item_rejects_bad_input(drill: dict, changes: dict) -> None:
    with pytest.raises(ToolError):
        server.update_item(drill["id"], **changes)
    assert server.get_item(drill["id"])["item"] == drill


def test_update_item_not_found(db_file: Path) -> None:
    with pytest.raises(ToolError, match="not found"):
        server.update_item(99, name="x")


# --- add_item with invoice fields ------------------------------------------------


def test_add_item_with_invoice(db_file: Path) -> None:
    item = server.add_item(
        name="Drill", vendor="Shop", purchase_date="2026-01-01", invoice_no="F-1", invoice_total=100
    )
    [invoice] = server.get_item(item["id"])["invoices"]
    assert invoice == item["invoice"]
    assert (invoice["source"], invoice["vendor"], invoice["invoice_no"]) == ("manual", "Shop", "F-1")
    assert (invoice["date"], invoice["total"], invoice["currency"]) == ("2026-01-01", 100, "EUR")
    assert invoice["dedupe_key"]


def test_add_item_links_second_item_to_same_invoice(db_file: Path) -> None:
    first = server.add_item(name="Drill", vendor="Shop s.r.o.", invoice_no="F-1", invoice_total=100)
    second = server.add_item(name="Bits", vendor="SHOP", invoice_no="F1")
    assert second["invoice"]["id"] == first["invoice"]["id"]
    assert len(server.get_item(second["id"])["invoices"]) == 1

    with pytest.raises(ToolError, match="already on file with total"):
        server.add_item(name="Saw", vendor="Shop", invoice_no="F-1", invoice_total=5)
    assert server.search_items("saw") == []  # rolled back


def test_add_item_with_bad_invoice_date_adds_nothing(db_file: Path) -> None:
    with pytest.raises(ToolError, match="ISO date"):
        server.add_item(name="Drill", invoice_date="yesterday")
    assert server.search_items("drill") == []


def test_defaults_can_be_configured(db_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEFAULT_CURRENCY", "usd")
    monkeypatch.setenv("DEFAULT_WARRANTY_MONTHS", "12")
    item = server.add_item("Lamp", purchase_date="2026-01-31")
    assert (item["currency"], item["warranty_until"]) == ("USD", "2027-01-31")
    monkeypatch.setenv("DEFAULT_WARRANTY_MONTHS", "0")
    assert server.add_item("Lamp", purchase_date="2026-01-31")["warranty_until"] is None


def test_tags(db_file: Path) -> None:
    first = server.add_item("Drill", price=90, tags=["Workshop", " flat  renovation", "workshop"])
    second = server.add_item("Shop lamp", price=10, tags=["shop"])
    assert first["tags"] == "flat renovation, workshop"
    assert [i["id"] for i in server.search_items("renovation")] == [first["id"]]
    assert server.search_items("l", tag="SHOP") == [second]  # "workshop" is another tag
    assert server.spend_report(tag="flat renovation")["totals"] == {"EUR": 90.0}

    changed = server.update_item(first["id"], add_tags=["gift", "Workshop"], remove_tags=["flat renovation"])
    assert changed["tags"] == "gift, workshop"
    assert server.update_item(first["id"], remove_tags=["gift", "workshop"])["tags"] is None
    server.update_item(first["id"], add_tags=["x"])
    assert server.update_item(first["id"], clear=["tags"])["tags"] is None
    for bad in ({"add_tags": ["a"], "clear": ["tags"]}, {"add_tags": ["a" * 51]},
                {"add_tags": [f"t{n}" for n in range(31)]}, {"add_tags": [" , "]}):
        with pytest.raises(ToolError):
            server.update_item(first["id"], **bad)
    with pytest.raises(ToolError, match="not found"):
        server.update_item(999, add_tags=["a"])
    many = [f"t{n}" for n in range(30)]
    server.update_item(second["id"], clear=["tags"])
    server.update_item(second["id"], add_tags=many)
    with pytest.raises(ToolError, match="30 tags"):
        server.update_item(second["id"], add_tags=["one more"])


def test_search_by_words_and_filters(db_file: Path) -> None:
    server.add_item("Stolová lampa", vendor="Alfa s. r. o.", category="furniture", purchase_date="2025-05-01")
    server.add_item("Drill", vendor="Beta", tags=["workshop"], purchase_date="2026-05-01", status="broken")
    server.add_item("Old drill", vendor="Beta", status="sold")

    def names(*args, **kwargs) -> list[str]:
        return [row["name"] for row in server.search_items(*args, **kwargs)]

    assert names("LAMPA stolova") == ["Stolová lampa"]
    assert names(vendor="alfa") == names(category="Furniture") == names(year=2025) == ["Stolová lampa"]
    assert names(tag="workshop") == ["Drill"]
    assert names("drill", status="owned") == ["Drill"]
    assert names(vendor="beta") == ["Drill"]
    assert names("old drill") == ["Old drill"]  # gone, but better than "never had one"
    assert names(vendor="beta", status="any") == ["Drill", "Old drill"]  # newest first, no date last
    assert server.spend_report(vendor="alfa")["count"] == 1
    with pytest.raises(ToolError, match="status must be"):
        server.search_items(status="lost")


def test_using_pieces(db_file: Path) -> None:
    item = server.add_item("Capacitor", quantity=20, price=2.0)
    assert (item["quantity"], item["remaining"]) == (20, 20)
    item = server.use_item(item["id"], 8)
    assert (item["quantity"], item["remaining"], item["status"], item["price"]) == (20, 12, "active", 2.0)
    for pieces in (0, -1, 13):
        with pytest.raises(ToolError):
            server.use_item(item["id"], pieces)
    item = server.use_item(item["id"], 12)
    assert (item["remaining"], item["status"]) == (0, "used up")
    with pytest.raises(ToolError, match="only 0 left"):
        server.use_item(item["id"])
    item = server.update_item(item["id"], remaining=5)
    assert (item["remaining"], item["status"]) == (5, "active")
    with pytest.raises(ToolError, match="not found"):
        server.use_item(999)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"status": "sold"}, (10, 0, "sold")),
        ({"status": "Used  up"}, (10, 0, "used up")),
        ({"status": "broken"}, (10, 4, "broken")),
        ({"remaining": 10}, (10, 10, "active")),
        ({"quantity": 5}, (5, 4, "active")),
        ({"remaining": 0, "status": "disposed"}, (10, 0, "disposed")),
        ({"quantity": 3}, None),
        ({"remaining": 11}, None),
        ({"remaining": 2, "status": "sold"}, None),
        ({"remaining": 0, "status": "broken"}, None),
    ],
)
def test_count_and_status_agree(db_file: Path, changes: dict, expected: tuple | None) -> None:
    item = server.add_item("Bulb", quantity=10)
    server.use_item(item["id"], 6)
    if expected is None:
        with pytest.raises(ToolError):
            server.update_item(item["id"], **changes)
        return
    item = server.update_item(item["id"], **changes)
    assert (item["quantity"], item["remaining"], item["status"]) == expected
    if item["status"] in ("sold", "used up", "disposed"):
        assert server.update_item(item["id"], status="active")["remaining"] == 10


def test_untouched_count_follows_the_quantity(db_file: Path) -> None:
    item = server.add_item("Bulb")
    assert server.update_item(item["id"], quantity=6)["remaining"] == 6
    assert server.add_item("Gone", quantity=3, status="sold")["remaining"] == 0


def test_update_items_all_or_none(db_file: Path) -> None:
    ids = [server.add_item(f"Part {n}", tags=["old"])["id"] for n in range(3)]
    done = server.update_items([*ids, ids[0]], category="electronic components", add_tags=["workshop"])
    assert [row["id"] for row in done["changed"]] == ids
    assert {row["tags"] for row in server.search_items(tag="workshop")} == {"old, workshop"}
    with pytest.raises(ToolError, match="999 not found"):
        server.update_items([ids[0], 999], location="Garage")
    assert server.get_item(ids[0])["item"]["location"] is None
    for bad in ({"ids": []}, {"ids": ids}):
        with pytest.raises(ToolError):
            server.update_items(**bad)


def test_overview(db_file: Path) -> None:
    server.add_item("Lamp", vendor="Alfa s.r.o.", price=10, quantity=2, tags=["gift"], category="furniture")
    server.add_item("Desk", vendor="Alfa", price=90, status="sold")
    overview = server.inventory_overview()
    assert (overview["purchases"], overview["pieces_left"]) == (2, 2)
    assert overview["spent"] == {"EUR": 100}
    assert overview["categories"] == {"furniture": 1, "none": 1}
    assert overview["tags"] == {"gift": 1}
    assert list(overview["vendors"].values()) == [2]
    assert overview["by_status"] == {"sold": 1, "active": 1}
    assert overview["waiting_for_approval"] == 0


def test_unknown_filter_names_the_known_ones(db_file: Path) -> None:
    server.add_item("Lamp", tags=["flat renovation"], category="my things")
    with pytest.raises(ToolError, match="in use: flat renovation"):
        server.spend_report(tag="renovation")
    with pytest.raises(ToolError, match="my things"):
        server.search_items(category="stuff")
    assert server.search_items(category="tools") == []  # a real category, just empty


def test_given_away(db_file: Path) -> None:
    phones = server.add_item("Phone", quantity=2, purchase_date="2026-01-01")
    phones = server.update_item(phones["id"], given_to="  Jana  K. ")
    assert (phones["status"], phones["remaining"], phones["given_to"]) == ("given away", 0, "Jana K.")
    scarf = server.add_item("Scarf", given_to="Jana K.")
    assert (scarf["status"], scarf["remaining"]) == ("given away", 0)
    assert len(server.search_items(given_to="jana")) == 2
    assert server.inventory_overview()["given_to"] == {"Jana K.": 2}
    assert server.update_item(phones["id"], given_to="Peter")["given_to"] == "Peter"
    # Back, or gone in another way: nobody has it.
    back = server.update_item(phones["id"], status="active")
    assert (back["remaining"], back["given_to"]) == (2, None)
    assert server.update_item(phones["id"], status="given away")["given_to"] is None
    for bad in ({"status": "sold", "given_to": "Jana"}, {"remaining": 1, "given_to": "Jana"}):
        with pytest.raises(ToolError):
            server.update_item(phones["id"], **bad)
    changed = server.update_items([phones["id"], scarf["id"]], given_to="Eva")
    assert len(changed["changed"]) == 2 == len(server.search_items(given_to="Eva"))


def test_warranty_of_what_was_given_away_still_counts(db_file: Path) -> None:
    item = server.add_item("Phone", given_to="Jana")
    _set_warranty(item, 10)
    assert [row["given_to"] for row in server.warranties_expiring()] == ["Jana"]


def test_comments(db_file: Path) -> None:
    today = date.today()
    day = f"{today.day} {today:%b %Y}"
    item = server.add_item("Capacitor", quantity=10, notes="From the drawer")
    item = server.use_item(item["id"], 2, comment=" weather\nstation ")
    assert item["notes"] == f"From the drawer\n{day}: used 2, weather station"
    item = server.update_item(item["id"], add_comment="Polarity matters")
    assert item["notes"].splitlines()[-1] == f"{day}: Polarity matters"
    assert server.use_item(item["id"])["notes"] == item["notes"]
    assert [row["id"] for row in server.search_items("weather station")] == [item["id"]]
    both = server.update_item(item["id"], notes="New", add_comment="More")
    assert both["notes"] == f"New\n{day}: More"
    with pytest.raises(ToolError, match="nothing to change"):
        server.update_item(item["id"], add_comment="  ")
