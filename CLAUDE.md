# CLAUDE.md: Delivery Governance Engine (`delivery-governance-agent`)

A config-driven, dockerized engine that lets an engineering lead track a team's
Azure DevOps (ADO) progress, reconcile Circleback standup notes through a
pluggable LLM, detect stalls, scope creep and focus drift, and send transparent
Outlook check-ins, but only inside an explicitly enabled leave window. Phase
status and the verification commands for each phase are in `PLAN.md`.

## Commands

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -q                                          # offline, all HTTP mocked with respx
docker compose up --build                          # dashboard at http://127.0.0.1:8080
docker compose --profile bundled-ollama up --build # also runs an Ollama container
docker build --target test -t dga-test . && docker run --rm dga-test   # pytest inside the image
python -m app.cli init-db                          # create/migrate data/pulse_history.db
python -m app.cli sync-ado                         # one-off ADO sync (Phase 1)
python -m app.cli evaluate-drift [--date D] [--markdown]  # drift alerts + daily digest (Phase 2)
python -m app.cli ingest-circleback [--file F.json]... [--force]  # standups → LLM reconciliation (Phase 3)
python -m app.cli notify [--dry-run]               # digest + member check-ins for the current mode (Phase 4)
python -m app.cli run-daily [--dry-run]            # sync → standups → drift → notifier, in order (Phase 4)
python -m app.cli weekly-report --member EMAIL [--week D] [--format text|csv|json] [--output F] [--gist|--rewrite-gist] [--daily]  # weekly summary
python -m app.cli backup-db [--to F]               # online backup to data/backups/ (never overwrites)
python -m app.cli export-target-dates [--output F] # work items as a CSV sheet with the three milestone date columns
python -m app.cli import-target-dates F|- [--dry-run]  # read the edited sheet back (all or nothing)
python -m app.cli check-config                     # validate YAML (exit 1 on any guardrail violation)
python -m app.cli check-tls                        # diagnose HTTPS trust (corporate proxy / antivirus)
```

Setup: `cp .env.example .env` and fill in secrets; edit `config/lead-config.yaml`.

- **`./data` must be writable by the container user.** It runs as uid/gid 1000 by
  default. If your host user differs, set `APP_UID`/`APP_GID` in `.env`
  (`id -u` / `id -g`).
- **Behind a TLS-inspecting proxy or antivirus** (the symptom is
  `CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain`):
  - At runtime, drop the corporate root CA (PEM or DER) into `./certs/`.
    `app/clients/tls.py` adds it to certifi's public CAs. Diagnose with
    `python -m app.cli check-tls`; the steps are in `certs/README.md`.
  - For the build, if `pip` fails: `docker build --secret id=build_ca,src=/path/to/ca.pem .`
    The CA is used only during the build and never stored in the image.
  - Never set `verify=False` and never replace the trust store.
  - Every outbound client (ADO now; Circleback, LLM and Graph later) must use
    `default_ssl_context()`.

## Non-negotiable guardrails (tests enforce these; never weaken them)

1. **Secrets live only in `.env` and the environment.** They never go in YAML,
   images, templates, logs, test fixtures or commits. `config/lead-config.yaml`
   is mounted read-only and the SQLite DB lives in `./data/pulse_history.db`.
2. **There is no static roster.** Never write developer or tester names or emails
   into code, YAML, templates or docs. The roster is the members of the ADO teams
   whose team field values match `ado.area_path`, plus the assignees of active
   work items under that path, minus `ado.exclude_emails`. Members the lead marks
   inactive on the Overview are hidden when data is read (they stay stored). Never
   call Sprint Capacity APIs. The PAT needs only `Work Items (Read)` and
   `Project and Team (Read)`, so the code never calls an ADO write endpoint.
3. **The LLM provider is chosen only through `llm.*` in the YAML.** A provider
   other than `ollama` is refused both when the config loads (`app/config.py`)
   and when the client is built or called (`app/clients/llm_client.py`), unless
   `llm.allow_external_api: true` is set. When `llm.redact_emails: true` is set,
   emails are replaced with `MEMBER_n` tokens before an external call and mapped
   back locally.
4. **Email defaults to a dry run or an Outlook Draft.** `sendMail` can only be
   called when all three of these hold: `lead_governance.leave_mode.enabled`,
   `leave_mode.auto_send_outlook`, and today (in the lead's time zone) falls
   within `[start_date, end_date]`. The subject prefix
   `[Automated Delivery Check-in | Lead OOO]` is a code constant and cannot be
   configured. The body says the message is automated, `acting_backup_email` is
   always CC'd, and each member has a cooldown (default 48h). The engine never
   writes as if it were the lead.
5. **Deterministic logic comes first.** Snapshot diffs, working-day stall counts,
   WIP inflation and deadline proximity are plain Python. The LLM is used only
   for structured JSON from Circleback notes: each meeting's extraction, and the
   weekly gist written from one member's own extracted standup lines. Its output
   is validated with Pydantic, retried once, and on a second failure the pipeline
   records the failure and carries on.

## Engineering conventions

- Target Python 3.12 (the image is `python:3.12-slim`, running as a non-root
  user). Use type hints and Pydantic v2.
- All outbound HTTP goes through `httpx` sync clients that accept an injected
  `httpx.Client`, so `respx` can mock them. Tests never touch the real network
  and never need real secrets.
- SQLite: open one connection per unit of work and use WAL mode. Migrations are
  ordered in `app/db.py` and tracked with `PRAGMA user_version`. Add new
  migrations at the end and never edit one that has shipped.
- Daily snapshots are keyed by `snapshot_date` in `lead.timezone`. Re-running a
  sync on the same day replaces that day's rows atomically, so it is idempotent.
- Run uvicorn with a single worker, because APScheduler runs in-process.
- The dashboard is server-rendered Jinja2 plus vanilla JS: no build step and no chart library. Untrusted ADO text
  reaches the page only through autoescaping, or through `textContent` in JS (never `innerHTML`). Status colours
  (critical / warning / serious) always come with an icon and a label. A new categorical or ordinal palette is
  validated in both light and dark before use.
- Never call the LLM while a SQLite write transaction is open: read what the prompt needs, close, call the LLM,
  then save each result in its own short transaction. Prompts treat meeting text as data, and only a
  member's own active items go into that member's prompt.
- An extracted item counts as mentioned only if the meeting text refers to it (`app/services/mentions.py`:
  its id, or a distinctive title word, and a summary that does not say "not mentioned"). Items that fail go
  to `unmentioned_item_ids`, never to `matched_items`. Rows stored under an older `MENTION_CHECK_VERSION`
  are re-checked without the LLM at app start and before each ingest; bump the version when the rules change.
- What an item's update says comes from the meeting text, not the LLM: `check_mentions` stores `said` (the
  member's own clause about the item, plus the clauses after it until another item or person comes up; only
  the member's lines when the notes attribute lines to people). `mentions.update_text()` shows `said`, else
  the LLM summary only if `adds_to_title()`, else nothing. The LLM can never set `said`.
- The Circleback webhook (`/api/webhooks/circleback`) verifies `X-Signature` over the raw body before parsing,
  stores synchronously and reconciles in a background task. Only that path may be exposed through a tunnel.
- Alerts for a snapshot are upserted per pipeline (`db.upsert_drift_alerts(..., alert_types=...)`). A pipeline
  never deletes another pipeline's alert types. The reconciler owns `focus_deviation` and `silent_slippage`;
  the drift engine only reads them into the digest.
- The notifier (`app/services/notifier.py`) owns `notification_audit`; every decision, including cooldown skips,
  blocks and failures, gets one audit row. Never call Microsoft Graph while a SQLite transaction is open. A
  `SendPermit` comes only from `issue_send_permit()`, and `GraphClient.send_mail()` re-checks the three locks
  itself: never add a send path that bypasses either check. `governance_mode()` is the single source of the mode.
- Weekly member summaries (`app/services/weekly_report.py`) list only the work items the member mentioned in
  their own standup extractions; assigned work they did not mention never appears. Keep them concise: a short
  overview, one line per item (the gist of the week, else its latest update cut by `brief()`, and its
  end-of-week ADO state), extras only when present, and the day-by-day lines folded away. CSV/TSV rows are one
  per item for the week (`rows=daily` / `--daily` gives the day-by-day lines). ADO snapshots only add the
  mentioned items' end-of-week state and logged hours. Building a summary reads stored data only (no LLM or
  network call), so the same data always gives the same result. A summary holds only that member's standup
  lines and action items; excluded members have none.
- The weekly gist (`app/services/weekly_gist.py`) is the LLM's only other job. Its prompt holds one member's own
  standup updates for one week (by item, plus their blockers and unplanned work): no ADO data, names or emails.
  The reply is validated (known ids; a gist that only repeats the title or shares no word with the item's
  updates is refused), retried once, then kept item by item. `write_weekly_gist()` is the only caller: it
  reads, closes the database, calls the LLM, and saves one row in `weekly_gists` keyed by the hash of the
  prompt's input (`GistInput.key`), so the same standups always show the same gist and new ones make it out of
  date. Only the page (on open, when missing), `POST /api/reports/weekly/gist` and `weekly-report --gist` call
  it. A failed rewrite keeps the stored gist. Bump `GIST_VERSION` when the prompt or checks change.
  CSV/TSV cells go through `excel_safe()` (a leading `= + - @` gets `'`). The engine never emails a summary: the
  page offers copy, CSV, print and a `mailto:` link for the lead's own mail client.
- Milestone dates (Dev complete, QA automation, QA sign-off) from the lead's sheet (`app/services/target_dates.py`,
  table `manual_milestone_dates`) are applied only when work items are read, in `db.list_work_items`: QA sign-off
  becomes `target_date` (`target_date_field` = `"Manual"`, else ADO's own date) and the other two become
  `dev_complete_date` / `qa_automation_date`. ADO snapshots are never edited and nothing is written to ADO. An
  upload is validated whole before anything is saved; an empty cell (or, for QA sign-off, ADO's own date) removes a
  sheet date, and only the ID column and the milestone columns present in the file are read.
- An item's stage comes only from its ADO state through `ms.StageMap` (`app/services/milestones.py`): YAML
  `ado.stage_states` (stage terms; the older `milestone_states` is converted), with the stage the lead picked per
  state on the dashboard (table `state_stages`) on top. Load it with `ms.load_stage_map(conn, cfg)`; never infer a
  stage from dates or standups. Deadline risk checks only the milestones the item has not reached, one
  alert per item, and its summary names the stage (`delta_engine.milestone_alert`).
- Members marked inactive (table `inactive_members`, set only from the Overview through
  `app/services/team_settings.py`) are hidden when data is read, never deleted: `analyze_snapshot` drops their
  items and roster rows, `db.list_drift_alerts` leaves out their alerts (so the notifier never reaches them), and
  the Standups tab, weekly-report pickers and the sheet export skip them. Any new reader of items, alerts or
  standups must do the same. Saving either Overview setting evaluates drift for the latest snapshot again.
- The scheduler is built only when `schedule.enabled`, started and stopped in the app lifespan, and runs the same
  service functions as the CLI and the routes. A `null` cron leaves that job out.
- The dashboard is published on `127.0.0.1` only by default, because it shows
  team data and has trigger buttons. State-changing routes refuse cross-site browser requests (403); keep new
  POST routes behind that middleware (only `/api/webhooks/` is exempt, because it verifies its own signature).
- Work one phase at a time as `PLAN.md` describes. Tick a checkbox only after
  that phase's verification commands pass.
