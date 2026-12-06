"""Command-line entrypoint: ``python -m app.cli <command>``.

Commands: ``init-db``, ``check-config``, ``sync-ado``. Exit codes: 0 ok, 1 config error,
2 run failure.
"""

from __future__ import annotations

import argparse
import json
import sys

from app import __version__, db
from app.clients.ado_client import AdoError
from app.config import ConfigError, RuntimeSettings, Secrets, configure_logging, load_config
from app.services.sync_service import run_ado_sync


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Delivery Governance Engine CLI")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="Path to lead-config.yaml (default: $CONFIG_PATH)")
    parser.add_argument("--db", help="Path to SQLite DB (default: $DB_PATH)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Create or migrate the SQLite database")
    sub.add_parser("check-config", help="Validate lead-config.yaml and print the effective mode")
    sub.add_parser("sync-ado", help="Run one ADO Area Path discovery + snapshot sync")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    runtime = RuntimeSettings()
    configure_logging(runtime.log_level)
    config_path = args.config or runtime.config_path
    db_path = args.db or runtime.db_path

    if args.command == "init-db":
        version = db.init_db(db_path)
        print(f"Database ready at {db_path} (schema v{version})")
        return 0

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 1

    if args.command == "check-config":
        leave = cfg.lead_governance.leave_mode
        print(f"Config OK: {config_path}")
        print(f"  ADO:        {cfg.ado.organization}/{cfg.ado.project}  area='{cfg.ado.area_path}' "
              f"(sub-areas: {cfg.ado.include_sub_areas})")
        print(f"  LLM:        {cfg.llm.provider}/{cfg.llm.model} ({cfg.llm.mode}; "
              f"redact_emails={cfg.llm.redact_emails})")
        print(f"  Leave mode: enabled={leave.enabled} auto_send={leave.auto_send_outlook} "
              f"window={leave.start_date}..{leave.end_date}")
        print(f"  Timezone:   {cfg.lead.timezone}")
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

    return 1  # pragma: no cover (argparse enforces a valid command)


if __name__ == "__main__":
    sys.exit(main())
