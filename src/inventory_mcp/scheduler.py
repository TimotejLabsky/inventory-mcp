"""Scan orchestration: nightly cron, on-demand scans, one at a time."""

from __future__ import annotations

import importlib
import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from inventory_mcp import cancellations, db, documents, rates
from inventory_mcp.config import (
    Account,
    ConfigError,
    Settings,
    load_accounts,
    load_settings,
    local_timezone,
)
from inventory_mcp.extract.llm import LLMSettings
from inventory_mcp.gmail.client import ServiceFactory, build_service, load_tokens
from inventory_mcp.gmail.fetch import ScanResult, scan_account, scan_older, utc_now

logger = logging.getLogger(__name__)

EXTRACT_MODULE = "inventory_mcp.extract.pipeline"

# Email invoices without extracted data that are not already awaiting review.
_UNPROCESSED = """
    FROM invoices AS i
    WHERE i.source = 'email' AND i.extracted_json IS NULL
      AND NOT EXISTS (
        SELECT 1 FROM pending AS p
        WHERE p.status = 'open'
          AND CASE WHEN json_valid(p.payload_json)
                   THEN CAST(json_extract(p.payload_json, '$.invoice_id') AS INTEGER)
              END = i.id
      )
"""

_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat", "sun")


def cron_trigger(expression: str) -> CronTrigger:
    """Parse a standard crontab expression in the configured time zone.

    APScheduler 3.x counts weekdays from Monday=0 whereas crontab uses
    Sunday=0, so numeric weekdays are translated to names.
    """
    try:
        fields = expression.split()
        if len(fields) == 5:
            fields[4] = _weekday_names(fields[4])
        return CronTrigger.from_crontab(" ".join(fields), timezone=local_timezone())
    except (ValueError, IndexError) as exc:
        raise ConfigError(f"SCAN_CRON is invalid: {expression!r}") from exc


def _weekday_names(spec: str) -> str:
    names: list[str] = []
    for part in spec.split(","):
        span, _, step = part.partition("/")
        first, _, last = span.partition("-")
        if not first.isdigit():
            if span == "*" and step:
                first, last = "0", "6"
            else:
                names.append(part)
                continue
        elif not last:
            last = "6" if step else first
        days = range(int(first), int(last) + 1, int(step or 1))
        if not days:
            raise ValueError("empty weekday range")
        names.extend(_WEEKDAYS[day] for day in days)
    return ",".join(names)


def _load_extractor() -> Callable[[int], str] | None:
    """The extraction entry point, or None when it is absent or broken."""
    try:
        return importlib.import_module(EXTRACT_MODULE).process_invoice
    except Exception as exc:
        logger.warning("extraction unavailable, invoices stay unprocessed: %s", exc)
        return None


def _settle_pending() -> None:
    """File waiting entries that have become clear; never stops a scan."""
    try:
        importlib.import_module(EXTRACT_MODULE).settle_pending()
    except Exception:
        logger.exception("waiting entries could not be checked again")
    try:
        cancellations.check()
    except Exception:
        logger.exception("cancelled orders could not be checked")


def process_unextracted(settings: Settings, tried: set[int] | None = None) -> dict[str, int]:
    """Run extraction for new and previously failed invoices; count outcomes.

    Those in ``tried`` are left for the next scan, and new ones are added to it.
    """
    tried = set() if tried is None else tried
    with db.connection(settings.db_path) as conn:
        ids = [row["id"] for row in conn.execute(f"SELECT i.id {_UNPROCESSED} ORDER BY i.id")]
    ids = [i for i in ids if i not in tried]
    if not ids:
        return {}
    tried.update(ids)
    process_invoice = _load_extractor()
    if process_invoice is None:
        return {"unavailable": len(ids)}
    counts: dict[str, int] = {}
    for invoice_id in ids:
        try:
            outcome = process_invoice(invoice_id)
        except Exception:
            logger.exception("extraction of invoice %s crashed", invoice_id)
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


@dataclass
class ScanJob:
    """One scan over one or all accounts (kept in memory; see scan_runs)."""

    job_id: str
    trigger: str
    account: str | None
    started_at: str
    finished_at: str | None = None
    status: str = "running"
    extraction: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    tried: set[int] = field(default_factory=set, repr=False)


def _public(job: ScanJob) -> dict[str, Any]:
    return {key: value for key, value in asdict(job).items() if key != "tried"}


class ScanManager:
    """Runs scans in a background thread, never two at once.

    Configuration is re-read for every scan, so accounts and tokens can be
    added without a restart.
    """

    def __init__(self, service_factory: ServiceFactory = build_service) -> None:
        self._service_factory = service_factory
        self._lock = threading.Lock()
        self._current: ScanJob | None = None
        self._last: ScanJob | None = None
        self._thread: threading.Thread | None = None
        self._scheduler: BackgroundScheduler | None = None
        self._scheduler_error: str | None = None

    # --- scheduling ---------------------------------------------------------

    def start_scheduler(self) -> None:
        """Start the nightly job. Bad configuration is reported, not raised."""
        try:
            settings = load_settings()
            trigger = cron_trigger(settings.scan_cron)
        except ConfigError as exc:
            self._scheduler_error = str(exc)
            logger.error("nightly scan disabled: %s", exc)
            return
        with db.connection(settings.db_path) as conn:
            conn.execute(
                "UPDATE scan_runs SET status = 'interrupted', finished_at = ? "
                "WHERE status = 'running'",
                (utc_now(),),
            )
        for problem in self._config_problems(settings):
            logger.warning("Gmail scan not fully configured: %s", problem)
        if problem := LLMSettings.from_env().problem:
            logger.warning("invoices cannot be read: %s", problem)
        self._scheduler = BackgroundScheduler(timezone=local_timezone())
        self._scheduler.add_job(
            self.start,
            trigger,
            kwargs={"trigger": "cron"},
            id="nightly-scan",
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        self._scheduler.start()

    def stop_scheduler(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None

    # --- running ------------------------------------------------------------

    def start(self, account: str | None = None, trigger: str = "manual") -> dict[str, Any]:
        """Start a scan and return at once; reports the running one if busy."""
        with self._lock:
            if self._current is not None:
                logger.info("scan %s still running; %s scan skipped", self._current.job_id, trigger)
                return {"job_id": self._current.job_id, "status": "already_running"}
            job = ScanJob(uuid.uuid4().hex[:12], trigger, account, utc_now())
            thread = threading.Thread(
                target=self._run, args=(job,), name=f"scan-{job.job_id}", daemon=True
            )
            thread.start()
            self._current, self._thread = job, thread
        return {"job_id": job.job_id, "status": "started"}

    def wait(self, timeout: float | None = None) -> None:
        """Block until the most recently started scan has finished."""
        if self._thread is not None:
            self._thread.join(timeout)

    def select_accounts(self, name: str | None) -> list[Account]:
        """Enabled accounts, or the one called ``name``; raises ConfigError."""
        accounts = [a for a in load_accounts(load_settings().accounts_file) if a.enabled]
        if name is not None:
            accounts = [a for a in accounts if name.lower() in (a.name.lower(), a.email)]
            if not accounts:
                raise ConfigError(f"no enabled account named {name!r}")
        if not accounts:
            raise ConfigError("all accounts are disabled")
        return accounts

    def _run(self, job: ScanJob) -> None:
        try:
            settings = load_settings()
            try:
                accounts = self.select_accounts(job.account)
            except ConfigError as exc:
                job.errors.append(str(exc))
                accounts = []
            for account in accounts:
                self._scan_one(job, account, settings, scan_account)
            _settle_pending()
            self._read(job, settings)
            for account in accounts:
                # Read one step of old mail before fetching the next.
                while not job.errors and self._scan_one(job, account, settings, scan_older):
                    self._read(job, settings)
            rates.refresh()
            self._move_documents(job, settings)
        except Exception as exc:
            logger.exception("scan %s failed", job.job_id)
            job.errors.append(f"unexpected {type(exc).__name__}")
        finally:
            job.finished_at = utc_now()
            job.status = "error" if job.errors else "ok"
            logger.info(
                "scan %s finished: %s, extraction %s", job.job_id, job.status, job.extraction
            )
            with self._lock:
                self._last, self._current = job, None

    @staticmethod
    def _move_documents(job: ScanJob, settings: Settings) -> None:
        try:
            documents.move(settings)
        except OSError as exc:
            logger.error("cannot move documents to INVOICES_DIR: %s", type(exc).__name__)
            job.errors.append(
                "INVOICES_DIR cannot be used; documents stay next to the database until the next scan"
            )

    def _read(self, job: ScanJob, settings: Settings) -> None:
        counts = process_unextracted(settings, job.tried)
        for outcome, count in counts.items():
            job.extraction[outcome] = job.extraction.get(outcome, 0) + count
        if counts:
            _settle_pending()  # an invoice may have settled its order confirmation

    def _scan_one(
        self, job: ScanJob, account: Account, settings: Settings,
        scan: Callable[..., ScanResult | None],
    ) -> bool:
        """Run and record one scan; False if there was nothing left to do."""
        with db.connection(settings.db_path) as conn:
            run_id = conn.execute(
                "INSERT INTO scan_runs (job_id, mailbox, trigger, status, started_at) "
                "VALUES (?, ?, ?, 'running', ?)",
                (job.job_id, account.email, job.trigger, utc_now()),
            ).lastrowid
        result = scan(account, settings, self._service_factory)
        if result is None:
            with db.connection(settings.db_path) as conn:
                conn.execute("DELETE FROM scan_runs WHERE id = ?", (run_id,))
            return False
        if result.error:
            logger.error("scan of account %s: %s", account.name, result.error)
            job.errors.append(f"{account.name}: {result.error}")
        with db.connection(settings.db_path) as conn:
            conn.execute(
                "UPDATE scan_runs SET status = ?, finished_at = ?, mode = ?, messages_seen = ?, "
                "invoices_added = ?, warning = ?, error = ? WHERE id = ?",
                (
                    "error" if result.error else "ok",
                    utc_now(),
                    result.mode,
                    result.messages_seen,
                    result.invoices_added,
                    result.warning,
                    result.error,
                    run_id,
                ),
            )
        return True

    # --- reporting ----------------------------------------------------------

    @staticmethod
    def _config_problems(settings: Settings) -> list[str]:
        problems: list[str] = []
        accounts: list[Account] = []
        try:
            accounts = [a for a in load_accounts(settings.accounts_file) if a.enabled]
            if not accounts:
                problems.append("all accounts are disabled")
        except ConfigError as exc:
            problems.append(str(exc))
        try:
            tokens = load_tokens(settings.gmail_tokens_file)
            problems += [
                f"no Gmail token for account {a.name!r}" for a in accounts if a.email not in tokens
            ]
        except ConfigError as exc:
            problems.append(str(exc))
        return problems

    def status(self) -> dict[str, Any]:
        """Everything ``scan_status`` reports; never raises on bad configuration."""
        problems = [self._scheduler_error] if self._scheduler_error else []
        names: dict[str, str] = {}
        try:
            settings = load_settings()
        except ConfigError as exc:
            if str(exc) not in problems:
                problems.append(str(exc))
        else:
            problems += self._config_problems(settings)
            if problem := LLMSettings.from_env().problem:
                problems.append(f"invoices cannot be read: {problem}")
            try:
                names = {a.email: a.name for a in load_accounts(settings.accounts_file)}
            except ConfigError:
                pass  # already listed in problems

        with db.connection() as conn:
            states = {row["account"]: row for row in conn.execute("SELECT * FROM scan_state")}
            runs = {
                row["mailbox"]: row
                for row in conn.execute(
                    "SELECT * FROM scan_runs WHERE id IN "
                    "(SELECT MAX(id) FROM scan_runs GROUP BY mailbox)"
                )
            }
            unprocessed = conn.execute(f"SELECT COUNT(*) {_UNPROCESSED}").fetchone()[0]

        accounts = []
        for mailbox in dict.fromkeys([*names, *states, *runs]):
            state, run = states.get(mailbox), runs.get(mailbox)
            accounts.append(
                {
                    "account": names.get(mailbox, mailbox),
                    "last_successful_scan_at": state["last_scan_at"] if state else None,
                    "items_seen": state["items_seen"] if state else None,
                    "last_run": (
                        {k: run[k] for k in run.keys() if k not in ("id", "mailbox")}
                        if run
                        else None
                    ),
                }
            )

        with self._lock:
            current, last = self._current, self._last
        job = self._scheduler.get_job("nightly-scan") if self._scheduler else None
        return {
            "running": _public(current) if current else None,
            "last_job": _public(last) if last else None,
            "next_scheduled_scan": job.next_run_time.isoformat() if job else None,
            "configuration_problems": problems,
            "unprocessed_invoices": unprocessed,
            "accounts": accounts,
        }


scan_manager = ScanManager()
"""The process-wide manager used by the MCP tools and the server's main()."""
