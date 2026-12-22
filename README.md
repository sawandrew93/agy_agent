# Odoo Helpdesk AI Agent

Local **Ollama (`qwen3.5:9b` + `bge-m3`)** AI triage agent for **Odoo Enterprise SaaS v19** (upgrade-ready for **v20**) backed by **Postgres + `pgvector`** and the **Odoo JSON-2 API**.

## Features
- **Unified KB (Postgres + `pgvector`)** with hybrid cosine + full-text RRF search (`simple` config for multilingual support). No Odoo Knowledge sync required.
- **Historical ticket ingestion** — converts old solved Odoo tickets into clean, redacted, deduplicated KB cards.
- **Module-first deterministic routing** — assigns `module1 -> team/user` from `config/module_routing.yaml` first; falls back to 2-stage historical similarity + `qwen3.5:9b` shortlist **only** when module info is missing or ambiguous.
- **Internal log notes only** — always posts with `subtype_xmlid="mail.mt_note"`, never emailing customers.
- **Self-improvement gap loop** — compares initial AI note/routing vs. final human reply/owner on ticket close (`NO_GAP`, `KB_MISSING`, `KB_OUTDATED`, `ROUTING_FIX`).
- **Google Chat ready (Phase 4)** — Card v2 approval payloads and `@Agent` mention commands.

## Quickstart

### 1. Pull Ollama Models
```bash
ollama pull qwen3.5:9b
ollama pull bge-m3
```

### 2. Configure Environment
```bash
cp .env.example .env
# Edit .env with your Odoo URL, DB name, dedicated AI user's API key, and webhook secret.
```

### 3. Inspect Odoo Fields, Teams & Users
Find the exact technical field name for "module" under Ticket Information and real team/user IDs:
```bash
set -a && source .env && set +a
python3 scripts/inspect_odoo_fields.py
```
Set `ODOO_MODULE_FIELD=<field_name>` in `.env` and update `config/module_routing.yaml`.

### 4. Start Postgres + API
```bash
docker compose up -d --build
curl http://localhost:8000/health
```

### 5. Ingest Historical Solved Tickets (Phase 1)
```bash
docker compose exec api python3 scripts/ingest_tickets.py --max-tickets 200 --batch-size 25
```

### 6. Polling Mode (Default — No Odoo Webhook / Admin Setup Needed)
`docker compose up -d --build` automatically starts the **`poller`** service (`scripts/poll_worker.py`) using only your dedicated AI user's API key:
- Polls newly created tickets (`id > last_ticket_id`) every `POLL_INTERVAL_SECONDS` (default `30s`) and runs triage.
- Polls recently solved/closed tickets every `POLL_SOLVED_INTERVAL_SECONDS` (default `300s`) for KB/routing gap evaluation.
- On the **first run**, it anchors to the current latest ticket ID and timestamp so old backlog tickets are **not** triaged unexpectedly.
- Run a single cycle manually anytime:
  ```bash
  docker compose exec poller python3 scripts/poll_worker.py --once
  ```

*(Optional)* If you ever get admin rights later and want instant webhooks instead of polling, set `POLL_ENABLED=false` and point Odoo Automation Rules (`Send Webhook Notification`, header `X-Webhook-Secret`) to `/webhooks/odoo/ticket-created` and `/webhooks/odoo/ticket-solved`.

### 7. Safe Rollout Flags (`.env`)
1. `TRIAGE_DRY_RUN=true` — computes route + note and stores in `triage_runs`, no writes to Odoo.
2. `TRIAGE_DRY_RUN=false`, `AUTO_ASSIGN_TEAM=false`, `AUTO_ASSIGN_USER=false` — posts internal `mail.mt_note` only.
3. `AUTO_ASSIGN_TEAM=true`, `AUTO_ASSIGN_USER=false` — assigns team + posts note.
4. `AUTO_ASSIGN_TEAM=true`, `AUTO_ASSIGN_USER=true` — full routing + internal note.

## Running Unit Tests
```bash
python3 -m unittest discover -s tests -v
```
