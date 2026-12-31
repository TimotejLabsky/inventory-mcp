"""Small server-rendered web interface: items, approvals and found invoices.

It has no login of its own. The reverse proxy signs users in and names them in
a request header (``WEB_UI_USER_HEADER``, e.g. ``Remote-User``); the network must
make sure that nothing else can reach these pages. Without that setting the
interface is off. What the pages show comes from e-mailed documents, so everything
is escaped and the CSP allows no script but our own copy of htmx. They also work
without it.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from jinja2 import Environment, PackageLoader, StrictUndefined
from mcp.server.mcpserver import MCPServer
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from inventory_mcp import approvals, categories, db, doubt, store
from inventory_mcp.config import load_settings, local_timezone
from inventory_mcp.models import GONE, VALID_STATUSES
from inventory_mcp.scheduler import scan_manager
from inventory_mcp.web import queries

logger = logging.getLogger(__name__)

USER_HEADER = "WEB_UI_USER_HEADER"
MAX_FORM_BYTES = 256 * 1024
STATIC = Path(__file__).parent / "static"
THEMES = ("auto", "light", "dark")
THEME_COOKIE = "inventory_theme"
INVOICE_FIELDS = store.INVOICE_FIELDS
PENDING_ITEM_FIELDS = (
    "name", "price", "quantity", "category", "warranty_months", "brand", "model", "serial", "notes",
    "status", "given_to",
)
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; "
    "img-src 'self'; "
    "frame-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}
SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}
MESSAGES = {
    "approved": "Approved. The items are in your inventory.",
    "rejected": "Rejected. Nothing was added.",
    "returned": "Marked as returned.",
    "same": "Filed as the same purchase. Nothing was added.",
    "saved": "Changes saved.",
    "scan": "Scan started.",
    "busy": "A scan is already running.",
}

DOCUMENT_KINDS = {
    "invoice": "Invoice", "receipt": "Receipt", "order_confirmation": "Order confirmation",
    "credit_note": "Credit note", "other": "Other document",
}

LANDING_PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>Inventory</title>
<h1>Inventory</h1><p>This server is running, but its web interface is switched off.</p>
"""


class PageError(Exception):
    """Shown to the user as a plain error page."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# --- formatting -------------------------------------------------------------


def _day(value: str | None) -> str:
    """``2026-11-03`` or a UTC timestamp as ``3 Nov 2026`` in local time."""
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo is not None:
        moment = moment.astimezone(local_timezone())
    return f"{moment.day} {moment:%b %Y}"


def _moment(value: str | None) -> str:
    if not value:
        return ""
    moment = datetime.fromisoformat(value).astimezone(local_timezone())
    return f"{moment.day} {moment:%b %Y, %H:%M}"


def _money(amount: float | None, currency: str | None) -> str:
    if amount is None:
        return ""
    if symbol := SYMBOLS.get(currency or ""):
        return f"{symbol}{amount:,.2f}"
    return f"{amount:,.2f} {currency or ''}".strip()


templates = Environment(
    loader=PackageLoader("inventory_mcp.web"), autoescape=True, undefined=StrictUndefined,
    trim_blocks=True, lstrip_blocks=True,
)
templates.filters.update(day=_day, moment=_moment, money=_money, shop=store.short_vendor, state=queries.state,
                         paper=store.paper)


def _page(name: str, request: Request, status: int = 200, **context: Any) -> Response:
    with db.connection() as conn:
        waiting = conn.execute("SELECT COUNT(*) FROM pending WHERE status = 'open'").fetchone()[0]
    theme = request.cookies.get(THEME_COOKIE)
    context = {
        "theme": theme if theme in THEMES else "auto", "themes": THEMES,
        "message": MESSAGES.get(request.query_params.get("done", "")),
        "error": None, **context, "waiting": waiting,
    }
    return HTMLResponse(templates.get_template(name).render(context), status, headers=HEADERS)


# --- request handling -------------------------------------------------------


def _check_origin(request: Request) -> None:
    """Refuse forms posted from another site, including sibling subdomains."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        same = site == "same-origin"
    else:
        origin = request.headers.get("origin", "")
        same = bool(origin) and urlsplit(origin).netloc == request.headers.get("host")
    if not same:
        raise PageError(403, "This form was sent from another site, so it was ignored.")


async def _form(request: Request) -> dict[str, str]:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise PageError(413, "The form is too large.")
    try:
        pairs = parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=5000)
    except ValueError as exc:
        raise PageError(400, "The form could not be read.") from exc
    return {key: value.strip() for key, value in pairs}


Handler = Callable[[Request, dict[str, str]], Response]


def _endpoint(handler: Handler) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        header = os.environ.get(USER_HEADER, "").strip()
        if not header:
            if request.url.path == "/":
                return HTMLResponse(LANDING_PAGE)
            return Response("Not found", 404)
        if not request.headers.get(header):
            return Response("Not signed in", 403)
        try:
            form: dict[str, str] = {}
            if request.method == "POST":
                _check_origin(request)
                form = await _form(request)
            return await run_in_threadpool(handler, request, form)
        except PageError as exc:
            return await run_in_threadpool(
                _page, "error.html", request, exc.status, error=str(exc)
            )

    return endpoint


def _id(request: Request) -> int:
    return int(request.path_params["id"])


def _number(text: str, field: str) -> float | None:
    """Read ``1 234,50``, ``1,234.50`` or ``1234.5``."""
    text = re.sub(r"[\s€$£]", "", text)
    if not text:
        return None
    if "," in text and "." in text:
        thousands = "," if text.rfind(".") > text.rfind(",") else "."
        text = text.replace(thousands, "")
    text = text.replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?", text):
        raise ValueError(f"{field} is not a number")
    return float(text)


def _whole(text: str | None, field: str) -> int | None:
    if not text:
        return None
    if not re.fullmatch(r"[0-9]{1,6}", text):
        raise ValueError(f"{field} is not a whole number")
    return int(text)


# --- pages ------------------------------------------------------------------


def _filters(request: Request) -> dict[str, Any]:
    params = request.query_params
    filters: dict[str, Any] = {"q": params.get("q", "").strip()[:200]}
    for facet in queries.FACETS:
        values = (value.strip().lower() for value in params.getlist(facet))
        filters[facet] = sorted({value for value in values if value})
    for bound in ("min", "max"):
        try:
            filters[bound] = _number(params.get(bound, ""), bound)
        except ValueError:
            filters[bound] = None  # half-typed; show everything rather than an error
    filters.update(new=params.get("new") == "1", missing=params.get("missing") == "1",
                   doubt=params.get("doubt") == "1")
    view = params.get("view", "")
    if view not in queries.VIEWS:  # an old link to things sold, say, must still show them
        view = "gone" if filters["status"] and set(filters["status"]) <= set(GONE) else "have"
    filters["view"] = view
    if view != "all":
        filters["status"] = [s for s in filters["status"] if (s in GONE) == (view == "gone")]
    return filters


def _address(filters: dict[str, Any], by: str) -> str:
    """Link to the list with these filters."""
    pairs: list[tuple[str, str]] = []
    for key, value in filters.items():
        if key == "view" and value == "have":
            continue
        if isinstance(value, list):
            pairs += [(key, one) for one in value]
        elif value is True:
            pairs.append((key, "1"))
        elif isinstance(value, float):
            pairs.append((key, f"{value:g}"))
        elif value:
            pairs.append((key, value))
    if by != "bought":
        pairs.append(("by", by))
    return "/?" + urlencode(pairs) if pairs else "/"


def _quick(rows: list[dict[str, Any]], filters: dict[str, Any], by: str) -> list[dict[str, Any]]:
    """One-click filters. Each switches on or off and keeps the rest."""
    offers: tuple[tuple[str, str, Any, Any], ...] = (
        (f"Added in the last {queries.NEW_DAYS} days", "new", True, False),
        ("Bought this year", "year", [str(date.today().year)], []),
        ("Warranty ending soon", "warranty", ["soon"], []),
        ("100 and more", "min", 100.0, None),
        ("Details missing", "missing", True, False),
        ("Probably gone", "doubt", True, False),
    )
    result = []
    for title, key, value, off in offers:
        on = filters[key] == value
        count = queries.pieces(queries.select(rows, {**filters, key: value}))
        if on or count:
            href = _address({**filters, key: off if on else value}, by)
            result.append({"title": title, "on": on, "count": count, "href": href})
    return result


def items_page(request: Request, form: dict[str, str]) -> Response:
    by = request.query_params.get("by", "")
    by = by if by in queries.ORDERS else "bought"
    filters = _filters(request)
    with db.connection() as conn:
        found = queries.items(conn)
    everything = queries.in_view(found, filters["view"])
    views = [
        {"value": view, "title": title, "on": view == filters["view"], "count": queries.pieces(
            queries.select(queries.in_view(found, view), {**filters, "status": []}))}
        for view, title in queries.VIEWS.items()
    ]
    rows = queries.in_order(queries.select(everything, filters), by)
    shown = rows[: queries.MAX_ROWS]
    covered = [row for row in rows if row["facets"]["warranty"][0] in ("soon", "running")]
    response = _page(
        "items.html", request, unfolded=request.query_params.getlist("more"), groups=queries.sections(shown, by), by=by, filters=filters,
        facets={facet: queries.options(everything, filters, facet) for facet in queries.FACETS},
        quick=_quick(everything, filters, by), clear=_address({"view": filters["view"]}, by), views=views,
        active=sum(len(v) if isinstance(v, list) else v not in ("", None, False)
                   for key, v in filters.items() if key != "view"),
        count=len(shown), truncated=len(rows) > len(shown), empty=not found,
        pieces=queries.pieces(rows), totals=queries.totals(rows), covered=queries.pieces(covered),
        today=date.today(), warranty=queries.warranty,
    )
    response.headers["HX-Push-Url"] = _address(filters, by)  # without the empty fields
    return response


def item_page(
    request: Request, form: dict[str, str], error: str | None = None, status: int = 200
) -> Response:
    with db.connection() as conn:
        item = queries.item(conn, _id(request))
        if item is None:
            raise PageError(404, "There is no such item.")
        invoices = queries.item_invoices(conn, _id(request))
        tags, people = queries.tags(conn), queries.people(conn)
        known = list(categories.described(conn))
        old = doubt.find(conn, [item]).get(item["id"])
    return _page(
        "item.html", request, status, item=item, doubt=old.reason if old else None, people=people, gone=item["status"] in GONE, tags=tags, item_tags=store.split_tags(item["tags"]), values={**item, **form}, invoices=invoices,
        statuses=VALID_STATUSES, categories=known, error=error, today=date.today(), warranty=queries.warranty,
    )


def save_item(request: Request, form: dict[str, str]) -> Response:
    form = {field: form[field] for field in store.ITEM_FIELDS if field in form}
    try:
        changes: dict[str, Any] = {field: value or None for field, value in form.items()}
        if "price" in form:
            changes["price"] = _number(form["price"], "price")
        if "quantity" in form:
            changes["quantity"] = _whole(form["quantity"], "quantity") or 1
        if "remaining" in form:
            changes["remaining"] = _whole(form["remaining"], "pieces left") or 0
        if not changes:
            raise ValueError("nothing to change")
        with db.connection() as conn:
            if not store.update_item(conn, _id(request), changes):
                raise PageError(404, "There is no such item.")
    except ValueError as exc:
        return item_page(request, form, f"Not saved: {exc}.", 422)
    return RedirectResponse(f"/items/{_id(request)}?done=saved", 303)


def mark_item(request: Request, form: dict[str, str]) -> Response:
    """The line under the comments: a comment, what happened to the item, or both."""
    what, comment = form.get("what", ""), form.get("comment", "")
    try:
        with db.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            item = queries.item(conn, _id(request))
            if item is None:
                raise PageError(404, "There is no such item.")
            changes: dict[str, Any] = {}
            event = ""
            if what == "used":
                pieces = _whole(form.get("pieces"), "pieces") or 1
                if not 1 <= pieces <= item["remaining"]:
                    raise ValueError(f"only {item['remaining']} left")
                changes["remaining"] = item["remaining"] - pieces
                event = f"used {pieces}"
            elif what == "kept":
                changes["kept_on"] = date.today().isoformat()
            elif what in VALID_STATUSES:
                changes["status"] = what
                if what == "given away":
                    changes["given_to"] = form.get("given_to") or None
                event = "" if what == "active" else queries.state({"given_to": None, **changes}).lower()
                if changes.get("given_to"):
                    event = f"given to {changes['given_to']}"
            elif what != "comment":
                raise PageError(400, "Choose what happened to the item.")
            elif not comment.strip():
                raise ValueError("the comment is empty")
            changes["notes"] = store.with_comment(item["notes"], comment, event)
            store.update_item(conn, _id(request), changes)
    except ValueError as exc:
        return item_page(request, {}, f"Not saved: {exc}.", 422)
    return RedirectResponse(f"/items/{_id(request)}?done=saved", 303)


def pending_page(request: Request, form: dict[str, str]) -> Response:
    with db.connection() as conn:
        rows = conn.execute("SELECT * FROM pending WHERE status = 'open' ORDER BY id").fetchall()
        entries = [approvals.row_to_dict(row) for row in rows]
        groups = {group["id"]: group for group in approvals.groups(conn)}
    grouped = {i for group in groups.values() for i in group["pending_ids"]}
    entries = [entry for entry in entries if entry["id"] in groups or entry["id"] not in grouped]
    return _page("pending.html", request, groups=groups,
                 entries=[_with_payload(entry) for entry in entries])


def _with_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """Give the templates complete, well-formed fields whatever is stored."""
    payload = entry["payload"] if isinstance(entry["payload"], dict) else {}
    invoice = payload.get("invoice") or {}
    items = [item for item in payload.get("items") or [] if isinstance(item, dict)]
    return {
        **entry,
        "invoice_id": payload.get("invoice_id"),
        "invoice": {field: invoice.get(field) for field in INVOICE_FIELDS},
        "items": [{field: item.get(field) for field in PENDING_ITEM_FIELDS} for item in items],
        "returned": payload.get("returned") or [],
        "cancelled": bool(payload.get("cancelled_items")),
    }


def _open_entry(request: Request) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM pending WHERE id = ?", (_id(request),)).fetchone()
    if row is None:
        raise PageError(404, "There is no such invoice to approve.")
    if row["status"] != "open":
        raise PageError(409, "This invoice has already been dealt with.")
    return _with_payload(approvals.row_to_dict(row))


def review_page(request: Request, form: dict[str, str]) -> Response:
    return _review(request, _open_entry(request))


def _review(
    request: Request, entry: dict[str, Any], error: str | None = None, status: int = 200
) -> Response:
    with db.connection() as conn:
        found = queries.invoice(conn, entry["invoice_id"])
        people = queries.people(conn)
        known = list(categories.described(conn))
        candidates = approvals.return_candidates(conn, entry["payload"])
        group = next((g for g in approvals.groups(conn) if entry["id"] in g["pending_ids"]), None)
    return _page(
        "review.html", request, status, entry=entry, found=found, group=group, people=people,
        candidates=candidates if entry["kind"] == approvals.RETURN else [],
        blank=dict.fromkeys(PENDING_ITEM_FIELDS), categories=known, error=error,
    )


def _group(request: Request) -> dict[str, Any]:
    with db.connection() as conn:
        found = approvals.groups(conn)
    group = next((g for g in found if _id(request) in g["pending_ids"]), None)
    if group is None:
        raise PageError(409, "These documents have already been dealt with.")
    return group


def group_page(
    request: Request, form: dict[str, str], error: str | None = None, status: int = 200
) -> Response:
    group = _group(request)
    documents = group["documents"]
    differs = {
        field for field in ("kind", "vendor", "invoice_no", "date", "total")
        if len({document[field] for document in documents}) > 1
    }
    return _page("group.html", request, status, group=group, documents=documents,
                 differs=differs, filed=any(d["state"] == "in the inventory" for d in documents),
                 kinds=DOCUMENT_KINDS, error=error)


def resolve_group(request: Request, form: dict[str, str]) -> Response:
    ids = _group(request)["pending_ids"]
    if form.get("shown") != ",".join(map(str, ids)):
        return group_page(request, {}, "Nothing was changed: the documents are not the same "
                                       "as before. Please look again.", 409)
    decision = form.get("decision", "")
    if decision == "different":
        add = ids
    elif decision == "none":
        add = []
    elif decision == "pick":
        add = [i for i in ids if f"add.{i}" in form]
    elif decision in {f"keep.{i}" for i in ids}:
        add = [int(decision.removeprefix("keep."))]
    else:
        raise PageError(400, "Choose what to do with the documents.")
    try:
        with db.connection() as conn:
            approvals.resolve_group(conn, add, [i for i in ids if i not in add])
    except ValueError as exc:
        return group_page(request, {}, f"Nothing was changed: {exc}.", 422)
    return RedirectResponse(f"/pending?done={'approved' if add else 'same'}", 303)


def resolve_entry(request: Request, form: dict[str, str]) -> Response:
    entry = _open_entry(request)
    if form.get("action") == "reject":
        with db.connection() as conn:
            approvals.resolve(conn, _id(request), "reject")
        return RedirectResponse("/pending?done=rejected", 303)
    if entry["kind"] == approvals.RETURN and form.get("action") == "return":
        chosen = [int(m[1]) for key in form if (m := re.fullmatch(r"returned\.(\d{1,12})", key))]
        try:
            with db.connection() as conn:
                approvals.resolve_return(conn, _id(request), chosen)
        except ValueError as exc:
            return _review(request, entry, f"Nothing was changed: {exc}.", 422)
        return RedirectResponse("/pending?done=returned", 303)
    if form.get("action") != "approve":
        raise PageError(400, "Choose to approve or reject the invoice.")

    # Keep what was typed, so a mistake does not lose the other corrections.
    typed_invoice = {field: form.get(f"invoice.{field}") or None for field in INVOICE_FIELDS}
    typed_items = []
    indexes = sorted({int(m[1]) for key in form if (m := re.fullmatch(r"item\.(\d{1,4})\.name", key))})
    for index in indexes:
        item = {field: form.get(f"item.{index}.{field}") or None for field in PENDING_ITEM_FIELDS}
        if not item["status"]:  # unticked again after typing a name
            item["given_to"] = None
        if any(item.values()) and f"item.{index}.drop" not in form:
            typed_items.append(item)
    entry = {**entry, "invoice": typed_invoice, "items": typed_items}
    try:
        invoice = {**typed_invoice, "total": _number(typed_invoice["total"] or "", "total")}
        items = []
        for item in typed_items:
            items.append({
                **item,
                "price": _number(item["price"] or "", "price"),
                "quantity": _whole(item["quantity"], "quantity"),
                "warranty_months": _whole(item["warranty_months"], "warranty months"),
            })
        with db.connection() as conn:
            approvals.resolve(conn, _id(request), "edit", {"invoice": invoice, "items": items})
    except ValueError as exc:
        return _review(request, entry, f"Not approved: {exc}.", 422)
    return RedirectResponse("/pending?done=approved", 303)


def categories_page(
    request: Request, form: dict[str, str], error: str | None = None, status: int = 200
) -> Response:
    with db.connection() as conn:
        known = categories.listing(conn)
    return _page("categories.html", request, status, categories=known, error=error)


def save_category(request: Request, form: dict[str, str]) -> Response:
    action, name = form.get("action"), form.get("name", "")
    try:
        with db.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if action == "remove":
                if any(c["items"] for c in categories.listing(conn) if c["name"] == categories.clean(name)):
                    raise ValueError("the category has purchases; give it the name of another one instead")
                categories.remove(conn, name)
            elif action in ("save", "add"):
                if action == "add" and categories.clean(name) in categories.described(conn):
                    raise ValueError("there is a category with this name")
                categories.save(
                    conn, name, new_name=form.get("new_name"),
                    description=form.get("description"), years=_whole(form.get("years"), "years"),
                )
            else:
                raise PageError(400, "Choose what to do with the category.")
    except ValueError as exc:
        return categories_page(request, {}, f"Not saved: {exc}.", 422)
    return RedirectResponse("/categories?done=saved", 303)


def found_page(request: Request, form: dict[str, str]) -> Response:
    with db.connection() as conn:
        rows = queries.found_invoices(conn)
        runs = queries.recent_runs(conn)
    status = scan_manager.status()
    return _page(
        "found.html", request, rows=rows[: queries.MAX_ROWS], runs=runs, scan=status,
        truncated=len(rows) > queries.MAX_ROWS,
    )


def start_scan(request: Request, form: dict[str, str]) -> Response:
    started = scan_manager.start()["status"] == "started"
    return RedirectResponse(f"/found?done={'scan' if started else 'busy'}", 303)


def invoice_pdf(request: Request, form: dict[str, str]) -> Response:
    with db.connection() as conn:
        row = queries.invoice(conn, _id(request))
    settings = load_settings()
    roots = [folder.resolve() for folder in (settings.invoices_dir, settings.archive_dir) if folder]
    path = Path(row["pdf_path"]).resolve() if row and row["pdf_path"] else None
    if path is None or not any(map(path.is_relative_to, roots)) or not path.is_file():
        raise PageError(404, "There is no document for this invoice.")
    email = path.suffix == store.EMAIL_SUFFIX  # plain text: nothing in it can run or load
    return FileResponse(
        path, media_type="text/plain" if email else "application/pdf",
        filename=f"invoice-{_id(request)}{store.EMAIL_SUFFIX if email else '.pdf'}",
        content_disposition_type="inline",
        headers={
            **HEADERS,
            # Shown in a frame on our own pages only.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
            "object-src 'self'; frame-ancestors 'self'",
        },
    )


def set_theme(request: Request, form: dict[str, str]) -> Response:
    theme = form.get("theme")
    if theme not in THEMES:
        raise PageError(400, "Choose auto, light or dark.")
    # Back to the page the switch was used on, by path only: never to another site.
    back = urlsplit(request.headers.get("referer", ""))
    path = "/" + back.path.lstrip("/") + (f"?{back.query}" if back.query else "")
    response = RedirectResponse(path, 303)
    response.set_cookie(
        THEME_COOKIE, theme, max_age=365 * 86400, httponly=True, samesite="lax",
        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
    )
    return response


def _static(name: str, media_type: str) -> Handler:
    def handler(request: Request, form: dict[str, str]) -> Response:
        return FileResponse(STATIC / name, media_type=media_type, headers={
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache",
        })

    return handler


ROUTES: tuple[tuple[str, str, Handler], ...] = (
    ("GET", "/", items_page),
    ("GET", "/items/{id:int}", item_page),
    ("POST", "/items/{id:int}", save_item),
    ("POST", "/items/{id:int}/mark", mark_item),
    ("GET", "/pending", pending_page),
    ("GET", "/pending/group/{id:int}", group_page),
    ("POST", "/pending/group/{id:int}", resolve_group),
    ("GET", "/pending/{id:int}", review_page),
    ("POST", "/pending/{id:int}", resolve_entry),
    ("GET", "/categories", categories_page),
    ("POST", "/categories", save_category),
    ("GET", "/found", found_page),
    ("POST", "/scan", start_scan),
    ("GET", "/invoices/{id:int}/pdf", invoice_pdf),
    ("POST", "/theme", set_theme),
    ("GET", "/style.css", _static("style.css", "text/css")),
    ("GET", "/icon.svg", _static("icon.svg", "image/svg+xml")),
    ("GET", "/htmx.js", _static("htmx-2.0.11.min.js", "text/javascript")),
)


def register(mcp: MCPServer) -> None:
    """Add the pages to the server's HTTP app."""
    for method, path, handler in ROUTES:
        mcp.custom_route(path, methods=[method], include_in_schema=False)(_endpoint(handler))
