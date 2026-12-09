# Delivery Governance Engine

A self-hosted, config-driven tool for an engineering lead. It does four things:

- tracks a team's Azure DevOps (ADO) work every day;
- reconciles Circleback standup notes with the board through an LLM you choose;
- flags stalls, deadline risk per delivery stage (Dev, QA automation, QA sign-off), scope creep and focus drift
  with plain, deterministic rules;
- while the lead is out of office, and only then, sends transparent, clearly automated Outlook check-ins to the
  people concerned, with the acting backup in CC.

It also turns a week of standup notes into a per-person **weekly summary** that the member can check and copy
into the activity tracker their people manager reads.

It runs as one Docker container (FastAPI, SQLite and an in-process scheduler) and serves a dashboard on
`http://127.0.0.1:8080`.

```
 Capturer                         Validator                              Notifier
 ─────────────────────────────    ───────────────────────────────────    ──────────────────────────────────
 ADO area path → teams, roster,   Daily snapshot diff, stall, WIP        Lead digest (always, never emailed)
 active work items (read-only)    inflation, deadline risk (pure         Member check-ins: dry run → Outlook
 Circleback standups (optional)   Python). LLM only extracts JSON        draft → send, only when all three
                                  from standup notes.                    leave-mode locks hold
```

## Contents

- [Safety guarantees](#safety-guarantees)
- [Quick start (Docker)](#quick-start-docker)
- [Running it day to day](#running-it-day-to-day)
- [Configuration reference](#configuration-reference)
- [Secrets (`.env`)](#secrets-env)
- [Connecting the services](#connecting-the-services): ADO, Circleback, LLM, Outlook
- [The notifier: modes, locks and check-ins](#the-notifier-modes-locks-and-check-ins)
- [Scheduler](#scheduler)
- [Milestone dates from a sheet](#milestone-dates-from-a-sheet)
- [Weekly summaries for the activity tracker](#weekly-summaries-for-the-activity-tracker)
- [Dashboard](#dashboard)
- [CLI reference](#cli-reference)
- [HTTP API reference](#http-api-reference)
- [Corporate proxies and TLS inspection](#corporate-proxies-and-tls-inspection)
- [Data and privacy](#data-and-privacy)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Safety guarantees

These rules are enforced in code and covered by tests. Configuration cannot turn them off.

| Guarantee | How |
|---|---|
| Secrets only in `.env` / the environment | Never read from YAML, never copied into the image (`.dockerignore`), never logged or shown on the dashboard. |
| No static roster | The team comes from ADO: members of the teams whose area matches `ado.area_path`, plus assignees of active items under it, minus `ado.exclude_emails`. Sprint Capacity APIs are never called. |
| Read-only ADO | The PAT needs only **Work Items (Read)** and **Project and Team (Read)**. The client refuses every write call. |
| Local LLM by default | Any provider other than `ollama` is refused at startup and again before each call, unless `llm.allow_external_api: true`. With `llm.redact_emails: true`, emails become `MEMBER_n` tokens before an external call. |
| Email is dry run or draft by default | `sendMail` is only reachable when `leave_mode.enabled`, `leave_mode.auto_send_outlook` **and** "today (lead time zone) is inside `[start_date, end_date]`" all hold. The notifier checks this to get a one-off send permit, and the Graph client checks it again before every send. |
| Check-ins are always transparent | Fixed subject prefix `[Automated Delivery Check-in | Lead OOO]` (a code constant), an "automated message" disclosure, the acting backup always in CC, no first-person wording, a per-member cooldown. |
| Deterministic first | Stalls, WIP inflation, deadline proximity and snapshot diffs are plain Python. The LLM only turns standup notes into validated JSON (each meeting's extraction, and the weekly gist written from a member's own extracted lines); a bad answer is retried once, then recorded as failed. |
| Local dashboard | Published on `127.0.0.1` only. State-changing routes refuse cross-site browser requests. |

## Quick start (Docker)

Prerequisites: Docker with Compose v2, and an Azure DevOps PAT with the two read scopes above.

```bash
git clone <this repository> && cd lead-in-charge
cp .env.example .env                 # then put ADO_PAT=... in .env
```

1. Edit `config/lead-config.yaml`: at least `lead.email`, `lead.timezone`, `ado.organization`, `ado.project`
   and `ado.area_path`. The file never contains secrets or team members.
2. Make sure `./data` is writable by the container user. The container runs as uid/gid 1000. If `id -u` /
   `id -g` print something else on your host, set `APP_UID` and `APP_GID` in `.env`.
3. Start it:

   ```bash
   docker compose up --build -d
   ```

4. Check it:

   ```bash
   curl -fsS http://127.0.0.1:8080/health
   ```

   ```bash
   docker compose exec governance-agent python -m app.cli check-config
   ```

5. Open <http://127.0.0.1:8080> and press **Sync ADO**.

`check-config` prints the effective setup: ADO scope, LLM provider, Circleback, leave mode, notifier mode (and why
sending is blocked), Outlook readiness and the schedule. It exits 1 on any guardrail violation. An invalid config
also stops the app from starting (fail closed).

To also run Ollama in a container:

```bash
docker compose --profile bundled-ollama up --build -d
```

```bash
docker compose exec ollama ollama pull mistral-nemo
```

Then set `OLLAMA_BASE_URL=http://ollama:11434` in `.env` and restart.

### Without Docker

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m app.cli check-config
uvicorn app.main:app --host 127.0.0.1 --port 8080 --workers 1
```

Locally the defaults are `CONFIG_PATH=config/lead-config.yaml`, `DB_PATH=data/pulse_history.db` and extra CA
certificates from `./certs`. Set `OLLAMA_BASE_URL=http://localhost:11434` for a host Ollama. Always run a single
worker: the scheduler runs inside the process.

## Running it day to day

The daily pipeline runs in this order. Each step can be run by hand, from the dashboard, from the CLI or from the
built-in scheduler:

| Step | Dashboard | CLI | What it does |
|---|---|---|---|
| 1. Sync ADO | **Sync ADO** (also runs step 3) | `sync-ado` | Discovers teams and roster, stores today's snapshot of active items. Re-running on the same day replaces that day's snapshot. |
| 2. Ingest standups | **Ingest standups** (if Circleback is enabled) | `ingest-circleback` | Fetches standups and reconciles each attendee's notes with their own active items through the LLM. |
| 3. Evaluate drift | **Evaluate drift** | `evaluate-drift` | Computes deltas and alerts for the latest snapshot and writes the Lead Digest. |
| 4. Notifier | **Notifier dry run** (preview only) | `notify` | Saves the digest to the audit and handles member check-ins according to the current [mode](#the-notifier-modes-locks-and-check-ins). |

`python -m app.cli run-daily` runs all four in order. It skips standups while Circleback is disabled and skips the
notifier if drift evaluation failed. Either enable the [scheduler](#scheduler), or call `run-daily` from your own
cron.

The first sync is a baseline. Day-over-day deltas and WIP inflation need at least two snapshots. Stalls use ADO's
own last-change date, so long-dormant items are flagged on day one.

## Configuration reference

Everything lives in `config/lead-config.yaml`, which is mounted read-only. Unknown keys are rejected, so a typo
fails at startup instead of being ignored. The shipped file is commented and works with a local Ollama.

### `lead`

| Key | Default | Meaning |
|---|---|---|
| `display_name` | `Delivery Lead` | Shown on the dashboard and in check-ins ("{name} is out of office…"). |
| `email` | required | The lead's address. The default Outlook sender mailbox; the lead never receives member check-ins. |
| `timezone` | `UTC` | IANA zone. Decides the snapshot date, working days, the leave window and the scheduler. |
| `date_order` | `DMY` | How to read a date like `03/04/2026` in an uploaded [milestone dates sheet](#milestone-dates-from-a-sheet) when nothing in the file settles it: `DMY` (3 April) or `MDY` (4 March). |

### `ado`

| Key | Default | Meaning |
|---|---|---|
| `organization`, `project` | required | `https://dev.azure.com/<organization>/<project>` |
| `area_path` | required | e.g. `Project\Team`. Forward slashes are accepted. Teams match when one of their area values equals it (or sits under it, with `include_sub_areas`). |
| `include_sub_areas` | `true` | WIQL `UNDER` instead of `=`, and teams mapped to child areas. |
| `exclude_emails` | `[]` | Exact or glob, case-insensitive (`*-bot@example.com`). Never in the roster, never alerted, never emailed. For people who moved to another team or left, use [Active team members](#active-members-and-stages-on-the-overview) on the dashboard instead. |
| `closed_states` | `Closed, Done, Removed` | Items in these states are not "active". |
| `work_item_types` | `[]` (all) | e.g. `["User Story", "Task", "Bug"]`. |
| `target_date_fields` | `TargetDate, DueDate, FinishDate` (`Microsoft.VSTS.Scheduling.*`) | Ordered fallback; the first non-empty field is the item's target date, used as its **QA sign-off** date; otherwise it shows as MISSING. Custom fields work too. A QA sign-off date from the [milestone dates sheet](#milestone-dates-from-a-sheet) takes precedence. |
| `role_inference` | see YAML | Activity and work-item-type lists used to label each member Dev, QA or Member (majority vote over their active items). |
| `committed_states` | `Active, Committed, In Progress, Doing` | States in which an idle item counts as stalled. |
| `closing_states` | `Resolved` | Shown as *Closing* in the team workload chart. |
| `stage_states` | `qa_automation: [Resolved]`, the others empty | Which delivery stage each ADO state puts an item in: lists under `dev`, `qa_automation`, `qa_signoff` and `signed_off`, case-insensitive, each state under one stage. Any state not listed is Dev. The dashboard can change a state's stage without editing the file. See [stages](#stages-come-from-the-ado-state). The older `milestone_states` (`dev_complete`, `qa_automation`, `qa_signoff`: the states that show a milestone is reached) is still read; set one or the other. |
| `api_version` | `7.1` | ADO REST API version. |
| `base_url` | `https://dev.azure.com` | Change only for a different ADO host. |

### `llm`

Used only to extract structured JSON from standup notes.

| Key | Default | Meaning |
|---|---|---|
| `provider` | `ollama` | `ollama`, `openai`, `azure_openai`, `gemini`, `anthropic` or `openai_compatible`. |
| `model` | `mistral-nemo` | Model (or Azure deployment model) name. |
| `allow_external_api` | `false` | Must be `true` for any provider other than `ollama`, or the app refuses to start. |
| `redact_emails` | `true` | Replace emails with `MEMBER_n` before external calls; mapped back locally. |
| `base_url` | provider default | Required for `openai_compatible` and `azure_openai`. Ollama's URL comes from `OLLAMA_BASE_URL`. |
| `azure` | none | `{deployment, api_version}`; `deployment` is required for `azure_openai`. |
| `temperature` | `0` | 0 to 2. |
| `timeout_seconds` | `120` | Per request. |
| `max_output_tokens` | `1024` | Per request. |

The shipped YAML has a commented example block for each online provider.

### `circleback`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turns standup ingestion on. |
| `mode` | `api_poll` | `api_poll` (the engine fetches meetings) or `webhook` (Circleback posts to the engine). |
| `meeting_name_filter` | `standup` | Case-insensitive substring of the meeting name; `""` means all meetings. |
| `lookback_days` | `2` | 1 to 30. |
| `fuzzy_match_threshold` | `0.85` | Speaker or attendee to roster matching: email first, then name similarity. |

### `thresholds`

Working days are Monday to Friday minus `holidays`.

| Key | Default | Rule |
|---|---|---|
| `stall_days_limit` | `3` | **Stall**: an item in a committed state with no ADO change for this many working days. High severity at twice the limit. |
| `max_new_unplanned_items` | `2` | **WIP inflation**: a member's active count grew by at least this much since the baseline, while an item they already held is stalled or unchanged. |
| `wip_lookback_working_days` | `5` | The WIP baseline is the snapshot this many working days back. |
| `deadline_warning_days` | `2` | **Deadline risk**: a milestone the item has not reached (Dev complete, QA automation or QA sign-off) is due within this many working days (medium) or has passed (high). The alert names the stage the item is drifting in. |
| `focus_drift_ratio` | `0.5` | **Focus deviation** (standups): the share of standup talk that is off the board, while the board shows no movement. |
| `silent_slippage_standups` | `2` | **Silent slippage** (standups): progress reported on an item in this many consecutive standups while ADO shows no change. |
| `cooldown_hours_per_member` | `48` | Minimum time between two **sent** check-ins to the same member. |
| `holidays` | `[]` | `["2026-12-25", "2027-01-01"]` |

### `lead_governance.leave_mode`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | **Lock 1.** Off means calibration mode: members are never emailed. |
| `start_date`, `end_date` | `null` | Inclusive dates in the lead's time zone. Required when enabled. **Lock 3** is "today is inside this window". |
| `auto_send_outlook` | `false` | **Lock 2.** Off means Outlook drafts only. Requires `enabled`. |
| `acting_backup_email` | `null` | Always CC'd on check-ins and named in the body. Required when enabled. |

### `lead_governance.notifier`

| Key | Default | Meaning |
|---|---|---|
| `alert_types` | all five | Which alerts produce check-ins: `stall`, `deadline_risk`, `wip_inflation`, `focus_deviation`, `silent_slippage`. |
| `min_severity` | `medium` | `low`, `medium` or `high`. Lower-severity alerts stay on the dashboard only. |
| `max_items_per_message` | `10` | 1 to 50; the rest are summarised as "… and N more items on the board". |
| `draft_cooldown_hours` | `24` | No second **draft** for the same member within this time. |
| `max_snapshot_age_days` | `1` | 0 to 7. Drafts and sends are blocked when the latest ADO snapshot is older than this. |
| `calibration_previews` | `true` | In calibration mode, record dry-run previews of what each check-in would say. |
| `reply_to_backup` | `true` | Replies go to the acting backup. |
| `cc_lead` | `false` | Also CC `lead.email` (the backup is always CC'd). |
| `include_work_item_links` | `true` | Add the ADO link under each item. |

The subject prefix and the disclosure sentence are not configurable. A `subject_prefix` key is rejected.

### `graph`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Off, or no credentials in `.env`: every check-in is a dry run. |
| `sender_mailbox` | `lead.email` | Mailbox that holds the drafts and sends (app-only auth). A shared mailbox is recommended. A delegated token always uses its own mailbox (`/me`). |
| `save_to_sent_items` | `true` | Keep a copy of sent check-ins in Sent Items. |
| `authority` | `https://login.microsoftonline.com` | Change for national clouds (e.g. `https://login.microsoftonline.us`). Must be https. |
| `base_url` | `https://graph.microsoft.com/v1.0` | Change for national clouds (e.g. `https://graph.microsoft.us/v1.0`). Must be https. |

### `schedule`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Start the in-process scheduler. |
| `ado_sync_cron` | `30 8 * * mon-fri` | 5-field cron in `lead.timezone`. |
| `circleback_ingest_cron` | `40 8 * * mon-fri` | Skipped while `circleback.enabled` is false. |
| `drift_eval_cron` | `50 8 * * mon-fri` | |
| `notifier_cron` | `0 9 * * mon-fri` | |

Set any cron to `null` to leave that job out. The day-of-week field must use names (`mon-fri`): APScheduler numbers
weekdays from Monday = 0, so a standard `1-5` would silently run Tuesday to Saturday, and numbers are rejected.

## Secrets (`.env`)

Copy `.env.example` to `.env`. Blank values count as not set. Whitespace and Windows line endings are trimmed.

| Variable | Needed for |
|---|---|
| `ADO_PAT` | Every ADO sync. Scopes: Work Items (Read), Project and Team (Read). |
| `CIRCLEBACK_API_KEY` | `circleback.mode: api_poll` (`cb_…`). |
| `CIRCLEBACK_WEBHOOK_SECRET` | `circleback.mode: webhook` (signing secret). |
| `OLLAMA_BASE_URL` | Ollama; default `http://host.docker.internal:11434`. |
| `LLM_API_KEY` | Any online provider; wins over the provider-specific keys below. |
| `OPENAI_API_KEY`, `AZURE_OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY` | Provider-specific fallbacks. |
| `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET` | Outlook, app-only (recommended). |
| `GRAPH_ACCESS_TOKEN` | Outlook, delegated token (testing; expires in about an hour). Overrides the three above. |
| `APP_PORT`, `LOG_LEVEL`, `APP_UID`, `APP_GID` | Runtime: host port (default 8080), log level, container user ids. |
| `CONFIG_PATH`, `DB_PATH`, `EXTRA_CA_CERTS` | Local (non-Docker) runs only; Compose sets them for the container. |

## Connecting the services

### Azure DevOps

Create a PAT (User settings, Personal access tokens) with **Work Items: Read** and **Project and Team: Read**, and
nothing else. Put it in `ADO_PAT`. The engine:

- lists the project's teams and keeps those whose team field values match `ado.area_path`;
- reads their members (groups are skipped) and queries active items with WIQL;
- merges team members with assignees, drops `exclude_emails`, and infers Dev or QA from activities and item types.

It never calls Sprint Capacity APIs or any write endpoint.

### Circleback (optional)

Set `circleback.enabled: true`, then pick a mode:

- **`api_poll`**: put an API key in `CIRCLEBACK_API_KEY`. The engine reads `GET https://circleback.ai/api/meetings`
  and each meeting's transcript when one exists. Circleback lists only meetings recorded by the key's owner, so
  use the key of the person whose Circleback records the standup.
- **`webhook`**: create a Circleback automation that posts to `/api/webhooks/circleback`, and put its signing
  secret in `CIRCLEBACK_WEBHOOK_SECRET`. Every request's `X-Signature` (HMAC-SHA256 of the raw body) is checked
  before anything is parsed; unsigned or badly signed requests get 401. The dashboard stays on `127.0.0.1`, so
  publish **only that one path** through your reverse proxy or tunnel, never the whole dashboard. The route returns
  404 unless webhook mode is on.

You can also import exported meeting JSON offline:

```bash
python -m app.cli ingest-circleback --file standup.json
```

Each attendee is matched to the ADO roster (email first, then name). Only that member's own active items go into
their prompt, and the meeting text is passed as data, not as instructions. The LLM returns matched items,
unplanned work, blockers and an off-board ratio. These drive the `focus_deviation` and `silent_slippage` alerts,
the **Standups** tab and the weekly summaries.

#### Only items the standup talks about

A model that is shown a member's item list tends to hand the whole list back as "matched", often with summaries
like "No update". So every matched item is checked against the meeting before it is stored, in plain Python:

- its summary must not say the item did not come up ("Not mentioned", "No update provided", "N/A");
- the meeting text (notes, action items and transcript) must refer to it, by id (`#1234`, `story 1234`, or a bare
  number of four digits or more) or by at least one **distinctive word of its title**. Common words ("the",
  "implement", "story", "test", "user", ...) do not count, nor does a word that is in more than half of the
  member's titles (an epic or area prefix such as "Checkout" or "Automation"). Plurals and -ing/-ed forms match,
  and so does a shorter form of four letters or more ("auth" for "authentication").

An item that fails is left out and listed on the **Standups** tab as *Left out, not talked about*. If notes
usually describe work in words that share nothing with the ADO titles, say the id in the standup (or keep titles
descriptive); otherwise the item is left out rather than guessed. Extractions stored by an earlier version are
checked the same way when the app starts and before each ingest, without calling the LLM.

#### Where updates come from

A model asked to summarise an item often just repeats its title ("Payment retry for declined cards"), which says
nothing about the week. So the update shown for an item is taken from **what was said in the meeting**, again in
plain Python:

- the line (or sentence) that refers to the item, together with the sentences right after it until another item or
  another person comes up. "Finished the payment retry unit tests; PR #4411 is in review." stays whole;
- when the notes are split by person (a `### Name` heading, or a `Name:` at the start of a line or sentence) and
  the member has lines of their own, **only the member's lines** count. Another person's line that names the item
  ("Blair: tested Alex's retry flow") is not the member's update, and an item only someone else talked about is left
  out of the member's extraction. Notes not split by person count as a whole, as before;
- the line that names the item most clearly wins: by id first, then by the most title words, then the earliest;
- a `Name:` or `#1234:` at the start is dropped for display; a topic such as "Refund export:" is kept, since it
  names the item.

When the notes only name the item (a bare title on a line), the model's summary is used instead, but only if it
says more than the title. Otherwise the update is left blank rather than repeating the title.

### LLM

The default is a local Ollama, so standup notes never leave your machine. To use an online provider, replace the
`llm` block with one of the commented examples in the YAML, set `allow_external_api: true` and put the key in
`.env`. Keep `redact_emails: true` unless you have a reason not to.

### Outlook (Microsoft Graph, optional)

The notifier works without Outlook: it records dry-run previews you can read on the **Notifications** tab. To
create drafts, and later send, register an app in Microsoft Entra ID:

1. **App registrations, New registration.** Single tenant is enough. Note the tenant id and the client id.
2. **Certificates & secrets.** Create a client secret.
3. **API permissions, Microsoft Graph, Application permissions.** Add `Mail.ReadWrite` (drafts). Add `Mail.Send`
   only if you will ever turn on `auto_send_outlook`. Grant admin consent.
4. **Limit the app to the sender mailbox.** Application mail permissions otherwise cover every mailbox in the
   tenant. In Exchange Online PowerShell:

   ```powershell
   New-ApplicationAccessPolicy -AppId <client-id> -PolicyScopeGroupId checkins-senders@example.com `
     -AccessRight RestrictAccess -Description "Delivery Governance Engine"
   Test-ApplicationAccessPolicy -Identity checkins@example.com -AppId <client-id>
   ```

   The group is a mail-enabled security group that contains only the sender mailbox. Exchange Online RBAC for
   Applications works too.
5. Put `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID` and `GRAPH_CLIENT_SECRET` in `.env`, then set `graph.enabled: true`
   and `graph.sender_mailbox` (a shared mailbox such as `checkins@example.com` is recommended) in the YAML.
6. Check it with `python -m app.cli check-config`. The `Outlook:` line says `ready (app, mailbox …)` or why it is
   in dry-run only.

For a quick test you can instead put a delegated token with `Mail.ReadWrite` (and `Mail.Send`) in
`GRAPH_ACCESS_TOKEN`. Drafts and sends then use that user's own mailbox, and the token expires after about an
hour.

Each check-in is plain text and carries the header `X-Delivery-Governance: automated-check-in`, so mail rules can
recognise it.

## The notifier: modes, locks and check-ins

The mode is decided on every run, in the lead's time zone. The **Notifications** tab and `check-config` both show
the current mode and the state of each lock.

| Mode | When | Member check-ins |
|---|---|---|
| `calibration` | `leave_mode.enabled: false` | Never emailed. With `calibration_previews`, recorded as dry-run previews. |
| `leave_draft` | enabled, but `auto_send_outlook: false` or today is outside the window | Saved as **Outlook drafts** in the sender mailbox. Nothing is sent. |
| `leave_send` | enabled **and** `auto_send_outlook` **and** today inside `[start_date, end_date]` | **Sent**, with the acting backup in CC. |

In every mode, the first run that is not a dry run records the snapshot's Lead Digest in the audit as `saved`. It
is never emailed, and it stays available at `/api/digest/latest`.

How a run decides:

- **Dry run.** Without Graph credentials, with `graph.enabled: false`, or when you ask for a dry run (`notify
  --dry-run`, the dashboard button), nothing leaves the process. Each check-in is recorded as `dry_run`.
- **Who gets one.** Each assigned member with at least one alert that passes `alert_types` and `min_severity` gets
  one check-in listing all those alerts. Unassigned items, excluded identities and the lead are skipped.
- **Fresh data only.** The notifier works from the latest *evaluated* snapshot. It refuses to run (409) if that
  snapshot was never evaluated or was re-synced afterwards; run **Evaluate drift** first. Drafts and sends are
  `blocked` when the snapshot is older than `max_snapshot_age_days`.
- **Cooldowns.** When sending, a member who was sent a check-in within `thresholds.cooldown_hours_per_member`
  (48h) is skipped with `skipped_cooldown`. When drafting, the same applies to a draft made within
  `notifier.draft_cooldown_hours` (24h), so drafts do not pile up.
- **Failures.** If Graph rejects the credentials, the remaining check-ins of that run are not attempted. Any other
  Graph error fails only that one check-in.

Every decision is written to the `notification_audit` table with its mode, recipient, CC, subject, full body,
status and reason: `saved`, `dry_run`, `drafted`, `sent`, `skipped_cooldown`, `blocked` or `failed`.

### What a check-in looks like

```
Subject: [Automated Delivery Check-in | Lead OOO] 2 items to review (2026-12-07)
To:      alex@example.com
Cc:      acting.backup@example.com
Reply-To: acting.backup@example.com

Hello Alex,

This is an automated message from the Delivery Governance Engine. Delivery Lead is out of office from
2026-12-07 to 2026-12-18. acting.backup@example.com is the acting backup and is copied on this message.

It was generated from Azure DevOps by fixed rules, without human review, so it can be out of date. It is not an
assessment of anyone's work.

What the board shows as of 2026-12-07:

1. #102 Payment retry
   Deadline risk (Medium): At risk in Dev: QA sign-off is due 2026-12-08, in 1 working day; still Active
   https://dev.azure.com/your-ado-org/YourProject/_workitems/edit/102
2. #101 Checkout flow
   Stall (Medium): No ADO activity for 4 working days (last change 2026-12-01); still Active, 4h remaining
   https://dev.azure.com/your-ado-org/YourProject/_workitems/edit/101

If the board is already up to date, nothing else is needed: updating the work items in Azure DevOps is enough.
For blockers or questions, please contact acting.backup@example.com (replies to this message go to them).

Delivery Governance Engine (automated check-in)
```

### A safe way to go live

1. **Calibrate** with leave mode off for a week or two. Read the digest and the dry-run previews, and tune
   `thresholds`, `notifier.alert_types` and `min_severity` until the alerts are ones you would raise yourself.
2. Before you leave, set `leave_mode.enabled: true`, the dates and `acting_backup_email`, keep
   `auto_send_outlook: false`, and run the notifier. Review the **drafts** in the sender mailbox.
3. Only if the drafts are right, set `auto_send_outlook: true`. Sending starts on `start_date` and stops after
   `end_date` without further changes. Restart the container after editing the YAML.

## Scheduler

With `schedule.enabled: true`, an APScheduler `BackgroundScheduler` starts with the app and runs one job per cron,
in `lead.timezone`. Each job runs at most once at a time, missed runs are coalesced, and a run up to an hour late
still happens. The **Notifications** tab lists every job with its next run time. `/health` reports whether the
scheduler is running.

Leave it off to drive the pipeline from the dashboard, or from an external scheduler such as cron:

```bash
docker compose exec -T governance-agent python -m app.cli run-daily
```

## Milestone dates from a sheet

Each work item has three planned dates, one per delivery stage: **Dev complete**, **QA automation** and **QA
sign-off**. ADO has no fields for them, so you keep them in Excel. The engine never writes to ADO (the PAT is
read-only); the dates are stored in the local database.

1. On the **Work items** tab, click **Download sheet (CSV)**. You get `target-dates-<snapshot date>.csv` with one
   row per active work item: **ID, Title, Type, State, Assigned to, Dev complete, QA automation, QA sign-off**.
   Dates already set are filled in; QA sign-off shows ADO's own target date when the sheet has none.
2. Open it in Excel and type the dates. Any usual format works: `2026-12-18`, `18-12-2026`, `12/18/2026`,
   `18-Dec-26`. Do not change the **ID** column; the other columns are only there to help you and are ignored.
3. Save it as CSV (*File > Save As > CSV UTF-8*; plain *CSV* and *Unicode Text* also work, but `.xlsx` does not),
   then choose the file next to **Upload and apply** and click it.

What an upload does:

- It is **all or nothing**. If any row has a problem (an unreadable date, a February 31st, an ID twice with
  different dates, or dates out of order, such as QA sign-off before Dev complete), nothing is saved and every
  problem is listed with its row and column.
- A date is saved for that milestone. An **empty cell** removes it. For QA sign-off, a date equal to ADO's own
  target date is not stored either, so ADO's date applies again; an empty cell cannot remove a date set in ADO.
- Only the date columns present in the file are read. A file with only a QA sign-off column, or a sheet from the
  earlier single-date version (its **Target date** column is read as QA sign-off), leaves the Dev complete and QA
  automation dates as they were. The column names are flexible: `QA Signoff`, `Date of Dev complete` and
  `QA automation date` all work.
- IDs that were never synced are skipped and reported. Items not in the file keep whatever they had.
- After a change, drift is evaluated again for the latest snapshot, so the alerts use the new dates straight away.
- Downloading and uploading a file without edits changes nothing, even after Excel has rewritten the dates in its
  own format.

Day-first or month-first: Excel saves dates in the computer's format. One date in the file with a day above 12
(`18-12-2026` or `12/18/2026`) decides the order for the whole file; a file that mixes both is refused. If no date
settles it (every date is like `03/04/2026`), `lead.date_order` decides.

### Stages come from the ADO state

An item is in **Dev** until it reaches Dev complete, then in **QA automation**, then in **QA sign-off**, then
**Signed off**. The stage comes only from the item's ADO state, never from dates or standups. Say which state is
which stage in one of two places:

- **On the dashboard** (easiest): Overview, *Workflow states and stages*. It lists every state on the board with its
  item count; pick a stage for each and click **Save stages**. Drift is evaluated again at once. See
  [Active members and stages](#active-members-and-stages-on-the-overview).
- **In the YAML**, as the starting point, with `ado.stage_states` (restart the container after editing it):

  ```yaml
  ado:
    stage_states:
      dev: ["New", "Active", "Peer Review"]            # optional: any state not listed is Dev
      qa_automation: ["Resolved", "Ready for QA", "QA Automation"]
      qa_signoff: ["Automation Done", "Ready for Sign-off"]
      signed_off: ["Signed Off"]
  ```

A stage picked on the dashboard wins over the YAML; picking the YAML's own stage again goes back to the YAML. The
default lists only `Resolved` (QA automation), so with a workflow such as *Active → Peer Review → Ready for QA → QA
Automation* every item shows as Dev until you map those states. The Overview says so when every state on the board
is in Dev. `check-config` prints the YAML's map.

The stage says which milestones are reached: an item in QA automation has reached Dev complete, one in QA sign-off
has also reached QA automation, and a signed-off item has reached all three. YAML written with the older
`milestone_states` key still works: a state listed there under a milestone puts the item in the next stage
(`dev_complete: [Resolved]` is the same as `qa_automation: [Resolved]` above).

For each item, the dates of the milestones it has not reached are checked against the snapshot date:

| Drift status | Meaning |
|---|---|
| Late | A milestone ahead of the item has passed its date (high deadline-risk alert). |
| At risk | One is due within `thresholds.deadline_warning_days` working days (medium alert). |
| On track | The dates ahead are further away. |
| No date | None of the milestones ahead has a date. |

The alert names the stage the item is in and the milestone that slipped, for example *Drifting in QA automation:
QA automation was due 2026-12-03, 2 working days ago; QA sign-off (2026-12-04) has passed too; still Ready for QA*.
The same wording goes into the digest and the check-ins. Reached milestones are never flagged, whatever their date.
Items in `closing_states` (such as Resolved) are no longer exempt: with the default states, a Resolved item is in
QA automation and its QA dates are checked.

The same is available from the CLI (`export-target-dates`, `import-target-dates`) and the API
(`/api/work-items/target-dates`).

## Weekly summaries for the activity tracker

The **Weekly reports** tab builds a draft of what one person reported in a week's standups, so they do not have
to write their activity sheet from memory. The lead generates it, sends it to the person to check, and the person
corrects it and copies it into the tracker their people manager reads.

1. Open **Weekly reports**, pick a member and a week (Monday to Sunday in the lead's time zone), and click
   **Open weekly summary**. On a Monday or Tuesday the previous week is selected by default. The **Team at a
   glance** grid shows the last four weeks for everyone; each cell opens that person's summary.
2. The summary is short:
   - one line for the week: items discussed, how many were completed, hours logged in ADO and blockers;
   - **The week in brief**: one or two sentences on the week, written by the LLM ([the gist](#the-gist-of-the-week));
   - **Work items they talked about**: only the items the standups refer to ([checked](#only-items-the-standup-talks-about)),
     completed first, one row each: **the gist of the week's updates on it** (what got done and where it stands, in
     one line, instead of the same words repeated day after day), the days it came up, and its state in ADO at the
     end of the week (resolved this week, closed or moved off the board, open, or reassigned) with the hours logged
     (the increase in *Completed Work*). Work assigned to them that they did not mention is **not** listed;
   - **Also from the standups**, only when there is something: blockers, unplanned work and follow-ups (the
     meeting's action items assigned to them);
   - folded away: **Day by day**, each standup line as it was said ([where updates come from](#where-updates-come-from)),
     with its own CSV link, and **How this was built**.
3. Share it:
   - **Copy rows for Excel** copies one row per work item for the week (Week of, Member, Work item, Title, Update,
     Category, ADO state at week end, Days mentioned), then one per blocker, unplanned job and follow-up, as
     tab-separated rows that paste straight into a sheet; the Update column is the item's gist. **Download CSV**
     gives the same rows as a file (UTF-8, opens in Excel);
   - **Copy as text** copies the short summary for an email or chat: one line per item, then blockers, unplanned
     work and follow-ups;
   - **Email to …** opens *your own* mail client with the summary addressed to the person (if it is too long for a
     link, paste it from **Copy as text**). The engine itself never sends weekly summaries;
   - **Print** gives a clean page, or a PDF through the browser.

How it is built:

- From the standup extractions already stored in `pulse_history.db`: the LLM turned each Circleback meeting into
  JSON when it was ingested. The ADO state and hours come from the stored daily snapshots, for the mentioned items
  only. The updates are the member's own lines from the stored meeting notes
  ([where updates come from](#where-updates-come-from)); the gist is written from those lines and stored.
- Summaries need Circleback (`circleback.enabled: true` and ingested standups). With it off they are empty.
- "Resolved this week" means the item moved into a closing state between the last sync before Monday and the
  last sync of the week. An item that leaves the active board is shown as "closed or moved off the board".
- A standup that the LLM could not read is counted and noted, not guessed at. The same line said twice on one
  day is listed once.
- A summary holds only that member's standup lines and action items. Excluded accounts (`ado.exclude_emails`)
  have no summary. Members who have left the team stay selectable for weeks they were in.
- Board and meeting text is escaped on the page. In copied rows and CSV, a cell that starts with `=`, `+`, `-` or
  `@` gets a leading `'` so the spreadsheet never runs it as a formula; tabs and line breaks are flattened.
- Every summary starts with a note that it was generated automatically and must be checked before use.

The same summary is available from the CLI (`weekly-report`) and the API (`/api/reports/weekly`).

### The gist of the week

Standups repeat themselves ("working on the retry policy", "still on the retry policy, PR soon", "PR raised"). The
activity tracker needs one line per item saying what got done, so the LLM writes it:

- **When**: the first time a summary page opens for a member and week with standup updates, it asks the LLM (one
  call) and reloads with the gist. The gist is stored (table `weekly_gists`) with a key of the standup lines it was
  written from, so the page, the copied rows, the CSV and the text show the same gist every time, with no further
  call. A new standup for that week makes it out of date, and the next visit writes a new one. **Rewrite** asks for
  a new wording; if that fails, the gist that was there stays.
- **What the LLM sees**: only that member's own standup updates for the week, grouped by work item, and the
  blockers and unplanned work they reported. No ADO data, no names, no emails (with an external provider and
  `llm.redact_emails`, any email in the notes is replaced before the call). It uses the provider in `llm.*`, under
  the same rules as the standup extraction.
- **Checks**: the reply must be JSON with a gist per listed item. A gist for an item that was not listed is dropped;
  one that only repeats the title, or shares no word with that item's updates, is refused. One retry with the
  reasons; then each item without a valid gist shows its latest standup update, marked *standup words*. If nothing
  valid comes back, the page says the LLM could not write the gist, keeps the standup words, and offers **Try
  again** (it does not retry on its own).
- **Without the LLM** (unreachable, or no standup update says more than the title): the summary still works, with
  the latest standup update on each line, as before.
- From the CLI: `weekly-report --gist` writes the gist first when it is missing (`--rewrite-gist` for a new one);
  without either, the CLI only reads the stored gist. `POST /api/reports/weekly/gist?member=…&week=…[&rewrite=true]`
  is what the page calls.

## Dashboard

`http://127.0.0.1:${APP_PORT}`: server-rendered, with no build step and no external assets. It works in light and
dark mode. Untrusted ADO and meeting text is always escaped.

| Tab | Shows |
|---|---|
| Overview | KPI tiles (including items late in a stage); team workload by state category; **stage drift**: items per delivery stage (Dev, QA automation, QA sign-off) that are late, at risk, on track or undated, each count linking to the items; the delivery horizon by QA sign-off date (overdue, due soon, next two weeks, later, missing); top alerts; changes since the previous snapshot; and two settings: **Active team members** and **Workflow states and stages** ([below](#active-members-and-stages-on-the-overview)). |
| Work items | The [milestone dates sheet](#milestone-dates-from-a-sheet) (download, upload); every active item with its stage, drift status and a column per milestone date (late, at risk or reached), with search, filters (state, type, assignee, stage, drift status, sign-off horizon, alerts) and sortable columns. Filters are kept in the URL. |
| Team | The discovered roster (without members marked inactive): role, source (team or assignee), per-stage counts, idle days, alerts. |
| Drift & changes | All alerts with filters, the evaluation context and thresholds, and every day-over-day change. |
| Standups | Per-member reconciliation, unplanned work, blockers and LLM status per meeting (when Circleback is enabled), with the items the LLM listed but the meeting never referred to (*Left out, not talked about*). |
| Weekly reports | Pick a member and a week to open their [weekly summary](#weekly-summaries-for-the-activity-tracker) of what they reported in standups; a four-week grid of the whole team. |
| Notifications | Current mode with the three locks, Outlook and schedule status, check-in rules, and the full audit with each message body. |

Toolbar buttons: **Sync ADO** (sync, then evaluate), **Evaluate drift**, **Ingest standups** (when enabled) and
**Notifier dry run**. There is deliberately no "send" button: real drafts and sends happen only through
`python -m app.cli notify`, `POST /api/notify/run`, or the scheduler, and always follow the mode.

### Active members and stages on the Overview

Two cards at the foot of the Overview hold settings the lead changes from time to time. Both are saved in the
database (`./data/pulse_history.db`), not in the YAML and never in ADO, and saving one evaluates drift for the
latest snapshot again so alerts and the digest follow at once.

**Active team members** lists everyone on the ADO roster (and, folded away, earlier members who are no longer on
the board) with a tick box. Untick someone who moved to another team or left, then click **Save members**. From
then on, wherever data is read:

- their work items are left out of the Overview, Work items, Team and Drift tabs, the KPIs, the digest and the
  milestone dates sheet (the Team workload card says how many are hidden);
- their alerts are not listed, so no check-in is ever drafted or sent to them;
- their standup extractions are not shown, and they are not offered on the Weekly reports tab. A summary can still
  be opened for them by email (CLI, API or a saved link); the picker marks them *(inactive)*.

Nothing is deleted: ADO snapshots, alerts and standups stay stored, and ticking them again brings it all back.
Standups they attend are still read, so nothing is missing if they come back. The roster itself still comes only
from ADO: someone new on the team appears ticked after the next sync, and someone no longer on the board drops off
by itself. Use `ado.exclude_emails` for identities that are never people on the team (build accounts, the lead).

**Workflow states and stages** lists every ADO state on the board, with its item count, the stage it puts an item
in, and where that came from (*YAML*, *Set here*, or *Not listed: Dev*). See
[stages come from the ADO state](#stages-come-from-the-ado-state).

## CLI reference

Run inside the container with `docker compose exec governance-agent python -m app.cli <command>`, or locally with
`python -m app.cli <command>`. Global options: `--config PATH`, `--db PATH`, `--version`. Exit codes: 0 ok,
1 configuration error, 2 run failure.

| Command | Purpose |
|---|---|
| `init-db` | Create or migrate `data/pulse_history.db`. |
| `backup-db [--to PATH]` | Copy the database to `data/backups/pulse_history-<UTC time>.db` (or `PATH`), readable only by its owner. Safe while the app runs; never overwrites a file. |
| `check-config` | Validate the YAML and print the effective setup, the notifier mode and Outlook readiness. |
| `check-tls [URL…]` | Diagnose HTTPS trust (default: the ADO URL). |
| `sync-ado` | One ADO discovery and snapshot. |
| `evaluate-drift [--date YYYY-MM-DD] [--markdown]` | Alerts and the Lead Digest; `--markdown` prints the digest. |
| `ingest-circleback [--file F.json]… [--force]` | Poll Circleback, or import meeting JSON files, and reconcile. `--force` re-runs finished reconciliations. |
| `notify [--dry-run]` | Run the notifier in the current mode. `--dry-run` never calls Outlook. |
| `run-daily [--dry-run]` | Sync, ingest, evaluate, notify. `--dry-run` applies to the notifier step. |
| `weekly-report --member EMAIL [--week YYYY-MM-DD] [--format text\|csv\|json] [--output PATH] [--gist\|--rewrite-gist] [--daily]` | A member's weekly summary. `--week` is any day of the week (default: this week). `--gist` has the LLM write [the gist of the week](#the-gist-of-the-week) first when none is stored for the current standups; `--rewrite-gist` always writes a new one. `--daily`: CSV with one row per standup line instead of one per item. |
| `export-target-dates [--output PATH]` | The milestone dates sheet (CSV) for the latest snapshot. |
| `import-target-dates FILE [--dry-run]` | Read an edited sheet (`-` reads standard input), then evaluate drift again. `--dry-run` shows the changes and saves nothing. Exit 2 with every problem listed if the file is refused. |

## HTTP API reference

All routes are on the dashboard's address. `POST` routes (except the webhook) refuse cross-site browser requests
with 403; `curl` and scripts are unaffected.

| Route | Purpose |
|---|---|
| `GET /health` | Status, DB schema version, LLM mode, notifier mode, scheduler state. |
| `POST /api/sync/ado` | Run a sync. 409 while one is running, 503 without `ADO_PAT`, 502 on ADO errors. |
| `GET /api/roster/latest` | Discovered teams and members, each with `active` (false when marked inactive on the dashboard). |
| `GET /api/settings/members` | Everyone who can be marked active or inactive: the roster, then earlier members, with item counts. |
| `POST /api/settings/members` | `{"changes": {"email": true\|false}}`: mark members active (true) or inactive (false), then evaluate drift again. 400 for an email that is not listed. |
| `GET /api/settings/stages` | Every ADO state on the board (or named by the YAML or the dashboard) with its stage and where it comes from. |
| `POST /api/settings/stages` | `{"stages": {"ADO state": "dev\|qa_automation\|qa_signoff\|signed_off"}}`: set the stage of states, then evaluate drift again. 400 for an unknown stage. |
| `GET /api/work-items/latest` | Active items, each with its stage, drift status and milestone checks. Query: `state`, `type`, `assignee` (email or `unassigned`), `stage` (`dev`, `qa_automation`, `qa_signoff`, `signed_off`), `drift` (`late`, `at_risk`, `on_track`, `no_date`, `done`), `horizon`, `alert`, `q`, `sort` (also `stage`), `order`. |
| `GET /api/work-items/target-dates?format=csv\|json` | The milestone dates sheet for the latest snapshot (CSV download by default; JSON adds each item's stage). 409 before the first sync. |
| `POST /api/work-items/target-dates?dry_run=` | Upload an edited sheet as the request body (CSV, at most 2 MB; `X-File-Name` is recorded). 400 lists every problem and saves nothing; 413 if too large. Returns what changed and the refreshed drift result. |
| `GET /api/sync/runs?limit=` | Recent runs of every pipeline. |
| `POST /api/drift/evaluate?snapshot_date=` | Evaluate drift (default: the latest snapshot). |
| `GET /api/drift/alerts/latest` | Alerts for the latest snapshot. |
| `GET /api/digest/latest?format=json\|md\|html` | The Lead Digest. |
| `POST /api/ingest/circleback?force=` | Poll Circleback, or re-run pending reconciliations in webhook mode. |
| `POST /api/webhooks/circleback` | Circleback webhook (webhook mode only; `X-Signature` required). |
| `GET /api/standups/recent?days=` | Recent standups and reconciliations. |
| `POST /api/notify/run?dry_run=` | Run the notifier. 409 if already running or the snapshot is not evaluated; 502 if a check-in failed. |
| `GET /api/notifications?limit=&status=&recipient=` | The notification audit, newest first. |
| `GET /api/governance` | Mode, locks, Outlook status, schedule and notifier settings. |
| `GET /api/reports/weekly?member=&week=&format=json\|csv\|text&rows=week\|daily` | A member's weekly summary, with the stored gist (no LLM call). `week` is any day of the week (default: this week). CSV `rows=week` (default) gives one row per item, `rows=daily` one per standup line. 404 for an unknown or excluded member, 400 for an invalid or future week. |
| `GET /api/reports/weekly/overview?weeks=` | Per-member totals for the last 1 to 12 weeks (default 4). |
| `POST /api/reports/weekly/gist?member=&week=&rewrite=` | Has the LLM write [the gist of the week](#the-gist-of-the-week) (one call, stored) unless one is stored for the current standups; `rewrite=true` writes a new one. Returns `state` (`ready`, `failed`, `none`), whether the LLM was called, and the error; 502 when the attempt failed. |
| `GET /reports/weekly?member=&week=` | The printable weekly summary page. |

## Corporate proxies and TLS inspection

The symptom is `CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain`. A proxy, VPN or antivirus
is re-signing HTTPS traffic.

- **At runtime:** put your organisation's root CA (PEM or DER `.pem`, `.crt` or `.cer`) in `./certs/` and restart.
  It is added to the public CAs; verification stays on. Diagnose with:

  ```bash
  docker compose exec governance-agent python -m app.cli check-tls
  ```

  Step-by-step export instructions are in [`certs/README.md`](certs/README.md).
- **During the build**, if `pip` fails, pass the CA as a build secret. It is used only for the build and never
  stored in the image:

  ```bash
  docker build --secret id=build_ca,src=/path/to/ca.pem .
  ```

The engine never disables verification. Every outbound client (ADO, Circleback, LLM, Graph) uses the same trust
store.

## Data and privacy

- All state is in one SQLite file, `./data/pulse_history.db`, and nothing in it is pruned:
  - one ADO snapshot per day (teams, roster and every active work item), replaced only by a re-sync on the same
    day;
  - every Circleback meeting with its notes, action items and transcript;
  - every LLM extraction (one row per meeting and member; a forced re-run replaces that row), with the ids of the
    items left out because the meeting never referred to them;
  - alerts, digests and the notification audit;
  - milestone dates from the sheet (one row per work item and milestone, with the file name and time of the
    upload; each upload is also listed in `/api/sync/runs`). Dates from the earlier single-date sheet were moved
    to QA sign-off when the schema migrated;
  - the Overview settings: the emails of members marked inactive (with the date), and the stage picked for each
    ADO state;
  - the gist of each member's week (the latest attempt per member and week, with the LLM used and a key of the
    standup lines it was written from).

  The schema migrates itself on startup.
- **Back up** with `backup-db`. It uses SQLite's online backup, so the copy is consistent even while the app is
  writing:

  ```bash
  docker compose exec governance-agent python -m app.cli backup-db
  ```

  The copy goes to `./data/backups/`. Keep a copy somewhere else too: `./data` is on the same disk.
- **Restore** by stopping the app and putting the backup in place:

  ```bash
  docker compose down
  ```

  ```bash
  cp data/backups/pulse_history-20261207-180000.db data/pulse_history.db && rm -f data/pulse_history.db-wal data/pulse_history.db-shm
  ```

  ```bash
  docker compose up -d
  ```
- The dashboard has no login; that is why it is bound to `127.0.0.1`. Do not publish it.
- With Ollama, nothing leaves your network except the calls to ADO, Circleback and (when enabled) Microsoft Graph.
- Team members are never configured by hand, and their names and emails never go in the YAML or the repository.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Container exits at startup with a config error | Run `check-config`; it names the key. Common causes: an online LLM without `allow_external_api: true`, leave mode enabled without dates or backup, numeric weekdays in a cron. |
| `Cannot open SQLite database` at startup | Set `APP_UID` / `APP_GID` in `.env` to your `id -u` / `id -g`, or `chown` the folder. |
| ADO 401 or 203 | The PAT is wrong, expired, or lacks the two read scopes. |
| No teams or roster found | `area_path` must match a team's area value exactly (or be its parent with `include_sub_areas`). |
| Standups are fetched but not reconciled | The **Standups** tab's Meetings table explains each meeting: name filter, lookback window, no attendee matched to the roster, or no notes. |
| A story someone did talk about is missing from their summary | The **Standups** tab shows it as *Left out, not talked about*: the notes describe it in words that share nothing with its ADO title. Mention the id in the standup, or make the title more descriptive. See [only items the standup talks about](#only-items-the-standup-talks-about). |
| Every item shows as Dev | The team's ADO states are not mapped to stages. Pick them under *Workflow states and stages* on the Overview, or list them in `ado.stage_states`. See [stages](#stages-come-from-the-ado-state). |
| Someone who left still shows on the dashboard | They still have active items under the area path in ADO. Untick them under *Active team members* on the Overview; their items are then hidden everywhere. |
| Circleback returns no meetings | The API key only lists meetings its owner recorded. Use the recorder's key, or webhook mode. |
| Notifier returns 409 "not evaluated" | Run **Evaluate drift** (or `evaluate-drift`) after the latest sync. |
| Check-ins are `blocked` | The ADO snapshot is older than `notifier.max_snapshot_age_days`; sync first. |
| `Outlook: dry run only (...)` | The reason is printed: `graph.enabled` is false, or credentials are missing. |
| Graph 403 `ErrorAccessDenied` | Admin consent is missing, or the application access policy does not include the sender mailbox. |
| Check-ins drafted but never sent | Expected unless all three locks hold. `check-config` lists the lock that blocks sending. |

## Development

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

Tests are offline: every HTTP call is mocked with `respx`, and no real secrets are needed. To run them inside the
image:

```bash
docker build --target test -t dga-test . && docker run --rm dga-test
```

Project layout:

```
app/
  main.py               FastAPI app, routes, scheduler lifecycle
  cli.py                python -m app.cli
  config.py             YAML schema and guardrail validators, secrets
  db.py                 SQLite (WAL) and ordered migrations
  clients/              ado_client, circleback_client, llm_client, graph_client, tls, _http (retries)
  services/             sync_service, delta_engine, standup_ingest, reconciler, notifier, scheduler, dashboard
  templates/            dashboard.html, digest.html
config/lead-config.yaml shipped configuration (no secrets, no roster)
certs/                  optional corporate root CAs (git-ignored)
data/                   SQLite database (git-ignored)
tests/                  one test module per phase, plus TLS
```

`PLAN.md` records each phase, its decisions and its verification. `CLAUDE.md` lists the conventions and the
guardrails that contributions must keep.
