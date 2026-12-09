# PLAN.md: Delivery Governance Engine

This file tracks progress phase by phase. A box is ticked only after that
phase's verification commands pass. The repository root *is* the
`delivery-governance-agent/` project.

**Status:** Plan approved ☑ · Phase 0 ☑ · Phase 1 ☑ · Dashboard UX ☑ · Phase 2 ☑ · Phase 3 ☑ · Phase 4 ☑ · Weekly summaries ☑ · Target dates sheet ☑ · Stage milestones ☑ · Standup-only, concise summaries ☑ · Updates in the standup's own words ☑ · Active members and stage map ☑

---

## Cross-cutting decisions

| Topic | Decision |
|---|---|
| HTTP | Synchronous `httpx.Client` for every client, injected through a constructor so tests can use `respx`. One retry helper handles 429 with `Retry-After` and 5xx with backoff (max 3 attempts, and the sleep can be injected so tests take 0 seconds). |
| Concurrency | FastAPI `def` routes run in the threadpool. APScheduler `BackgroundScheduler` runs in-process, so uvicorn uses a single worker. SQLite runs in WAL mode with one connection per unit of work. |
| Time | `lead.timezone` (IANA, via `zoneinfo` plus `tzdata`) decides `snapshot_date`, the leave window and the scheduler crons. Working days are Mon–Fri minus `thresholds.holidays`. |
| Config failure | Invalid YAML fails closed: the app refuses to start and logs a clear error. An online LLM provider with `allow_external_api: false` is one example. |
| Secrets | `pydantic-settings` reads them from the environment or `.env`. Values are `SecretStr`, are never logged, and are not rendered in `/health` or the dashboard. |
| Deps (runtime) | fastapi, uvicorn, jinja2, httpx, pydantic, pydantic-settings, pyyaml, apscheduler<4, tzdata. Exact versions are pinned at implementation time. |
| Deps (dev) | pytest, respx (`requirements-dev.txt`). The runtime image does not include them; they are only in the `test` stage of the Dockerfile. |
| Network exposure | Compose publishes `127.0.0.1:${APP_PORT:-8080}:8080`. Circleback webhooks need a reverse proxy or tunnel, which is documented in Phase 3. |

### Config schema (`config/lead-config.yaml` → `app/config.py`)

```yaml
lead:            { display_name, email, timezone }
ado:             { organization, project, area_path, include_sub_areas, exclude_emails[],   # exact or glob, case-insensitive
                   closed_states[], work_item_types[],                                     # [] = all types
                   target_date_fields[],                                                   # ordered fallback list
                   role_inference: { qa_activities[], dev_activities[], qa_work_item_types[], dev_work_item_types[] },
                   committed_states[], closing_states[], api_version }
llm:             { provider: ollama|openai|azure_openai|gemini|anthropic|openai_compatible,
                   model, base_url?, allow_external_api, redact_emails, temperature, timeout_seconds,
                   azure?: { deployment, api_version } }
circleback:      { enabled, mode: api_poll|webhook, meeting_name_filter, lookback_days, fuzzy_match_threshold }
thresholds:      { stall_days_limit, max_new_unplanned_items, wip_lookback_working_days, deadline_warning_days,
                   focus_drift_ratio, silent_slippage_standups, cooldown_hours_per_member, holidays[] }
lead_governance: { leave_mode: { enabled, start_date, end_date, auto_send_outlook, acting_backup_email },
                   notifier: { alert_types[], min_severity, max_items_per_message, draft_cooldown_hours,      # Phase 4
                               max_snapshot_age_days, calibration_previews, reply_to_backup, cc_lead,
                               include_work_item_links } }
graph:           { enabled, sender_mailbox?, save_to_sent_items, authority, base_url }    # sender defaults to lead.email
schedule:        { enabled, ado_sync_cron, circleback_ingest_cron, drift_eval_cron, notifier_cron }  # null = job off
```

Validators: a non-`ollama` provider requires `allow_external_api: true`;
`openai_compatible` and `azure_openai` require `base_url`; `azure_openai`
requires `azure.deployment`; when leave mode is enabled, `start_date <= end_date`
and `acting_backup_email` are required; `auto_send_outlook` requires
`enabled`; and the crons must be valid 5-field expressions using weekday *names* in the day-of-week field (APScheduler numbers weekdays 0 = Monday, so a standard `1-5` would fire Tue–Sat).

### Secrets and env (`.env.example`)

`ADO_PAT`, `CIRCLEBACK_API_KEY`, `CIRCLEBACK_WEBHOOK_SECRET`, `LLM_API_KEY`
(the generic key), the per-provider fallbacks `OPENAI_API_KEY`,
`AZURE_OPENAI_API_KEY`, `GEMINI_API_KEY` and `ANTHROPIC_API_KEY`, then
`OLLAMA_BASE_URL` (default `http://host.docker.internal:11434`),
`GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET` and
`GRAPH_ACCESS_TOKEN` (delegated alternative), and finally `CONFIG_PATH`,
`DB_PATH`, `APP_PORT` and `LOG_LEVEL`.

---

## Phase 0: Foundation & Docker

**Files**
- [x] `.gitignore`, `.dockerignore` (ignore `.env`, `data/*` except `data/.gitkeep`, `.venv`, caches)
- [x] `requirements.txt`, `requirements-dev.txt`, `pytest.ini`
- [x] `Dockerfile`: multi-stage. The `base` stage is `python:3.12-slim` with deps. The `test` stage adds dev deps and runs pytest. The `runtime` stage (the default, built last) uses a non-root `app` user (`APP_UID`/`APP_GID` build args, default 1000), `HEALTHCHECK` on `/health`, and `uvicorn app.main:app --workers 1`.
- [x] `docker-compose.yml`
  - The `governance-agent` service builds from `.`, uses `env_file: .env` (`required: false`), mounts `./config/lead-config.yaml:/app/config/lead-config.yaml:ro` and `./data:/app/data`, sets `extra_hosts: ["host.docker.internal:host-gateway"]`, publishes on `127.0.0.1` only, and has a healthcheck.
  - The `ollama` service uses `profiles: ["bundled-ollama"]`, the `ollama/ollama` image and a named volume. To use it, set `OLLAMA_BASE_URL=http://ollama:11434`.
- [x] `.env.example`: every key listed above, with comments and no real values.
- [x] `config/lead-config.yaml`: a working local (Ollama) default, commented online-provider blocks (openai, azure_openai, gemini, anthropic, openai_compatible), and no roster.
- [x] `app/__init__.py` (`__version__`), `app/clients/__init__.py`, `app/services/__init__.py`
- [x] `app/config.py`: Pydantic models for the schema above (`extra="forbid"`), `load_config(path)`, which raises `ConfigError`, `Secrets(BaseSettings)`, the `allow_external_api` validator and `Secrets.llm_api_key_for(provider)`, which tries `LLM_API_KEY` first and then the provider-specific var. Blank env values count as unset.
- [x] `app/db.py`: `connect()`, `init_db()`, and an ordered `MIGRATIONS` list applied by `PRAGMA user_version` (WAL, foreign keys).
- [x] `app/main.py`: the FastAPI app with a lifespan that loads config and runs `init_db`, plus `GET /health`.
- [x] `app/cli.py`: an argparse CLI with `init-db` and `check-config`. Exit codes: 0 ok, 1 config error, 2 run failure.
- [x] `data/.gitkeep`

**Migration 1 (Phase 0): `sync_runs`**
```sql
sync_runs(id INTEGER PK, run_type TEXT, snapshot_date TEXT, started_at TEXT, finished_at TEXT,
          status TEXT CHECK(status IN ('running','success','failed')), summary_json TEXT, error TEXT)
```

**`GET /health`** returns `{"status":"ok","version","db":"ok","config_loaded":true,"llm":{"provider","model","mode":"local|external"}}` and never includes secrets.

**Tests: `tests/test_phase0_foundation.py`, `tests/conftest.py`**
- The example `lead-config.yaml` loads; the default provider is `ollama` / `mistral-nemo`.
- An online provider with `allow_external_api: false` raises `ValidationError`; with `true` it loads.
- The leave-mode validators fire: missing backup email, inverted dates, and auto-send without enabled.
- `init_db()` is idempotent and `user_version` equals the latest migration.
- `GET /health` returns 200 and the response contains no secret values.

**Verification**
```bash
pytest -q tests/test_phase0_foundation.py
python -m app.cli check-config --config config/lead-config.yaml
docker compose config -q && docker compose build
docker compose up -d && curl -fsS http://127.0.0.1:8080/health && docker compose down
```

**Verification log (2026-12-06)**
- [x] `pytest -q tests/test_phase0_foundation.py` gives 31 passed, on Python 3.13 and on 3.12.3.
- [x] `check-config` passes on the shipped YAML, and an online provider without `allow_external_api` exits 1.
- [x] `docker compose config -q` is OK, including with `--profile bundled-ollama`, which lists the `ollama` service.
- [x] The image builds: runtime and test targets.
  - In the sandbox, `pip` needed the optional `build_ca` BuildKit secret because the sandbox's egress proxy intercepts TLS. A normal host needs nothing extra.
  - The image has no PEM or `PIP_CERT` left in it, and it runs as `uid=1000(app)`.
- [x] `docker run --rm --network none dga-test` gives 60 passed, 3 skipped. The skipped tests check repo deploy files that `.dockerignore` keeps out of the image.
- [x] `docker compose up` brings the container to `healthy`, and `/health` returns 200. The container has a read-only root filesystem, `cap_drop: ALL`, and its port bound to `127.0.0.1` only. The DB is persisted to `./data/pulse_history.db`.
- [x] An unwritable `./data` gives a clear startup error pointing to `APP_UID`/`APP_GID`.

---

## Phase 1: ADO Area Path Discovery & Baseline Capturer

**Files**
- [x] `app/clients/ado_client.py`: `AdoClient(org, project, pat, http_client=None, api_version="7.1")`
  - `list_teams()` calls `GET {org}/_apis/projects/{project}/teams?$top=100&$skip=n` and pages until a page comes back short.
  - `get_team_field_values(team_id)` calls `GET {org}/{project}/{team_id}/_apis/work/teamsettings/teamfieldvalues`.
  - `discover_teams(area_path, include_sub_areas)` matches a team when one of its values equals `area_path`, or, when `include_sub_areas` is on, starts with `area_path + "\"`. The match is case-insensitive.
  - `list_team_members(team_id)` calls `GET {org}/_apis/projects/{project}/teams/{team_id}/members` with paging and skips group identities (`isContainer`).
  - `query_active_ids(area_path, include_sub_areas, closed_states, work_item_types)` sends a `POST .../_apis/wit/wiql` query. It uses `[System.AreaPath] UNDER` or `=`, `NOT IN` closed states and an optional type filter, and escapes `'`.
  - `get_work_items(ids, fields)` sends `POST .../_apis/wit/workitemsbatch` in chunks of 200 with `errorPolicy: omit`. If the request returns a 400 for an unknown field, it retries without `fields` (all fields).
  - Auth is Basic `:PAT`. Errors raise `AdoAuthError` (401/403, or ADO's 203 HTML sign-in page), `AdoApiError` and `AdoConfigurationError` (missing PAT). The PAT is never included in messages.
  - A read-only guard (`_assert_read_only`) refuses every non-GET call except the WIQL and batch POSTs, and refuses any `capacit*` path.
  - Retries follow `Retry-After` on 429/503, with backoff on 5xx and transport errors.
  - `ado.base_url` (default `https://dev.azure.com`) and `ado.api_version` are configurable.
- [x] `app/services/sync_service.py`
  - `build_roster(team_members, work_items, exclude_emails, role_rules)` merges team members with active assignees and drops excluded emails (exact or glob, case-insensitive). It sets `source` to `team`, `assignee` or `team+assignee`.
  - `infer_role(items, rules)` gives each item a vote from `Microsoft.VSTS.Common.Activity` first, then from the Work Item Type. The majority becomes `Dev`/`QA`; a tie or no signal gives `Member`.
  - `resolve_target_date(fields, ordered_fields, tz)` returns the first non-empty, parseable field as `(date, field_ref)`, or `(None, None)`, which shows as `MISSING`. The date is taken in `lead.timezone`, because ADO stores date pickers as the UTC instant of the user's local midnight.
  - `run_ado_sync(cfg, secrets, db_path, client=None, now=None)` records a `sync_runs` row, then in one transaction deletes today's rows, inserts the new snapshot and marks the run `success`, and returns a summary. Re-running it the same day gives the same result.
    - A per-process lock prevents concurrent syncs.
    - A failed run is recorded as `failed` and leaves the last good snapshot as the latest.
    - Items assigned to excluded identities stay in the board audit but never join the roster.
- [x] `app/main.py`: adds `POST /api/sync/ado` (409 if a sync is already running, 503 if `ADO_PAT` is missing, 502 for ADO errors), `GET /api/roster/latest`, `GET /api/work-items/latest`, `GET /api/sync/runs` and the `GET /` dashboard.
- [x] `app/templates/dashboard.html`: no build step, inline CSS. It shows the LLM provider/mode badge, the last sync run, discovered teams, the roster (email, name, role, source, active count) and active items with `MISSING` target dates highlighted. A "Sync ADO" button calls `fetch` and then reloads the page.
- [x] `app/cli.py`: adds `sync-ado`.

**Migration 2 (Phase 1)**
```sql
team_snapshots(snapshot_date, team_id, team_name, matched_values_json, PRIMARY KEY(snapshot_date, team_id))
roster_snapshots(snapshot_date, email, display_name, role CHECK(role IN ('Dev','QA','Member')),
                 source, teams_json, active_item_count, captured_at, PRIMARY KEY(snapshot_date, email))
work_item_snapshots(snapshot_date, work_item_id, title, work_item_type, state, assigned_to_email,
                    assigned_to_name, area_path, iteration_path, activity, remaining_work REAL,
                    original_estimate REAL, completed_work REAL, story_points REAL, priority INTEGER,
                    target_date TEXT NULL, target_date_field TEXT NULL, changed_date TEXT, created_date TEXT,
                    captured_at, PRIMARY KEY(snapshot_date, work_item_id))
-- indexes: work_item_snapshots(assigned_to_email, snapshot_date), work_item_snapshots(work_item_id, snapshot_date)
```

**Tests: `tests/test_phase1_ado.py`** (respx, fixtures in `tests/fixtures/ado/*.json`)
- Teams pagination; team field value matching with `include_sub_areas` both on and off, plus case-insensitivity.
- Member paging, with group identities skipped.
- The WIQL body uses `UNDER` or `=`, quotes are escaped, closed states are excluded, and the type filter is applied.
- `workitemsbatch` splits 450 ids into chunks of 200/200/50, and the unknown-field 400 triggers the fallback.
- The assignee merge adds a non-member assignee, and `exclude_emails` (exact and glob) removes people.
- Role inference covers Activity → QA/Dev, WIT fallback, and tie → `Member`.
- The target-date fallback order works and a missing date shows as `MISSING`.
- Idempotency: two syncs on the same day give identical counts, an item closed between runs disappears from that day's snapshot, and the next day gets a new snapshot.
- A 429 with `Retry-After` is retried; a 401 gives `AdoAuthError` and a `sync_runs.status='failed'` row; a missing `ADO_PAT` is refused clearly.
- The `POST /api/sync/ado` summary is correct, and `GET /` shows the roster and highlights `MISSING`.
- A guard asserts that no ADO request uses a capacity endpoint and that every request is a GET or a read-only POST (WIQL or batch).

**Verification**
```bash
pytest -q
docker compose build
python -m app.cli sync-ado   # against a real org, with ADO_PAT set (manual and optional)
```

**Verification log (2026-12-06)**
- [x] `pytest -q` gives 63 passed (31 for Phase 0 and 32 for Phase 1), on both Python 3.13 and 3.12. `ruff` (E,F,W,I,B,UP,SIM) is clean.
- [x] End-to-end in the runtime container against a local mock ADO server that serves the test fixtures:
  - `POST /api/sync/ado` returned 2 teams, 4 roster members, 7 items, 3 `MISSING` target dates and 1 excluded identity.
  - A second sync the same day was idempotent: 7 item rows and 4 roster rows.
  - The dashboard shows 3 `MISSING` tags, and the `Asia/Kolkata` time zone resolves on the slim image.
  - The mock saw only GETs plus the WIQL and batch POSTs.
- [ ] Sync against a real ADO org with a read-only PAT. This is manual and was not possible from the sandbox.

**Post-review fix (2026-12-06): corporate HTTPS inspection.** A real-org sync from the lead's Windows host failed with
`CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain`. A proxy or antivirus on that network
re-signs TLS traffic.
- [x] `app/clients/tls.py`: certifi's public CAs plus every PEM or DER `.pem`/`.crt`/`.cer` file in `EXTRA_CA_CERTS`.
  - The default location is `./certs`; in the container it is `/app/certs`, mounted read-only.
  - Verification is never disabled.
  - A CA file that cannot be loaded stops startup.
  - `/health` reports `tls.extra_ca_files`.
- [x] Certificate failures are not retried. ADO raises `AdoTLSError` with an actionable hint, which the API returns as 502 and the dashboard shows.
- [x] `python -m app.cli check-tls [URL…]` reports the verified issuer, or the issuer actually presented by the network.
- [x] Secrets are trimmed of whitespace and `\r`, so `.env` files with Windows CRLF line endings work.
- [x] Verified with `tests/test_tls_trust.py` (12 tests), giving 75 passed in total.
- [x] Verified end-to-end in the container against an HTTPS mock ADO presenting an interception-style chain:
  - With an empty `./certs`, the sync fails with the hint, makes no retries, and `check-tls` names the intercepting CA.
  - After adding a DER `.cer` export and restarting, the sync succeeds.
  - Hostname mismatches are still rejected.

---

## Dashboard UX (requested before Phase 2)

The Phase 1 dashboard was a set of plain lists. It is now a server-rendered view with no build step and no chart
library: Jinja2 plus about 200 lines of vanilla JS that progressively enhances it, so every number is still in the
HTML without JS. Colour follows the dataviz method. Workflow stages use an ordinal blue ramp, validated with
`validate_palette.js --ordinal` in light and dark. Status colours (critical / warning / serious) always come with an
icon and a label. Light and dark both follow `prefers-color-scheme`.

- [x] **KPI tiles**: active items (+new / −closed since the previous snapshot), members by role, drift alerts by
  type, overdue (plus how many are due soon), missing target dates (with the configured fields) and unassigned.
- [x] **Tabs** (`#overview`, `#items`, `#team`, `#drift`): ARIA tablist with arrow-key navigation. Each tab is a
  deep link in the URL hash.
- [x] **Overview**
  - *Team workload*: one thin segmented bar per member on a shared scale, split into Not started / In progress /
    Closing, with a legend, per-segment tooltips (hover and focus) and an alert flag. Names link to the filtered
    work-item list. Unassigned work gets its own row.
  - *Delivery horizon*: bars for overdue, due within the warning window, due in the next 10 working days, due later,
    and no target date. Each bar links to the filtered list.
  - *Needs attention*: the top alerts by severity.
  - *Changes since the previous snapshot*: a summary of the day's changes.
- [x] **Work items**
  - One filter row: search, state, type, assignee (including Unassigned), target-date bucket and alert state, with
    a Reset button and a "Showing X of Y" count. The filters are mirrored in the URL hash
    (`#items?assignee=…&horizon=missing`).
  - Every column header sorts (`aria-sort`); blank values sort last in both directions.
  - New columns: *Idle (wd)*, the working days since the last ADO change, and *Alerts*, shown as badges with
    tooltips.
- [x] **Team**: the roster table, which is also the table behind the workload chart. It is sortable and
  filterable, and shows the per-stage counts, items new since the previous snapshot, max idle days and alerts.
- [x] **Drift & changes**: a filterable, sortable alert table, the evaluation context (previous snapshot and WIP
  baseline), the rule thresholds, and every day-over-day change.
- [x] **API parity**: `GET /api/work-items/latest` accepts `state`, `type`, `assignee` (email or `unassigned`),
  `horizon`, `alert` (`any|none|stall|deadline_risk`), `q`, `sort` (`id|title|type|state|assignee|remaining|target|
  idle|alerts`) and `order`. Each item includes an `insight` object (horizon, working days to target, idle days,
  alerts).
- [x] **Planned views**:
  - Phase 3 (done, see Phase 3) adds a *Standups* tab: per-member reconciliation (matched items, unplanned work, blockers,
    off-board ratio), `focus_deviation` and `silent_slippage` badges in the existing alert columns, and an LLM
    provider/status line per run.
  - Phase 4 (done, see Phase 4) adds a *Notifications* tab: the mode and its three locks, Outlook and schedule
    status, and the audit table (mode, status, recipient, CC, cooldown, full message). The toolbar gets a
    *Notifier dry run* button. There is deliberately no draft or send button: those follow the mode and run from
    the CLI, the API or the scheduler.

## Phase 2: Daily Progress Delta & Deterministic Drift Engine

**Files:** `app/services/delta_engine.py`, `app/services/dashboard.py` (view model plus the filters and sorting
shared with the API), `app/templates/digest.html`, the routes `POST /api/drift/evaluate[?snapshot_date=]`,
`GET /api/drift/alerts/latest` and `GET /api/digest/latest?format=json|md|html`, and the CLI command
`evaluate-drift [--date YYYY-MM-DD] [--markdown]`. The dashboard's **Sync ADO** button runs the sync and then
evaluates drift. **Evaluate drift** re-runs the evaluation only.

- [x] **Deltas** between Day N and the previous stored snapshot:
  - state transitions, `remaining_work` changes, new items, items that closed or left the area, and
    reassignments;
  - per member: items newly assigned and no longer assigned, state changes, and remaining work burned and added.
- [x] **Working-day calendar**, Mon–Fri minus `thresholds.holidays`:
  - `working_days_between(a, b)` counts the working days in `(a, b]` in O(1) per week, plus holidays;
  - `shift(day, ±n)` moves by working days.
- [x] **Stall**: the item's state is in `committed_states` (case-insensitive), and the working days idle are at
  least `stall_days_limit`. Severity is `high` at twice the limit.
  - *Idle* is measured from the last ADO activity. That is `System.ChangedDate` in the lead's time zone, which ADO
    bumps on every state, effort or other edit. So the Day-1 baseline flags long-dormant items at once, and a gap
    in syncs does not hide the real change date.
  - Snapshot history is the fallback when `ChangedDate` is missing: the date the (state, remaining work) tuple was
    last seen to change, else the date the item was first seen.
  - The digest also reports how many consecutive snapshots showed the same state and effort.
- [x] **WIP inflation / scope creep**: the baseline is the latest snapshot on or before today minus
  `wip_lookback_working_days`. While history is shorter than that, the earliest snapshot is used. An alert fires
  when both of these hold:
  - the member's active count grew by at least `max_new_unplanned_items`;
  - at least one item they held at the baseline is stalled, or shows zero progress (identical state, remaining work
    and ChangedDate).

  Severity is `high` at twice the threshold.
- [x] **Deadline risk**: the target date is within `deadline_warning_days` working days (due today counts), and
  the state is not in `closing_states` or `closed_states`. Overdue items are `high`.
- [x] Alerts are never raised for excluded identities. Unassigned items can raise stall and deadline alerts
  (`member_email` NULL in the API, shown as "Unassigned"); the Phase 4 notifier will skip them.
- [x] **Digest**: a JSON payload with counts, alerts, members (with alerts and deltas), unassigned alerts, missing
  target dates and deltas. It is rendered to Markdown (ADO text escaped) and to standalone HTML (autoescaped, light
  and dark), and stored per snapshot date.
- [x] **Idempotent re-evaluation**:
  - Alerts are upserted on (snapshot_date, type, member, item), so they keep their row ids, which the Phase 4 audit
    can reference.
  - Alerts that no longer apply are deleted.
  - Alert types owned by other pipelines (Phase 3) are never touched.
  - Reads and writes run in one `BEGIN IMMEDIATE` transaction, and the run is recorded in `sync_runs` as
    `drift_eval`.
  - The dashboard warns when a snapshot was re-synced after its last evaluation.

**Migration 3**
```sql
drift_alerts(id PK, snapshot_date, alert_type CHECK(alert_type IN ('stall','wip_inflation','deadline_risk',
             'focus_deviation','silent_slippage')), severity CHECK(severity IN ('low','medium','high')),
             member_email NOT NULL DEFAULT '',   -- '' = unassigned item
             work_item_id NOT NULL DEFAULT 0,    -- 0 = member-level alert (WIP inflation)
             summary, details_json, created_at, updated_at,
             UNIQUE(snapshot_date, alert_type, member_email, work_item_id))  -- sentinels: SQLite NULLs never collide
-- index: drift_alerts(member_email, snapshot_date)
digests(digest_date PK, payload_json, markdown, html, created_at)
```

**Tests: `tests/test_phase2_drift.py`** (35 tests)
- Working-day math: weekends, holidays (including holidays that fall on a weekend), a randomised cross-check
  against a naive count, and the horizon buckets.
- Stall: limit-1 / limit / 2×limit, committed states only, excluded and unassigned identities, holidays, the Day-1
  ChangedDate baseline, the lead time zone, sync gaps and the snapshot-history fallback.
- WIP inflation: with stalled existing work, with progressing work, below the threshold, high severity, baseline
  selection and the short-history fallback.
- Deadline risk: overdue, inside the window, due today, outside the window, closing state, missing date, excluded
  identity, and windows that span a weekend.
- Deltas, idempotent re-evaluation (stable ids, stale alerts removed, Phase 3 types untouched), duplicate-key
  rejection, a failed evaluation recorded with a rollback, and Markdown escaping.
- The digest API in json/md/html, including XSS escaping in the digest and the dashboard; API errors (409, 422);
  dashboard views, filters and the stale banner; work-item API filters and sorting.
- A two-day pipeline driven by real `run_ado_sync` snapshots, the CLI, and the v2 → v3 migration.

**Verification**
```bash
pytest -q && docker compose build
```

**Verification log (2026-12-06)**
- [x] `pytest -q` gives 110 passed (31 for Phase 0, 32 for Phase 1, 12 for TLS, 35 for Phase 2) on Python 3.13 and
  3.12.3. `ruff` (E,F,W,I,B,UP,SIM) is clean.
- [x] The image builds (runtime and test targets). `docker run --rm --network none dga-test` gives 107 passed and
  3 skipped (the repo deploy files are excluded from the image by design).
- [x] End-to-end with `docker compose up` (container `healthy`, schema v3) against the mock ADO server:
  - `POST /api/drift/evaluate` returns 409 before any sync.
  - The sync gives 4 members and 7 items; the evaluation succeeds; re-evaluating keeps the alert ids.
  - The digest serves `application/json`, `text/markdown` and `text/html`.
  - `GET /api/work-items/latest?horizon=missing` returns 3 of 7 items.
  - The dashboard renders 3 MISSING tags and the sortable tables.
  - `python -m app.cli evaluate-drift --markdown` works in the container, and its stdout is pure JSON or Markdown
    (logs go to stderr).
  - The mock saw only GETs plus the WIQL and batch POSTs.
- [x] Rendered in Chromium (Playwright) with a 3-snapshot demo dataset (36 items, 26 alerts) in light and dark,
  with no console errors. Checked:
  - deep links from the chart and the horizon bars;
  - combined filters with hash sync, the empty state and reset;
  - sorting with blanks last;
  - arrow-key tab switching;
  - tooltips on hover and focus.
- [ ] Evaluate against a real ADO org over several days. This is manual: run one sync per working day.

---

## Phase 3: Circleback Ingestion & Configurable LLM Reconciliation

At the start of this phase, check the Circleback payload field names against the
current Circleback API docs. The field mapping is isolated in
`circleback_client.parse_meeting()`.

**Files:** `app/clients/circleback_client.py`, `app/clients/llm_client.py`,
`app/services/reconciler.py`, routes `POST /api/ingest/circleback` and
`POST /api/webhooks/circleback`, the CLI command `ingest-circleback`, and the dashboard *Standups* tab (see
Dashboard UX). The new alert types are written with `db.upsert_drift_alerts(..., alert_types=('focus_deviation',
'silent_slippage'))`, so Phase 2 re-evaluations leave them untouched.

- [x] **Polling** (`api_poll`): `GET https://circleback.ai/api/meetings` with `Authorization: Bearer`. It follows the RFC 8288 `Link: <…>; rel="next"` header and honours `X-RateLimit-Remaining`/`Reset` and `Retry-After` by sleeping or stopping. It filters on `meeting_name_filter` and dedupes on meeting `id`.
- [x] **Webhook**: `X-Signature` must equal `hex(HMAC-SHA256(CIRCLEBACK_WEBHOOK_SECRET, raw_body))`, compared with `hmac.compare_digest`. A missing or bad signature gets a 401. The endpoint is disabled (404) unless `mode: webhook`.
- [x] **Speaker → roster matching** uses the stdlib only: exact email, then the email local part, then the normalised display name, then `difflib` ratio ≥ `fuzzy_match_threshold`.
- [x] **`llm_client.py`**: `BaseLLMClient.complete_json(system, user) -> dict` and `create_llm_client(cfg, secrets, http_client=None)`.
  - `ollama`: `POST {OLLAMA_BASE_URL}/api/chat` with `format: "json"` and `stream: false`.
  - `openai` / `openai_compatible`: `POST {base}/v1/chat/completions` with `response_format: {"type":"json_object"}`.
  - `azure_openai`: `POST {base}/openai/deployments/{deployment}/chat/completions?api-version=…` with an `api-key` header.
  - `gemini`: `POST …/v1beta/models/{model}:generateContent` with `generationConfig.responseMimeType: application/json`.
  - `anthropic`: `POST /v1/messages`, with strict JSON extraction (strip code fences, then take the first balanced `{…}`).
  - `ExternalLLMNotAllowedError` is raised both in the factory and before each request.
  - `EmailRedactor` maps emails to `MEMBER_n` in both directions and applies only to external providers.
- [x] **Extraction contract**: the Pydantic `StandupExtraction` model is `{matched_items:[{id:int,summary:str}], unplanned_work:[str], blockers:[str], off_board_ratio: float 0..1}`. IDs that are not among the member's active items are dropped. On malformed output it retries once with a corrective prompt; after that it stores `status='failed'` and continues.
- [x] **Focus deviation**: `off_board_ratio >= focus_drift_ratio` while the member's committed items show zero board movement.
- [x] **Silent slippage**: the member reports progress on an item in at least `silent_slippage_standups` (2) consecutive standups while ADO shows no change in state or effort.

**Circleback API check (Dec 2026).** circleback.ai could not be fetched from the build sandbox, so the facts below
come from web search of Circleback's API reference, its webhook help article and third-party webhook guides. Every
field name is isolated in `circleback_client.parse_meeting()`.

| Fact | Status |
|---|---|
| REST base `https://circleback.ai/api`, `Authorization: Bearer cb_…` | Confirmed |
| `GET /meetings` paginates with RFC 8288 `Link rel="next"` (opaque cursor); rate limits per account | Confirmed |
| Meeting fields `id, name, createdAt, updatedAt, duration, url, tags, icalUid, attendees[{name,email}]` | Confirmed |
| Webhook payload adds `notes` (Markdown), `actionItems[{id,title}]` and `transcript` | Confirmed |
| Action-item `assignee` and transcript entry keys (`speaker`, `text`, `timestamp`) | Parsed when present; tolerant of variants |
| `X-Signature` = bare lowercase hex HMAC-SHA256(signing secret, raw body); no prefix, no timestamp | Confirmed |
| List response is a bare array whose entries already carry `notes` and `attendees` (the parser also accepts `data`, `meetings`, `items`, `results` wrappers) | Confirmed (live run + connector source) |
| Transcript path is singular, `GET /meeting/{id}/transcript`; 400/404 means "no transcript" | Confirmed (live 404 on the plural path; connector source). Fixed after the first live run |
| Get one meeting, `GET /meeting/{id}` (singular, like delete) | Likely: `/meetings/{id}` is tried once on a 404, and the list entry is kept if both 404 |
| Rate-limit headers `RateLimit-Remaining` / `RateLimit-Reset` (no `X-` prefix), `Retry-After` on 429 | Confirmed (connector source); both spellings are read |
| `GET /meetings` defaults to `ownership=Mine` (meetings the key's owner recorded) | Noted; standups recorded by someone else's Circleback are not listed |

**Implementation notes (beyond the plan above)**
- `app/services/standup_ingest.py` orchestrates every source (`api_poll`, `webhook`, `file`). A module lock refuses
  concurrent runs (409); each run is recorded in `sync_runs` as `circleback_ingest`.
- **Dedupe and re-runs.** Meetings are upserted by id with a `content_sha256` over name, start, attendees, notes,
  action items and transcript (`new` / `updated` / `unchanged`). Polling skips the detail fetch when the stored
  `updatedAt` matches the list. A member's reconciliation re-runs only when it is missing, failed, or the meeting
  content changed (or with `--force` / `?force=true`).
- **The LLM is never called inside a SQLite write transaction.** Prompts are built from a read-only snapshot
  (the ADO snapshot on or before the meeting's local date), the LLM runs, then each result is saved in its own
  short transaction. If the LLM endpoint is unreachable, the rest of the run is marked `failed` with
  `attempts=0` instead of hammering it, and the run status is `failed`.
- **Prompt safety.** The system prompt tells the model that the meeting text is data, not instructions. Each
  member's prompt contains only that member's active items (id, title, state, remaining work) plus the notes,
  action items and up to 6,000 characters of transcript. External providers with `redact_emails` see `MEMBER_n`
  tokens, which are mapped back locally.
- **Ownership.** The reconciler owns `focus_deviation` and `silent_slippage` and upserts them for every snapshot
  date it touches. The Phase 2 drift engine only *reads* them into the daily digest; `DriftSummary` counts its own
  alerts and reports `standup_alerts_in_digest` separately.
- **Focus deviation** uses the member's latest successful standup mapped to the snapshot. The snapshot must be at
  most one working day older than the meeting, the member must have ≥1 committed item, and no committed item may
  have ADO activity since the previous working day. Severity is high when the ratio is ≥ (1 + limit) / 2.
- **Silent slippage** needs a streak of ≥ K consecutive successful standups that mention the item while
  (state, remaining, completed) is identical from each standup's snapshot to the evaluated one, with the oldest
  snapshot strictly earlier. A ChangedDate-only edit still counts as no progress. Severity is high at ≥ 2K.
- **Webhook route** (`POST /api/webhooks/circleback`): 404 unless enabled in webhook mode, 503 without a secret,
  413 over 5 MiB, 401 on a missing or bad signature, 422 on bad JSON. It stores synchronously and returns 202, then
  reconciles in a background task. Replays are `unchanged` and do not call the LLM again.
- **Webhook exposure.** The app stays on `127.0.0.1`. Publish only `/api/webhooks/circleback` through a reverse
  proxy or tunnel (for example a Caddy/nginx `location` block or a Cloudflare Tunnel ingress rule restricted to
  that path), never the dashboard or the trigger routes.
- **Extra API and CLI**: `GET /api/standups/recent?days=1..90`; `ingest-circleback --file PATH` (repeatable, a
  JSON array is OK) imports exported payloads offline.
- **Dashboard** (*Standups* tab): KPIs, a filterable and sortable table (member, status, search, hash sync), an
  off-board ratio bar with a "At or above the N% limit" warning (icon + label), matched items with dropped ids
  noted, unplanned work, blockers and the provider/model per row. Notices for disabled ingestion and failed runs.
  *Silent slippage* joins the work-item alert filter; both types appear in the Drift tab.

**Migration 4 (as built)**
```sql
circleback_meetings(meeting_id PK, name, started_at, meeting_date, source CHECK IN ('api_poll','webhook','file'),
                    url, remote_updated_at, attendees_json, notes, action_items_json, transcript_json,
                    content_sha256, ingested_at, updated_at)                -- index: meeting_date
standup_reconciliations(id PK, meeting_id FK → circleback_meetings ON DELETE CASCADE, member_email, meeting_date,
                        snapshot_date, match_method, matched_items_json, unplanned_work_json, blockers_json,
                        off_board_ratio, dropped_item_ids_json, llm_provider, llm_model,
                        llm_mode CHECK IN ('local','external'), attempts, status CHECK IN ('success','failed'),
                        error, meeting_sha256, created_at, updated_at,
                        UNIQUE(meeting_id, member_email))                  -- indexes: member, snapshot_date
```

**Tests: `tests/test_phase3_circleback_llm.py`** (56 tests): Link pagination, rate-limit handling, dedup, valid, invalid and missing HMAC, fuzzy matching, (a) the Ollama path, (b) the openai, gemini, anthropic and azure adapters, (c) refusal with `allow_external_api: false` at both config and client level, (d) the outbound body containing `MEMBER_n` and no raw emails, with emails restored in the result, the malformed-JSON retry followed by graceful failure, and both cross-check alerts. Also:
- the Circleback client refusing to send the token to a foreign host (via a `Link` header);
- re-queueing on content change, LLM outage acting as a circuit breaker, and meetings without a snapshot;
- broken slippage streaks;
- webhook replays;
- the API error codes, and escaping in the Standups tab;
- the CLI file import, the v3 → v4 migration with its FK cascade, and alert-type ownership across pipelines;
- a parser check that the dashboard's tab panels are siblings.

**Verification:** `pytest -q && docker compose build`

**Verification log (2026-12-06)**
- [x] `pytest -q` gives 166 passed (110 earlier + 56 for Phase 3, after the live-run fixes) on Python 3.13 and 3.12.3. `ruff`
  (E,F,W,I,B,UP,SIM) is clean.
- [x] The image builds (runtime and test targets). `docker run --rm dga-test` gives 163 passed and 3 skipped.
- [x] End-to-end with `docker compose up` (schema v4) against the mock ADO server and a mock Ollama `/api/chat`:
  - The ADO sync gives a snapshot with 7 items.
  - Webhook: unsigned → 401, wrong secret → 401, signed → 202 `accepted`/`new`. The background reconciliation
    succeeded for 2 members (one matched by email, one by the "Last, First" display name). A guest was left
    unmatched and a hallucinated item id was dropped. Replaying the same body gives `unchanged` with no LLM call.
  - `python -m app.cli ingest-circleback --file …` in the container: 1 new, 1 ignored (name filter), 1 reconciled,
    2 up to date.
  - Ollama received 3 calls, all `/api/chat` with `format: json` and `stream: false`. The ADO mock saw only GETs
    plus the read-only WIQL/batch POSTs.
  - Drift evaluation and the digest still work; the dashboard escapes `<b>` from LLM output.
- [x] Rendered in Chromium (Playwright) in light and dark. The Standups tab shows the KPIs, the status icons, the
  ratio bars and the limit warning; the member filter narrows to 2 rows and updates `#standups?member=…`; no
  console errors. This run caught a missing `</section>` that hid the tab, which is now covered by a test.
- [x] First live run against a real Circleback account (`api_poll`): the list and pagination worked, the
  transcript call 404'd on the plural path, and the stored meeting produced no member updates without saying
  why. Fixed in a follow-up:
  - singular `/meeting/{id}` paths, and `RateLimit-*` headers;
  - every skipped meeting is now explained: `IngestSummary.meetings_without_snapshot / _content / _members`,
    a warning log with counts only, and a *Meetings* table on the Standups tab (on / not on roster, excluded,
    attendee emails, notes / action items / transcript, snapshot used);
  - a meeting held before the very first ADO sync is reconciled against the earliest later snapshot;
  - a meeting with no notes, action items or transcript yet is not sent to the LLM.
- [ ] Evaluate against a real Circleback account (manual): a week of standups in `api_poll` mode, then a webhook
  through a tunnel.

---

## Phase 4: Transparent Outlook Notifier & Scheduler

**Files:** `app/clients/graph_client.py`, `app/services/notifier.py`, `app/services/scheduler.py`, the
scheduler lifecycle and routes in `app/main.py`, the *Notifications* tab, and the CLI commands `notify` and
`run-daily`. The notifier reads the persisted `drift_alerts` rows (stable ids) and skips unassigned alerts.

- [x] **Graph auth**: a client-credentials token from `{graph.authority}/{tenant}/oauth2/v2.0/token` (scope `https://graph.microsoft.com/.default`), cached until two minutes before expiry, or a delegated `GRAPH_ACCESS_TOKEN`. The mailbox path is `/me` for a delegated token and `/users/{sender_mailbox}` for app-only auth.
- [x] `create_draft()` calls `POST …/messages`. `send_mail()` calls `POST …/sendMail` and requires a `SendPermit`, which only `issue_send_permit()` (the dual-lock check) can construct. The client re-checks the three locks against its own config and clock, and the permit's day, recipient and backup, before every send.
- [x] **Modes** (`notifier.governance_mode()`, the single source for the dashboard, CLI and API):
  - Calibration (leave mode disabled): save the Lead Digest only, and never email members. With `notifier.calibration_previews`, the would-be check-ins are recorded as `dry_run` previews.
  - Leave mode with auto-send off, or with today outside the window: create Drafts. Without Graph credentials, write a `dry_run` row to `notification_audit`.
  - Leave mode with auto-send on and today inside `[start, end]`: send the check-in to the flagged member and CC `acting_backup_email`.
- [x] **Message**: the subject is the constant prefix `[Automated Delivery Check-in | Lead OOO]`. The body opens with the automated-message disclosure and the name of the acting backup, and lists the factual alert items. It never uses first-person wording as the lead. Drafts and sends both go through `OutgoingMessage.check_transparency()` (prefix, disclosure, backup in CC).
- [x] **Cooldown**: no member gets a second send within `cooldown_hours_per_member` (default 48h), based on the `notification_audit` timestamps. Drafts have their own cooldown (`notifier.draft_cooldown_hours`, default 24h) so they don't pile up.
- [x] **Scheduler**: when `schedule.enabled`, `BackgroundScheduler` runs one CronTrigger per job in `lead.timezone`. The dashboard has the buttons Sync ADO, Evaluate drift, Ingest standups and Notifier dry run, plus the notification audit table.

**Implementation notes (beyond the plan above)**
- **Configurable** (`lead_governance.notifier`): `alert_types`, `min_severity`, `max_items_per_message` (the rest
  are summarised as "… and N more"), `draft_cooldown_hours`, `max_snapshot_age_days`, `calibration_previews`,
  `reply_to_backup`, `cc_lead` and `include_work_item_links`. `graph` gained `save_to_sent_items`, `authority` and
  `base_url` (https only, for national clouds). A schedule cron set to `null` leaves that job out. The subject
  prefix and the disclosure stay code constants; a `subject_prefix` key is rejected by `extra="forbid"`.
- **Fresh, evaluated data only.** The notifier refuses to run (`NotEvaluatedError`, 409) unless the latest
  snapshot has a drift evaluation that is newer than its last sync. Drafts and sends are `blocked` when
  the snapshot is older than `max_snapshot_age_days`.
- **Graph is never called inside a DB transaction.** The run reads everything first, then delivers each check-in
  and writes its audit row in its own short transaction. A Graph auth failure stops the remaining attempts of
  that run (`failed`, "not attempted"); any other Graph error fails only that check-in.
- **Message details**: plain-text body (no HTML from ADO titles), `Reply-To` the backup, and the header
  `X-Delivery-Governance: automated-check-in`. Selection skips unassigned alerts, `exclude_emails` and the lead.
- **Lead digest**: recorded once per snapshot as `lead_digest` / `saved` (never emailed). Dry runs do not record it.
- **Routes**: `POST /api/notify/run?dry_run=` (409 already running or not evaluated, 503 Graph configuration,
  502 Graph or check-in failure with the summary), `GET /api/notifications?limit&status&recipient`,
  `GET /api/governance` (mode, locks, Graph status, schedule with next runs, notifier settings). `/health` adds
  `governance_mode` and `scheduler`.
- **Cross-site guard**: state-changing routes (sync, evaluate, ingest, notify) refuse browser requests from another
  site (`Sec-Fetch-Site: cross-site`, or an `Origin` that is not the dashboard's host) with 403, so a page on
  another site cannot trigger drafts or sends through the lead's browser. The webhook keeps its own HMAC check.
- **CLI**: `notify [--dry-run]` and `run-daily [--dry-run]` (sync → ingest, skipped while Circleback is off →
  drift → notifier, skipped if drift failed). `check-config` prints the notifier mode, why sending is blocked,
  Outlook readiness and the schedule.
- **Scheduler**: jobs use `max_instances=1`, `coalesce=True` and a one-hour misfire grace. It is started in the app
  lifespan and shut down on exit; the job list and next runs are logged at startup.

**Migration 5 (as built)**
```sql
notification_audit(id PK AUTOINCREMENT, run_id, created_at, snapshot_date,
                   notification_type CHECK(IN ('member_checkin','lead_digest')),
                   mode CHECK(IN ('calibration','leave_draft','leave_send','dry_run')),
                   recipient_email, cc_json, subject, body, graph_message_id,
                   status CHECK(IN ('saved','dry_run','drafted','sent','blocked','skipped','skipped_cooldown','failed')),
                   reason, alert_ids_json)
-- ix_notify_recipient (recipient_email, status, created_at), ix_notify_created (created_at)
```

**Tests: `tests/test_phase4_outlook_guards.py`** (41 tests): the 16-case matrix over enabled, auto_send and the
window (unset / before / inside / after), asserting that `/sendMail` is called only when all three locks hold
(respx route call counts). Also: calibration never emails members and saves the digest once; every check-in has
the prefix, the disclosure, the CC, the Reply-To and the header, and no first-person wording; the prefix and
disclosure cannot be configured; `SendPermit` cannot be built directly and `send_mail` re-checks the locks even
when the config validators are bypassed; send cooldown at 47h and 49h; draft cooldown; dry run without
credentials and on request; stale data blocked; auth failure stops further attempts, a transient failure fails
one check-in; token errors never echo the secret; delegated tokens use `/me`; selection rules and capping; the
evaluation requirement; the scheduler registers jobs only when enabled and starts and stops with the app; the
API, the Notifications tab, cross-site refusal and CLI `notify` / `run-daily`; migration v4 → v5.

**Verification**
```bash
pytest -q
docker compose up --build -d && curl -fsS http://127.0.0.1:8080/health
curl -fsS -X POST http://127.0.0.1:8080/api/notify/run?dry_run=true && docker compose down
```

**Verification log (Phase 4)**
- [x] `pytest -q` gives 207 passed (166 earlier + 41 for Phase 4) on Python 3.13 and 3.12.3. `ruff` (E,F,W,I,B,UP,SIM)
  is clean.
- [x] The image builds (runtime and test targets). `docker run --rm dga-test` gives 204 passed and 3 skipped.
- [x] End-to-end with `docker compose up` (container `healthy`, schema v5, scheduler running) against the mock ADO
  server and an HTTPS mock of the identity platform and Graph, whose certificate is signed by a test root CA
  in `./certs`:
  - `POST /api/notify/run` before any snapshot returns 409; after Sync ADO and Evaluate drift (4 members,
    6 alerts) a request with `Origin: https://evil.example` returns 403.
  - Calibration (API): digest `saved`, 4 `dry_run` previews; dry run on request: 4 `dry_run`. Graph received
    nothing.
  - `notify` with leave mode on and auto-send off: 4 drafts (`POST /users/{sender}/messages`), 0 `sendMail`.
  - Auto-send on but the window starting tomorrow: mode `leave_draft`, 4 `skipped_cooldown` (draft cooldown),
    0 `sendMail`.
  - All three locks: 4 `sendMail`, each with the prefix, CC and Reply-To the backup, the
    `X-Delivery-Governance` header, a plain-text body and `saveToSentItems`. A second run: 4 `skipped_cooldown`.
  - `GET /api/notifications` returned all 25 audit rows with the right mode and status; the container logs
    contained no secret or token.
  - A notifier cron set two minutes ahead fired inside the container and recorded a `notifier` run.
- [x] The verification commands above with the shipped config: `/health` returns 200 (schema v5, `calibration`,
  scheduler off). `POST /api/notify/run?dry_run=true` returns 409 "No ADO snapshot yet", as it should with no ADO
  connected; `check-config` reports `Outlook: dry run only (graph.enabled is false)` and `Schedule: off`.
- [x] Rendered in Chromium (Playwright) in light and dark, and at 420px wide: the Notifications tab shows the
  locks, Outlook and schedule, KPIs and the audit with expandable messages; no console errors and no horizontal
  page overflow.
- [ ] Draft and send against a real Microsoft 365 tenant (manual): register the app, scope it with an application
  access policy, run in `leave_draft` for a day, then review the drafts before enabling auto-send.

## Weekly member summaries (requested after Phase 4)

Goal: the lead generates a per-person weekly summary of what that person reported in standups, sends it to them to
check, and the person pastes it into the activity tracker their people manager reads. It is a separate **Weekly
reports** tab, not part of the notifier: the notifier is about automated email during leave, while this is a
document the lead hands over by hand.

- [x] **Service** `app/services/weekly_report.py`, built only from stored data (no LLM, no network, no migration):
  - The week runs Monday to Sunday in `lead.timezone`; a future week is refused.
  - Work items: only those matched in the member's own successful standup extractions that week, each with its
    dated standup lines (the same line on the same day is kept once). Assigned work the member did not mention is
    never listed (changed after review: the first version listed every assigned item).
  - ADO context for those items only: the state at the end of the week (resolved this week, closed or moved off
    the board, open, reassigned, or not in the snapshots) and the hours logged while it was theirs.
  - From the member's standups: unplanned work and blockers, merged across days. Their follow-ups come from the
    meeting's action items, matched to them by email or name.
  - Dated activity rows (standup lines only) in the column order of an activity sheet, totals, and notes.
  - Members come from the stored roster plus standup extractions (earlier members stay selectable);
    `ado.exclude_emails` is honoured.
- [x] **Report page** `GET /reports/weekly?member=&week=` (standalone and printable): KPI tiles, work items
  discussed, unplanned / blockers / follow-ups, daily activity, and how it was built. Actions:
  **Copy rows for Excel** (TSV), **Copy as text**, **Download CSV**, **Email to …** (a `mailto:` link for the lead's
  own mail client, with a paste placeholder when the text is too long for a link), **Print**. A member/week switcher
  and previous/next links.
- [x] **Dashboard tab** *Weekly reports*: a member and week picker (on Monday and Tuesday it defaults to last week)
  and *Team at a glance*, a four-week grid (items discussed, completed, standups, blockers) whose cells open the
  summary.
- [x] **API and CLI**: `GET /api/reports/weekly?format=json|csv|text`, `GET /api/reports/weekly/overview`,
  `weekly-report --member --week --format --output`.
- [x] **Recovery**: `backup-db [--to]` (SQLite online backup into `data/backups/`, never overwrites, folder 0700 and
  file 0600). Restore steps are in the README under *Data and privacy*.
- [x] **Safety**: board and meeting text is autoescaped on the page and set through `textContent` in JS. CSV/TSV
  cells that start with `= + - @` get a `'` and tabs and newlines are flattened, so a hostile ADO title cannot become
  a formula. A summary holds only that member's data. Every output starts with a "generated automatically, please
  check" disclaimer. Nothing is emailed by the engine.

Verification:

```bash
pytest -q tests/test_weekly_reports.py
docker build --target test -t dga-test . && docker run --rm dga-test
docker compose up --build -d
```

```bash
docker compose exec governance-agent python -m app.cli weekly-report --member <email> --format text
```

```bash
docker compose exec governance-agent python -m app.cli backup-db && docker compose down
```

**Verification log (weekly summaries)**
- [x] `pytest -q` gives 223 passed (207 earlier + 16 in `tests/test_weekly_reports.py`) on Python 3.13 and 3.12.3.
  `ruff` (E,F,W,I,B,UP,SIM) is clean. The fixture has three items assigned to the member that change on the board
  but are never mentioned; the tests check they appear in no output (JSON, rows, CSV, text, page). They also
  cover every end-of-week ADO status, hours logged, ordering, same-day duplicates, per-member isolation,
  determinism, the empty Circleback-off case, unknown and excluded members, the CSV BOM and formula escaping, the
  text layout, every route and error code, the mailto length limit, the dashboard tab, the CLI and `backup-db`
  (including refusal to overwrite and the file modes).
- [x] The image builds (runtime and test targets). `docker run --rm --network none dga-test` gives 220 passed and 3
  skipped.
- [x] End-to-end with `docker compose` (read-only root filesystem) on a database with a week of snapshots and
  standups:
  - JSON lists the 5 mentioned items (resolved, closed, open, reassigned, not on the board), and none of the 3
    unmentioned ones.
  - CSV (`text/csv`, `attachment; filename="weekly-summary-dev.alpha-2026-12-07.csv"`, a BOM) has 10 rows, all
    standup lines, with the formula title written as `'=HYPERLINK(…)`. Text output and `weekly-report` in the
    container match.
  - 404 for unknown and excluded members; 400 for a future or invalid week; the overview API.
  - The report page escapes board text and has a `mailto:` link. The dashboard tab defaults to last week on a
    Monday. A cross-site POST still returns 403.
  - `backup-db` inside the container writes `data/backups/…` and refuses an existing name (exit 2).
  - Restore drill: stop, replace `pulse_history.db` with the backup, start. The regenerated CSV is byte-identical,
    and the logs show no errors.
  - With the shipped config and an empty database, `/health` returns 200, the overview has no members, and the
    dashboard shows the usual "No ADO snapshot yet".
- [x] Rendered in Chromium (Playwright) in light and dark, and at 420px wide (the tab and the report page): no
  console errors and no page overflow; wide tables scroll inside their card. *Copy rows for Excel* put the header
  and 10 rows on the clipboard and announced it.
- [ ] Paste into the team's real activity sheet (manual): check that the column order suits it, or reorder the
  columns after pasting.

## Target dates from a sheet (requested after the weekly summaries)

Goal: most items have no target date in ADO. The lead downloads the active work items as a short CSV, fills the
Target date column in Excel, and uploads the file; the engine then uses those dates. ADO is never written to (the
PAT stays read-only).

- [x] **Download** `GET /api/work-items/target-dates` (and `export-target-dates`): the latest snapshot's items, by
  assignee, with only ID, Title, Type, State, Assigned to and Target date (prefilled with the date in effect).
  UTF-8 with a BOM; text cells go through `excel_safe()`.
- [x] **Upload** `POST /api/work-items/target-dates` (raw CSV body, at most 2 MB; no new dependency) and
  `import-target-dates FILE|-`:
  - Only the ID and Target date columns are read, found by header name. Comma, semicolon and tab files are
    accepted, as are UTF-8, Windows-1252 and UTF-16 ("Unicode Text"); an `.xlsx` is refused with instructions.
  - Dates: ISO, day-first, month-first, two-digit years, month names, a time suffix, and Excel serial numbers.
    Day-first or month-first comes from the file (one day above 12 settles it; mixing both is refused), otherwise
    from the new `lead.date_order` (default `DMY`).
  - All or nothing: any bad row (unreadable or impossible date, year outside 2000–2099, bad ID, the same ID with
    two dates) refuses the whole file and lists every problem by row. `dry_run` previews.
  - Per row: a date different from ADO's is saved; the same date as ADO's, or an empty cell, removes the sheet
    date. Unknown IDs are skipped and reported. An unedited round trip through Excel changes nothing.
  - Each upload that changes something is recorded in `sync_runs` (`target_dates`) and followed by a drift
    evaluation of the latest snapshot.
- [x] **Storage and use**: migration 6 adds `manual_target_dates`. `db.list_work_items` applies it
  (`target_date_field` = `"Manual"`), so the work items table (marked *from sheet*), the horizon, the missing
  count, deadline-risk alerts, the digest and check-ins all use it. Snapshots keep ADO's own values.
- [x] **Dashboard**: a *Target dates sheet* card on the Work items tab with Download, a file picker and
  *Upload and apply*; problems are listed with `textContent`; counts and the last upload are shown.

Verification:

```bash
pytest -q tests/test_target_dates.py
docker build --target test -t dga-test . && docker run --rm dga-test
docker compose up --build -d
```

```bash
curl -fsS -o dates.csv http://127.0.0.1:8080/api/work-items/target-dates
```

```bash
curl -fsS -X POST -H 'Content-Type: text/csv' --data-binary @dates.csv "http://127.0.0.1:8080/api/work-items/target-dates?dry_run=true"
```

**Verification log (target dates sheet)**
- [x] `pytest -q` gives 251 passed (223 earlier + 28 in `tests/test_target_dates.py`) on Python 3.13 and 3.12.3;
  `ruff` (E,F,W,I,B,UP,SIM) is clean. The tests cover the export (order, prefill, formula escaping), every date
  form, file-level day/month detection and the config fallback, other file shapes, every refusal, set / change /
  clear / unknown / ADO-kept, dry run and all-or-nothing, an unedited Excel round trip, deadline alerts from a
  sheet date, the routes (413, 400 with problems, 403 cross-site), the dashboard card and the CLI with stdin.
- [x] The image builds; `docker run --rm --network none dga-test` gives 248 passed and 3 skipped.
- [x] End-to-end with `docker compose` on a database prepared as schema v5: the container migrated it to v6.
  - Download: `attachment; filename="target-dates-2026-12-09.csv"`, CRLF and a BOM, formula title escaped.
  - Excel-style edit, saved as Windows-1252 with day-first dates: the dry run and the upload both reported 2 new
    and 5 unchanged. The order was detected from the file (`08-01-2027` read as 8 January 2027). Drift was
    re-evaluated, and `/api/work-items/latest` showed both dates as `Manual`.
  - The unedited download, re-saved day-first, changed nothing. A bad date returned 400 with the row listed, and
    a cross-site POST returned 403.
  - `import-target-dates -` through `docker compose exec` (stdin) saved a date and re-evaluated drift.
    `export-target-dates` showed it, and `/api/sync/runs` recorded the import. The logs show no errors.
- [x] In Chromium (Playwright), light and dark, and at 420px wide: Download saved the file through the link; a
  broken file listed both bad rows and saved nothing; the fixed file saved 2 dates; after reloading, the table
  marked them *from sheet*. No page overflow; the only console error is the intentional 400.
- [ ] With the team's real Excel (manual): check the saved CSV format and date format on the lead's machine.


---

## Milestone dates and stage drift (requested after the target dates sheet)

Goal: the single target date becomes three planned dates per work item (Dev complete, QA automation, QA sign-off).
The sheet carries all three, the dashboard shows them, and the engine says in which stage an item is drifting.

- [x] **Stage from ADO state**: new `ado.milestone_states` (`dev_complete` default `[Resolved]`, `qa_automation`
  and `qa_signoff` empty). A state listed for a later milestone counts for the earlier ones; a state may be listed
  under one milestone only (refused at config load). Stages: Dev, QA automation, QA sign-off, Signed off
  (`app/services/milestones.py`). Nothing infers a stage from dates or standups.
- [x] **Storage**: migration 7 adds `manual_milestone_dates` (one row per item and milestone), copies the
  migration-6 dates in as QA sign-off and drops `manual_target_dates`. `db.list_work_items` exposes
  `dev_complete_date`, `qa_automation_date` and keeps `target_date` as QA sign-off (the sheet's, else ADO's).
- [x] **Sheet**: columns ID, Title, Type, State, Assigned to, Dev complete, QA automation, QA sign-off. Only the
  milestone columns in the file are read (the old *Target date* column is read as QA sign-off); header names are
  flexible; two columns for one milestone, or dates out of order in a row, refuse the file. An empty cell clears
  that milestone; for QA sign-off, ADO's own date also clears it. Problems name the row and the column.
- [x] **Drift**: `delta_engine.check_milestones` gives each item its stage, a status per milestone (reached, late,
  at risk, on track, no date) and a drift status (the worst of the milestones ahead). Deadline risk now checks
  every milestone not yet reached: high when one has passed, medium within `deadline_warning_days`. The summary
  names the stage, e.g. *Drifting in QA automation: QA automation was due …; QA sign-off (…) has passed too*.
  `closing_states` no longer exempts an item (it only labels the workload chart): a Resolved item is in QA.
  The digest adds `stages`, `counts.late` and `counts.at_risk`, and a *Stage drift* line in Markdown and HTML.
- [x] **Dashboard and API**: Overview *Stage drift* table (items per stage: late, at risk, on track, no date;
  each count links to the filtered list); KPI *Late in a stage*; work items table with a Stage column (status with
  icon and label) and a column per milestone date (late / at risk / reached notes); Stage and Drift filters
  (kept in the URL). `/api/work-items/latest` takes `stage`, `drift` and `sort=stage`.

Verification:

```bash
pytest -q tests/test_milestones.py tests/test_target_dates.py tests/test_phase2_drift.py
docker build --target test -t dga-test . && docker run --rm dga-test
docker compose up --build -d
```

```bash
curl -fsS "http://127.0.0.1:8080/api/work-items/latest?drift=late"
```

**Verification log (stage milestones)**
- [x] `pytest -q` gives 260 passed on Python 3.13 and 3.12.3 (7 new in `tests/test_milestones.py`; the sheet tests
  rewritten for three columns, 30 now; the deadline tests updated for stage-aware wording, with Resolved items now
  checked). `ruff` (E,F,W,I,B,UP,SIM) is clean.
- [x] The image builds; `docker run --rm --network none dga-test` gives 257 passed and 3 skipped.
- [x] End-to-end with `docker compose` on the schema-v6 database from the target-dates run (two single target
  dates stored): the container migrated it to v7 and both dates became QA sign-off dates; the old table is gone.
  - Download: the three date columns, sign-off prefilled, formula title escaped.
  - An Excel-style edit (Windows-1252, day-first dates) saved 6 new dates; the order was detected from the file.
    `/api/work-items/latest` showed #101 (Resolved) in QA automation and late, #103 late in Dev, #104 and #105
    at risk in Dev; `?drift=late` returned [101, 103]; the alerts read *Drifting in QA automation: QA automation
    was due 2026-12-07, 2 working days ago; still Resolved*.
  - The old single-date sheet changed only QA sign-off; a row with Dev complete after QA automation returned 400
    with the row named; an unedited round trip changed nothing; a cross-site POST returned 403.
  - `import-target-dates -` with only a QA automation column saved it and left the other dates alone;
    `export-target-dates` showed it; both uploads are in `/api/sync/runs` with the columns read. The digest has
    the *Stage drift* line. The logs show no errors.
- [x] In Chromium (Playwright), light and dark, and at 420px wide, on a sample board covering every stage and
  status: the Stage drift table, the KPI, the stage and milestone columns and the `#items?stage=…&drift=…` links
  work; no page overflow and no console errors.
- [ ] With the team's real ADO states (manual): set `ado.milestone_states` to the team's workflow and check the
  stages on the Work items tab.

---

## Weekly summaries: only items talked about, and concise (requested after the stage milestones)

Goal: a member's weekly summary shows only the stories they talked about in standups, and reads as a short summary
rather than a day-by-day log. The cause of "every story shows up": the extraction prompt lists the member's
active items, and the model handed the whole list back as matched (often with "No update" summaries).

- [x] **Mention check** (`app/services/mentions.py`, plain Python): a matched item is kept only if its summary does
  not say it did not come up, and the meeting text (notes, action items, transcript) refers to it by id or by a
  distinctive title word (not a common or work word, not in more than half of the member's titles; plurals,
  -ing/-ed and a shared 4-letter prefix match). The prompt also tells the model to leave out what was not talked
  about.
- [x] **Storage**: migration 8 adds `unmentioned_item_ids_json` and `mention_check` to `standup_reconciliations`.
  New extractions store the left-out ids; rows from earlier versions are re-checked without the LLM at app start,
  before each ingest and before `weekly-report`, and the standup alerts of the snapshots they belong to are
  refreshed. The Standups tab lists them as *Left out, not talked about*.
- [x] **Concise summary**: one line for the week instead of six tiles; one row per item with its latest update
  (first sentence, 140 characters at most), the days it came up and its end-of-week ADO state with hours;
  blockers, unplanned work and follow-ups only when present; the day-by-day rows (still the CSV / Copy rows content)
  and the build notes folded into `<details>`. **Copy as text** and the email link carry the short version.

Verification:

```bash
pytest -q tests/test_mentions.py tests/test_weekly_reports.py tests/test_phase3_circleback_llm.py
docker build --target test -t dga-test . && docker run --rm dga-test
docker compose up --build -d
```

**Verification log (mention check and concise summaries)**
- [x] `pytest -q` gives 285 passed on Python 3.13 and 3.12.3 (21 new in `tests/test_mentions.py`, 4 new weekly
  summary tests; Phase 3 fixtures now name the items in their notes). `ruff` (E,F,W,I,B,UP,SIM) is clean.
  `test_api_notify_errors` read the wall clock and failed once the sample snapshot was two days old; it now pins
  the date (unrelated to this change).
- [x] The image builds; `docker run --rm dga-test` gives 282 passed and 3 skipped.
- [x] End-to-end with `docker compose` on a copy of the schema-v7 database from the stage-milestones run (stored
  extractions listing every item; one meeting's notes edited to talk about two of them): the container migrated
  it to v8 and logged *5 work item(s) the meetings never referred to were left out of 3 extraction(s)*; Alex's
  summary went from 5 items to the 2 the notes mention; the Standups tab listed the rest (titles escaped). A restart
  re-checked nothing; the logs show no errors.
- [x] In Chromium (Playwright), light and dark, and at 420px wide: the glance line (icons with labels), the item
  table, the extras card and the folded sections render without page overflow or console errors; **Copy as text**
  copies the short version.
- [ ] With the team's real standups (manual): open a weekly summary and check that every listed story was talked
  about, and that no story that was talked about is listed on the Standups tab as left out.

---

## Weekly summaries: updates in the standup's own words (requested after the concise summaries)

Goal: the *Latest update* for an item is what the member said about it in the standup, not the item's title. The
cause: the model's per-item summary often repeated the title, and the summary page showed that summary.

- [x] **What was said** (`app/services/mentions.py`): the meeting text is split into clauses with who they belong to
  (a `### Name` section, a `Name:` prefix at the start of a line or sentence, the action item owner, the transcript
  speaker). For each kept item, `said` is the best clause that refers to it (id first, then title words, then
  earliest), followed by the next clauses of the same line until one refers to another of the member's items or
  another person starts. When the notes attribute lines to people and the member has lines of their own, only the
  member's clauses count, both for keeping an item and for its update. A topic prefix ("Refund export:") stays with
  the person whose section it is in.
- [x] **Shown update** (`mentions.update_text`): `said`, else the LLM summary when it says more than the title
  (generic filler words ignored), else blank. Used by the weekly summary (page, text, CSV/TSV) and the Standups tab.
- [x] **Prompt**: the model is told to summarise what the member said in their words, never the item title, and to
  leave out items with "no update". `said` set by the model is discarded.
- [x] **Stored rows**: `MENTION_CHECK_VERSION` is 3, so extractions stored earlier are re-checked from their stored
  meeting at app start, before each ingest and before `weekly-report` (no LLM call, no new migration).

Verification:

```bash
pytest -q tests/test_mentions.py tests/test_weekly_reports.py
docker build --target test -t dga-test . && docker run --rm dga-test
```

**Verification log (updates in the standup's own words)**
- [x] `pytest -q` gives 290 passed on Python 3.13 and 3.12.3 (new: the member's own line, lines stopping at another
  item or person, topic prefixes inside a person's section, update vs title, the LLM's `said` ignored, the weekly
  page showing the standup words). `ruff` (E,F,W,I,B,UP,SIM) is clean.
- [x] The image builds; `docker run --rm dga-test` gives 287 passed and 3 skipped.
- [x] A realistic week (per-person Circleback notes with topic prefixes; every stored LLM summary equal to the
  item's title) served by the app: the start-up re-check left 6 items out of 2 extractions; Alex's summary lists
  only #301 (*Finished the payment retry unit tests; PR #4411 is in review.*) and #302 (*Refund export: started the
  CSV writer. Blocked on refund test data from QA.*). Before this change it listed #303 and #305 from Blair's lines
  and showed titles as updates. The day-by-day rows show each day's own line. Light, dark and 420px views render
  without overflow or console errors.
- [ ] With the team's real standups (manual): check that each update is something the member said.

---

## Active members and the state-to-stage map (requested after the standup-words summaries)

Goal: on the Overview, the lead can mark members inactive (moved to another team, or left) so every other page shows
only active members' work; and can say which ADO state (Active, Peer Review, ...) is in which stage (Dev, QA
automation, QA sign-off), because with the default map every item showed as Dev.

- [x] **Storage**: migration 9 adds `inactive_members (email, marked_at)` and `state_stages (state_key, state, stage,
  updated_at)`. Settings live in SQLite only: the YAML stays read-only, ADO is never written.
- [x] **Inactive members are hidden when data is read**, never deleted: `analyze_snapshot` leaves out their items
  (today, previous and baseline snapshots, so no false "closed or left") and roster rows; `db.list_drift_alerts` leaves
  out their stored alerts, including the standup reconciler's, so the digest and notifier never include them; the
  Standups tab, the weekly-report picker and grid, and the milestone sheet export skip them. A summary can still be
  built by email. Standups they attend are still reconciled, so marking them active again loses nothing.
- [x] **Stage map**: new `ado.stage_states` in stage terms (`dev`, `qa_automation`, `qa_signoff`, `signed_off`; any
  other state is Dev; default `qa_automation: [Resolved]`, the same as before). The older `milestone_states` is
  converted (a state under a milestone puts the item in the next stage); setting both is refused. `ms.StageMap`
  applies the dashboard's per-state choice on top; choosing the YAML's own stage removes the dashboard entry.
  `check-config` prints the YAML map.
- [x] **Overview cards**: *Active team members* (tick boxes; roster first, earlier members folded away; items per
  member; inactive since) and *Workflow states and stages* (each state on the board with its item count, a stage
  picker and its source; a warning when every state is in Dev). Changed rows are marked and counted; **Save** posts
  only the changes. The Team workload card and the KPI say how many are hidden; Stage drift links to the map.
- [x] **API**: `GET/POST /api/settings/members`, `GET/POST /api/settings/stages` (behind the cross-site guard; 400 for
  an unlisted email, an unknown stage or a bad state name). Each save evaluates drift for the latest snapshot again.
  `/api/roster/latest` adds `active`.

Verification:

```bash
pytest -q tests/test_team_settings.py tests/test_milestones.py
python -m app.cli check-config
docker build --target test -t dga-test . && docker run --rm dga-test
```

**Verification log (active members and stage map)**
- [x] `pytest -q` gives 305 passed on Python 3.13 and 3.12.3 (15 new in `tests/test_team_settings.py`: config in stage
  terms and the older form, refusals, the dashboard choice winning and going back to the YAML, inactive members hidden
  from analysis, stored alerts, dashboard, standups, weekly lists, sheet export and check-ins and brought back, routes
  with the cross-site guard, escaping of ADO state names, migration 9). `ruff` (E,F,W,I,B,UP,SIM) is clean.
- [x] The image builds; `docker run --rm dga-test` gives 302 passed and 3 skipped.
- [x] The runtime image on a copy of a schema-v8 database (read-only root, no capabilities): migrated to v9; marking a
  member inactive and setting *Resolved* to QA sign-off through the API worked and re-evaluated drift; a cross-site
  POST got 403; both settings survived a container restart; `check-config` prints the stage map; no errors logged.
- [x] In Chromium (Playwright) on a board with *Active, Peer Review, Ready for QA, QA Automation, Resolved, New* and a
  member who moved team: before, the stage drift card showed 7 items in Dev and 1 in QA automation; after picking the
  stages and saving, Dev 5 · QA automation 2 · QA sign-off 1, with the deadline alert naming the new stage. After
  unticking the member, their 2 items, alerts and standup disappeared from every tab and the KPI read *2 Dev · 1
  inactive hidden*. Light, dark and 420px render without page overflow or console errors.
- [ ] With the team's real board (manual): map the team's states on the Overview and check the stage drift card.

## The gist of the week in weekly summaries (requested after the Overview settings)

Goal: the weekly summary is used to fill in the activity tracker, and standups repeat the same words day after day.
Each item should get one meaningful line for the week (what got done and where it stands), plus a short overview,
instead of the latest standup line as it was said.

- [x] **The LLM writes it** (`app/services/weekly_gist.py`): one call per member and week. The prompt holds only that
  member's own standup updates (the lines the mention check kept, by item and day), their blockers and unplanned
  work: no ADO data, names or emails (redacted for an external provider). Reply `{overview, items: [{id, gist}]}`,
  validated with Pydantic; ids not in the prompt are dropped; a gist that only repeats the title or shares no word
  with that item's updates is refused. One corrective retry, then whatever is valid is kept; items without a valid
  gist show their latest standup update; nothing valid is recorded as failed.
- [x] **Stored, so it is stable**: migration 10 adds `weekly_gists` (one row per member and week: the last attempt,
  its LLM, and the SHA-256 of the prompt's input). A report uses a stored gist only when the key matches the current
  standup lines, so the same standups always give the same summary, and a new standup makes it out of date. Building
  a report still calls nothing. `write_weekly_gist()` reads, closes the database, calls the LLM, then saves in one
  short transaction; a lock per member and week stops two tabs from calling twice; a failed rewrite keeps the gist.
- [x] **Page**: *The week in brief* card (overview, which LLM wrote it and when, **Rewrite**); the items table shows
  *This week* (the gist) with *standup words* marking any item the gist did not cover. Opening a summary with no gist
  for the current standups writes one (one POST, then a reload); after a failure it shows the reason and **Try
  again**, without retrying on its own. The day-by-day lines stay folded away with their own CSV link.
- [x] **Tracker rows**: **Copy rows for Excel** and the CSV are now one row per item for the week (Week of, Member,
  Work item, Title, Update = the gist, Category, ADO state at week end, Days mentioned), then blockers, unplanned
  work and follow-ups; `rows=daily` / `--daily` keeps the old day-by-day rows. The text and the email link start
  with the overview.
- [x] **API / CLI**: `POST /api/reports/weekly/gist?member=&week=&rewrite=` (behind the cross-site guard; 502 when the
  attempt failed); `weekly-report --gist` / `--rewrite-gist`. Without them the CLI only reads the stored gist.

Verification:

```bash
pytest -q tests/test_weekly_gist.py tests/test_weekly_reports.py
docker build --target test -t dga-test . && docker run --rm dga-test
```

**Verification log (weekly gist)**
- [x] `pytest -q` gives 318 passed on Python 3.13 and 3.12.3 (13 new in `tests/test_weekly_gist.py`: the prompt
  holds only the member's own lines and no ADO data, names or emails; the key; the gist replacing the standup words
  in the page, text and CSV; stored with no second call; retry then item-by-item fallback; failure recorded and
  retried only when asked; new standups making it out of date; a failed rewrite keeping the gist; email redaction
  for an external provider; no call with nothing to summarise; the route, the cross-site guard and the CLI). Every
  scripted LLM call checks that no SQLite write transaction is open. `ruff` (E,F,W,I,B,UP,SIM) is clean.
- [x] The image builds; `docker run --rm dga-test` gives 315 passed and 3 skipped. The runtime image (read-only root,
  no capabilities) migrated a schema-v9 copy to v10; `weekly-report --gist` with Ollama unreachable recorded the
  failure (*Could not reach the ollama LLM…*) and printed the summary with the standup words and a caveat.
- [x] In Chromium (Playwright) with a stand-in Ollama returning a fixed reply: the page opened with no gist, sent one
  POST, reloaded with *The week in brief* and one line per item, and the copied rows held one row per item with the
  gist. Light and dark render without console errors. The prompt sent held only Alex's three days of lines.
- [ ] With the team's real standups and model (manual): read a few gists against the day-by-day lines; adjust the
  prompt and bump `GIST_VERSION` if the model pads or invents.

## Open assumptions (flag if wrong)

1. Roster identity is ADO `uniqueName`, lowercased, which is the email in ADO Services.
2. Teams match only when their area value equals `area_path` or is a descendant of it. Ancestor teams such as `Project` with includeChildren are not pulled in, because they would bring in unrelated members.
3. An invalid config stops startup (fail-closed) rather than running with a degraded LLM.
4. The default OOO sender is the lead's mailbox, configurable through `graph.sender_mailbox` (a shared mailbox is recommended). Transparency comes from the fixed subject prefix and the disclosure, not from the sender address.
