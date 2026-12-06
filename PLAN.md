# PLAN.md: Delivery Governance Engine

This file tracks progress phase by phase. A box is ticked only after that
phase's verification commands pass. The repository root *is* the
`delivery-governance-agent/` project.

**Status:** Plan approved ☑ · Phase 0 ☑ · Phase 1 ☑ · Phase 2 ☐ · Phase 3 ☐ · Phase 4 ☐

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
lead_governance: { leave_mode: { enabled, start_date, end_date, auto_send_outlook, acting_backup_email } }
graph:           { enabled, sender_mailbox? }                                              # defaults to lead.email
schedule:        { enabled, ado_sync_cron, circleback_ingest_cron, drift_eval_cron, notifier_cron }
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

## Phase 2: Daily Progress Delta & Deterministic Drift Engine

**Files:** `app/services/delta_engine.py` plus routes `POST /api/drift/evaluate`, `GET /api/digest/latest?format=json|md|html`, `app/templates/digest.html` and the CLI command `evaluate-drift`.

- [ ] **Deltas**, computed between Day N and the previous snapshot (N-1): state transitions, `remaining_work` deltas, items newly assigned or unassigned per member, and items that were closed or that left the area.
- [ ] **Working-day calendar**, Mon–Fri minus `thresholds.holidays`: `working_days_between(a, b)`.
- [ ] **Stall**: the item's state is in `committed_states`, and the tuple (`state`, `remaining_work`, `changed_date`) has not changed for at least `stall_days_limit` working days. The anchor is the most recent snapshot where the tuple changed. On the Day-1 baseline the anchor is `System.ChangedDate`, so long-dormant items show up immediately.
- [ ] **WIP inflation / scope creep**: a member's active count grew by at least `max_new_unplanned_items` compared with the snapshot `wip_lookback_working_days` back, and at least one item they already held is stalled or has made zero progress.
- [ ] **Deadline risk**: `target_date` is within `deadline_warning_days` working days (overdue counts and makes the severity `high`), and the state is not in `closing_states` or `closed_states`.
- [ ] **Digest**: a JSON payload (counts, alerts grouped by member, missing target dates, and per-member deltas), rendered to Markdown and HTML.

**Migration 3**
```sql
drift_alerts(id PK, snapshot_date, alert_type CHECK(alert_type IN ('stall','wip_inflation','deadline_risk',
             'focus_deviation','silent_slippage')), member_email, work_item_id NULL, severity, details_json,
             created_at, UNIQUE(snapshot_date, alert_type, member_email, work_item_id))
digests(digest_date PK, payload_json, markdown, html, created_at)
```

**Tests: `tests/test_phase2_drift.py`**: the working-day math across weekends and holidays, stall thresholds at the boundary (limit-1, limit), the ChangedDate baseline, WIP inflation with and without stalled existing work, deadline risk (overdue, inside the window, in a closing state), alert dedup on re-evaluation, and the digest endpoint in all 3 formats.

**Verification:** `pytest -q && docker compose build`

---

## Phase 3: Circleback Ingestion & Configurable LLM Reconciliation

At the start of this phase, check the Circleback payload field names against the
current Circleback API docs. The field mapping is isolated in
`circleback_client.parse_meeting()`.

**Files:** `app/clients/circleback_client.py`, `app/clients/llm_client.py`,
`app/services/reconciler.py`, routes `POST /api/ingest/circleback` and
`POST /api/webhooks/circleback`, and the CLI command `ingest-circleback`.

- [ ] **Polling** (`api_poll`): `GET https://circleback.ai/api/meetings` with `Authorization: Bearer`. It follows the RFC 8288 `Link: <…>; rel="next"` header and honours `X-RateLimit-Remaining`/`Reset` and `Retry-After` by sleeping or stopping. It filters on `meeting_name_filter` and dedupes on meeting `id`.
- [ ] **Webhook**: `X-Signature` must equal `hex(HMAC-SHA256(CIRCLEBACK_WEBHOOK_SECRET, raw_body))`, compared with `hmac.compare_digest`. A missing or bad signature gets a 401. The endpoint is disabled (404) unless `mode: webhook`.
- [ ] **Speaker → roster matching** uses the stdlib only: exact email, then the email local part, then the normalised display name, then `difflib` ratio ≥ `fuzzy_match_threshold`.
- [ ] **`llm_client.py`**: `BaseLLMClient.complete_json(system, user) -> dict` and `create_llm_client(cfg, secrets, http_client=None)`.
  - `ollama`: `POST {OLLAMA_BASE_URL}/api/chat` with `format: "json"` and `stream: false`.
  - `openai` / `openai_compatible`: `POST {base}/v1/chat/completions` with `response_format: {"type":"json_object"}`.
  - `azure_openai`: `POST {base}/openai/deployments/{deployment}/chat/completions?api-version=…` with an `api-key` header.
  - `gemini`: `POST …/v1beta/models/{model}:generateContent` with `generationConfig.responseMimeType: application/json`.
  - `anthropic`: `POST /v1/messages`, with strict JSON extraction (strip code fences, then take the first balanced `{…}`).
  - `ExternalLLMNotAllowedError` is raised both in the factory and before each request.
  - `EmailRedactor` maps emails to `MEMBER_n` in both directions and applies only to external providers.
- [ ] **Extraction contract**: the Pydantic `StandupExtraction` model is `{matched_items:[{id:int,summary:str}], unplanned_work:[str], blockers:[str], off_board_ratio: float 0..1}`. IDs that are not among the member's active items are dropped. On malformed output it retries once with a corrective prompt; after that it stores `status='failed'` and continues.
- [ ] **Focus deviation**: `off_board_ratio >= focus_drift_ratio` while the member's committed items show zero board movement.
- [ ] **Silent slippage**: the member reports progress on an item in at least `silent_slippage_standups` (2) consecutive standups while ADO shows no change in state or effort.

**Migration 4**
```sql
circleback_meetings(meeting_id PK, name, started_at, source, attendees_json, notes, transcript_json, ingested_at)
standup_reconciliations(id PK, meeting_id, member_email, snapshot_date, matched_items_json, unplanned_work_json,
                        blockers_json, off_board_ratio, llm_provider, llm_model, status, error, created_at,
                        UNIQUE(meeting_id, member_email))
```

**Tests: `tests/test_phase3_circleback_llm.py`**: Link pagination, rate-limit handling, dedup, valid, invalid and missing HMAC, fuzzy matching, (a) the Ollama path, (b) the openai, gemini, anthropic and azure adapters, (c) refusal with `allow_external_api: false` at both config and client level, (d) the outbound body containing `MEMBER_n` and no raw emails, with emails restored in the result, the malformed-JSON retry followed by graceful failure, and both cross-check alerts.

**Verification:** `pytest -q && docker compose build`

---

## Phase 4: Transparent Outlook Notifier & Scheduler

**Files:** `app/clients/graph_client.py`, `app/services/notifier.py`, the
APScheduler wiring in `app/main.py`, the dashboard buttons, and the CLI commands
`notify` and `run-daily`.

- [ ] **Graph auth**: a client-credentials token from `login.microsoftonline.com/{tenant}/oauth2/v2.0/token` (scope `https://graph.microsoft.com/.default`), or a delegated `GRAPH_ACCESS_TOKEN`. The mailbox path is `/me` for a delegated token and `/users/{sender_mailbox}` for app-only auth.
- [ ] `create_draft()` calls `POST …/messages`. `send_mail()` calls `POST …/sendMail` and requires a `SendPermit`, which only the notifier's dual-lock check can construct. The client also re-checks the locks itself.
- [ ] **Modes**:
  - Calibration (leave mode disabled): save the Lead Digest only, and never email members.
  - Leave mode with auto-send off, or with today outside the window: create Drafts. Without Graph credentials, write a `dry_run` row to `notification_audit`.
  - Leave mode with auto-send on and today inside `[start, end]`: send the check-in to the flagged member and CC `acting_backup_email`.
- [ ] **Message**: the subject is the constant prefix `[Automated Delivery Check-in | Lead OOO]`. The body opens with the automated-message disclosure and the name of the acting backup, and lists the factual alert items. It never uses first-person wording as the lead.
- [ ] **Cooldown**: no member gets a second send within `cooldown_hours_per_member` (default 48h), based on the `notification_audit` timestamps. Drafts have their own cooldown so they don't pile up.
- [ ] **Scheduler**: when `schedule.enabled`, `BackgroundScheduler` runs one CronTrigger per job in `lead.timezone`. The dashboard gets the buttons Sync ADO, Ingest Circleback, Evaluate Drift and Run Notifier (Dry-Run), plus a notification audit table.

**Migration 5**
```sql
notification_audit(id PK, created_at, notification_type, mode, recipient_email, cc_email, subject, body,
                   graph_message_id, status CHECK(status IN ('saved','dry_run','drafted','sent','blocked',
                   'skipped_cooldown','failed')), reason, alert_ids_json)
```

**Tests: `tests/test_phase4_outlook_guards.py`**: a matrix over enabled, auto_send and in/out of window, asserting that `/sendMail` is called only when all three locks hold (respx route call counts). Also: calibration mode never emails members; every check-in has the prefix, the disclosure and the CC; the cooldown at the 47h and 49h boundaries; dry-run without credentials; token acquisition; `send_mail` without a permit raises; and the scheduler registers jobs only when enabled.

**Verification**
```bash
pytest -q
docker compose up --build -d && curl -fsS http://127.0.0.1:8080/health
curl -fsS -X POST http://127.0.0.1:8080/api/notify/run?dry_run=true && docker compose down
```

---

## Open assumptions (flag if wrong)

1. Roster identity is ADO `uniqueName`, lowercased, which is the email in ADO Services.
2. Teams match only when their area value equals `area_path` or is a descendant of it. Ancestor teams such as `Project` with includeChildren are not pulled in, because they would bring in unrelated members.
3. An invalid config stops startup (fail-closed) rather than running with a degraded LLM.
4. The default OOO sender is the lead's mailbox, configurable through `graph.sender_mailbox` (a shared mailbox is recommended). Transparency comes from the fixed subject prefix and the disclosure, not from the sender address.
