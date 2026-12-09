"""Command-line entrypoint: ``python -m app.cli <command>``.

Commands: ``init-db``, ``backup-db``, ``check-config``, ``check-tls``, ``sync-ado``, ``evaluate-drift``,
``ingest-circleback``, ``notify``, ``run-daily``, ``weekly-report``, ``export-target-dates`` and
``import-target-dates``.
Exit codes: 0 ok, 1 config error, 2 run failure.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from app import __version__, db
from app.clients.ado_client import AdoError
from app.clients.circleback_client import CirclebackError
from app.clients.graph_client import GraphError, graph_status
from app.clients.llm_client import LLMError
from app.clients.tls import (
    TLSConfigError,
    default_ssl_context,
    extra_ca_location,
    find_extra_ca_files,
    probe_tls,
)
from app.config import AppConfig, ConfigError, RuntimeSettings, Secrets, configure_logging, load_config
from app.services import reconciler as rc
from app.services import target_dates as td
from app.services import weekly_report as wr
from app.services.delta_engine import NoSnapshotError, evaluate_drift
from app.services.notifier import NotEvaluatedError, NotifierAlreadyRunning, governance_mode, run_notifier
from app.services.scheduler import run_daily
from app.services.standup_ingest import CirclebackDisabledError, IngestAlreadyRunning, run_circleback_ingest
from app.services.sync_service import run_ado_sync


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Delivery Governance Engine CLI")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="Path to lead-config.yaml (default: $CONFIG_PATH)")
    parser.add_argument("--db", help="Path to SQLite DB (default: $DB_PATH)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Create or migrate the SQLite database")
    backup = sub.add_parser("backup-db", help="Copy the SQLite database to a backup file (safe while the app runs)")
    backup.add_argument("--to", type=Path, metavar="PATH",
                        help="Backup file (default: backups/pulse_history-<UTC time>.db next to the database)")
    sub.add_parser("check-config", help="Validate lead-config.yaml and print the effective mode")
    sub.add_parser("sync-ado", help="Run one ADO Area Path discovery + snapshot sync")
    drift = sub.add_parser("evaluate-drift", help="Evaluate drift alerts and write the daily digest")
    drift.add_argument("--date", type=_iso_date, help="Snapshot date (YYYY-MM-DD; default: the latest)")
    drift.add_argument("--markdown", action="store_true", help="Print the digest as Markdown instead of the summary")
    ingest = sub.add_parser(
        "ingest-circleback",
        help="Ingest Circleback standups and reconcile them with ADO through the configured LLM",
    )
    ingest.add_argument(
        "--file", action="append", type=Path, metavar="PATH",
        help="Import a meeting JSON file (webhook payload format; an array of meetings is accepted) instead of "
             "polling. Repeatable.",
    )
    ingest.add_argument("--force", action="store_true", help="Re-run reconciliations that are already up to date")
    notify = sub.add_parser(
        "notify",
        help="Run the notifier: save the lead digest and handle member check-ins for the current mode",
    )
    notify.add_argument("--dry-run", action="store_true", help="Record previews only; never call Outlook")
    daily = sub.add_parser("run-daily", help="Sync ADO, ingest standups, evaluate drift, then run the notifier")
    daily.add_argument("--dry-run", action="store_true", help="Run the notifier step as a dry run")
    weekly = sub.add_parser(
        "weekly-report", help="One member's weekly summary, built from stored ADO snapshots and standup notes",
    )
    weekly.add_argument("--member", required=True, help="The member's email")
    weekly.add_argument("--week", type=_iso_date, help="Any day of the week (YYYY-MM-DD; default: this week)")
    weekly.add_argument("--format", choices=("text", "csv", "json"), default="text")
    weekly.add_argument("--output", type=Path, metavar="PATH", help="Write to this file instead of standard output")
    weekly.add_argument("--gist", action="store_true",
                        help="Have the LLM write the gist of the week first, if none is written for these standups")
    weekly.add_argument("--rewrite-gist", action="store_true", help="Have the LLM write a new gist of the week first")
    weekly.add_argument("--daily", action="store_true", help="CSV: one row per standup line instead of per item")
    export_td = sub.add_parser(
        "export-target-dates",
        help="Write the latest work items as a CSV sheet with Dev complete, QA automation and QA sign-off columns",
    )
    export_td.add_argument("--output", type=Path, metavar="PATH", help="CSV file to write (default: stdout)")
    import_td = sub.add_parser(
        "import-target-dates", help="Read milestone dates from an edited sheet (CSV) and refresh drift alerts",
    )
    import_td.add_argument("file", metavar="FILE", help="The edited CSV file, or - to read it from stdin")
    import_td.add_argument("--dry-run", action="store_true", help="Check the file and show the changes; save nothing")
    tls = sub.add_parser("check-tls", help="Diagnose HTTPS trust (corporate proxy / antivirus inspection)")
    tls.add_argument("urls", nargs="*", help="URLs to probe (default: the configured ADO base URL)")
    return parser


def _today(cfg: AppConfig) -> date:
    return datetime.now(UTC).astimezone(cfg.tz).date()


def _iso_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from exc


def check_tls(urls: list[str]) -> int:
    location = extra_ca_location()
    files = find_extra_ca_files(location)
    print(f"Extra CA certificates ({location}): " + (", ".join(f.name for f in files) if files else "none"))
    try:
        ctx = default_ssl_context()
    except TLSConfigError as exc:
        print(f"CA ERROR: {exc}", file=sys.stderr)
        return 1
    failures = 0
    for url in urls:
        parts = urlsplit(url if "://" in url else f"https://{url}")
        host, port = parts.hostname or url, parts.port or 443
        result = probe_tls(host, port, ctx=ctx)
        print(f"{host}:{port}  {'OK  ' if result.ok else 'FAIL'}  {result.detail}")
        for cert in result.presented_chain:
            print(f"    presented: subject: {cert['subject']}\n               issuer:  {cert['issuer']}")
        if not result.ok:
            failures += 1
    if failures:
        print(
            "\nIf verification failed with a 'self-signed certificate in certificate chain', HTTPS is being\n"
            "inspected by a proxy, VPN or antivirus. Export the root CA named in the 'issuer' lines above\n"
            "(Windows: certmgr.msc > Trusted Root Certification Authorities > Export, Base-64 .CER), save it\n"
            "in ./certs/ and restart: docker compose up -d --force-recreate"
        )
    return 2 if failures else 0


def _load_payloads(files: list[Path]) -> list[object]:
    payloads: list[object] = []
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        payloads.extend(data if isinstance(data, list) else [data])
    return payloads


def ingest_circleback(cfg: AppConfig, db_path: str, *, files: list[Path] | None, force: bool) -> int:
    db.init_db(db_path)
    try:
        payloads = _load_payloads(files) if files else None
    except (OSError, ValueError) as exc:
        print(f"CIRCLEBACK INGEST FAILED: cannot read meeting file: {exc}", file=sys.stderr)
        return 2
    try:
        summary = run_circleback_ingest(cfg, Secrets(), db_path, payloads=payloads, source="file", force=force)
    except (CirclebackDisabledError, IngestAlreadyRunning, CirclebackError, LLMError) as exc:
        print(f"CIRCLEBACK INGEST FAILED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary.to_dict(), indent=2))
    return 0 if summary.status == "success" else 2


def weekly_report(cfg: AppConfig, db_path: str, *, member: str, week: str | None, fmt: str,
                  output: Path | None, gist: bool = False, rewrite_gist: bool = False, daily: bool = False) -> int:
    db.init_db(db_path)
    rc.recheck_stored_standups(cfg, db_path)  # rows stored before the mention check get it (no LLM)
    today = _today(cfg)
    try:
        span = wr.Week.parse(week, today)
        if gist or rewrite_gist:
            result = wr.write_weekly_gist(cfg, Secrets(), db_path, member, span, today=today, rewrite=rewrite_gist)
            report = result.report
            if result.status == "failed":
                print(f"The LLM could not write the gist: {result.error}", file=sys.stderr)
        else:
            with db.session(db_path) as conn:
                report = wr.build_weekly_report(conn, cfg, member, span, today=today)
    except (wr.WeekError, wr.UnknownMemberError) as exc:
        print(f"WEEKLY REPORT FAILED: {exc}", file=sys.stderr)
        return 2
    layout = wr.LAYOUT_DAILY if daily else wr.LAYOUT_WEEK
    renderers = {"text": wr.render_text, "csv": lambda r: wr.render_csv(r, layout)}
    rendered = renderers.get(fmt, lambda r: json.dumps(r, indent=2) + "\n")(report)
    if output:
        output.write_text(rendered, encoding="utf-8", newline="")
        print(f"Wrote {output}")
    else:
        sys.stdout.write(rendered.lstrip("\ufeff"))
    return 0


def export_target_dates(cfg: AppConfig, db_path: str, output: Path | None) -> int:
    db.init_db(db_path)
    with db.session(db_path) as conn:
        snapshot_date = db.latest_snapshot_date(conn)
        if snapshot_date is None:
            print("EXPORT FAILED: no ADO snapshot yet; run sync-ado first.", file=sys.stderr)
            return 2
        rows = td.export_rows(conn, cfg, snapshot_date)
    rendered = td.render_export_csv(rows)
    if output:
        output.write_text(rendered, encoding="utf-8", newline="")
        print(f"Wrote {len(rows)} work item(s) from the {snapshot_date} snapshot to {output}")
    else:
        sys.stdout.write(rendered.lstrip("\ufeff"))
    return 0


def import_target_dates(cfg: AppConfig, db_path: str, file: str, *, dry_run: bool) -> int:
    db.init_db(db_path)
    try:
        data = sys.stdin.buffer.read() if file == "-" else Path(file).read_bytes()
        result = td.import_sheet(cfg, db_path, data, source="stdin" if file == "-" else Path(file).name,
                                 dry_run=dry_run)
    except OSError as exc:
        print(f"IMPORT FAILED: {exc}", file=sys.stderr)
        return 2
    except td.SheetError as exc:
        print(f"IMPORT FAILED: {exc.message}", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 2
    print(td.describe(result))
    if not dry_run and (result["set"] or result["changed"] or result["cleared"]):
        try:
            drift = evaluate_drift(cfg, db_path)
            print(f"Drift re-evaluated for {drift.snapshot_date}: {drift.alert_count} alert(s).")
        except NoSnapshotError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    runtime = RuntimeSettings()
    configure_logging(runtime.log_level)
    config_path = args.config or runtime.config_path
    db_path = args.db or runtime.db_path

    if args.command == "check-tls" and args.urls:
        return check_tls(args.urls)

    if args.command == "init-db":
        version = db.init_db(db_path)
        print(f"Database ready at {db_path} (schema v{version})")
        return 0

    if args.command == "backup-db":
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target = args.to or Path(db_path).parent / "backups" / f"pulse_history-{stamp}.db"
        try:
            written = db.backup(db_path, target)
        except (db.DatabaseError, OSError, sqlite3.Error) as exc:
            print(f"BACKUP FAILED: {exc}", file=sys.stderr)
            return 2
        print(f"Backed up {db_path} to {written} ({written.stat().st_size} bytes)")
        return 0

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 1

    if args.command == "check-tls":
        return check_tls([cfg.ado.base_url])

    if args.command == "check-config":
        leave = cfg.lead_governance.leave_mode
        mode = governance_mode(cfg, _today(cfg))
        graph = graph_status(cfg, Secrets())
        print(f"Config OK: {config_path}")
        print(f"  ADO:        {cfg.ado.organization}/{cfg.ado.project}  area='{cfg.ado.area_path}' "
              f"(sub-areas: {cfg.ado.include_sub_areas})")
        print(f"  LLM:        {cfg.llm.provider}/{cfg.llm.model} ({cfg.llm.mode}; "
              f"redact_emails={cfg.llm.redact_emails})")
        print(f"  Circleback: enabled={cfg.circleback.enabled} mode={cfg.circleback.mode} "
              f"filter='{cfg.circleback.meeting_name_filter}' lookback={cfg.circleback.lookback_days}d")
        print(f"  Leave mode: enabled={leave.enabled} auto_send={leave.auto_send_outlook} "
              f"window={leave.start_date}..{leave.end_date} backup={leave.acting_backup_email}")
        print(f"  Notifier:   {mode.key}: {mode.label}")
        if not mode.locks.all_hold:
            print(f"              sending blocked: {'; '.join(mode.locks.blocking_reasons())}")
        print("  Outlook:    " + (f"ready ({graph['auth_mode']}, mailbox {graph['mailbox']})" if graph["usable"]
                                   else f"dry run only ({graph['reason']})"))
        jobs = ", ".join(f"{name} '{cron}'" for name, cron in cfg.schedule.jobs().items())
        print("  Schedule:   " + (f"on ({cfg.lead.timezone}): {jobs}" if cfg.schedule.enabled else "off"))
        print(f"  Timezone:   {cfg.lead.timezone}")
        stages = cfg.ado.stage_states
        listed = " · ".join(f"{label}: {', '.join(getattr(stages, key)) or '–'}"
                            for key, label in (("qa_automation", "QA automation"), ("qa_signoff", "QA sign-off"),
                                               ("signed_off", "Signed off")))
        print(f"  Stages:     {listed}; any other state is Dev"
              + (" (from the older ado.milestone_states)" if cfg.ado.milestone_states is not None else ""))
        print("              stages picked on the dashboard (Overview) are stored in the database and win over these")
        return 0

    if args.command == "sync-ado":
        db.init_db(db_path)
        try:
            summary = run_ado_sync(cfg, Secrets(), db_path)
        except AdoError as exc:
            print(f"ADO SYNC FAILED: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(summary.to_dict(), indent=2))
        return 0

    if args.command == "evaluate-drift":
        db.init_db(db_path)
        try:
            summary = evaluate_drift(cfg, db_path, snapshot_date=args.date)
        except NoSnapshotError as exc:
            print(f"DRIFT EVALUATION FAILED: {exc}", file=sys.stderr)
            return 2
        if args.markdown:
            with db.session(db_path) as conn:
                digest = db.get_digest(conn, summary.digest_date)
            print(digest["markdown"] if digest else "")
        else:
            print(json.dumps(summary.to_dict(), indent=2))
        return 0

    if args.command == "ingest-circleback":
        return ingest_circleback(cfg, db_path, files=args.file, force=args.force)

    if args.command == "notify":
        db.init_db(db_path)
        try:
            summary = run_notifier(cfg, Secrets(), db_path, dry_run=args.dry_run)
        except (NotifierAlreadyRunning, NotEvaluatedError, GraphError) as exc:
            print(f"NOTIFIER FAILED: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(summary.to_dict(), indent=2))
        return 0 if summary.status == "success" else 2

    if args.command == "export-target-dates":
        return export_target_dates(cfg, db_path, args.output)

    if args.command == "import-target-dates":
        return import_target_dates(cfg, db_path, args.file, dry_run=args.dry_run)

    if args.command == "weekly-report":
        return weekly_report(cfg, db_path, member=args.member, week=args.week, fmt=args.format, output=args.output,
                             gist=args.gist, rewrite_gist=args.rewrite_gist, daily=args.daily)

    if args.command == "run-daily":
        db.init_db(db_path)
        result = run_daily(cfg, Secrets(), db_path, dry_run=args.dry_run)
        print(json.dumps(result.to_dict(), indent=2, default=str))
        return 0 if result.status == "success" else 2

    return 1  # pragma: no cover (argparse enforces a valid command)


if __name__ == "__main__":
    sys.exit(main())
