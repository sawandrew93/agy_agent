#!/usr/bin/env python3
"""Phase 1 CLI: ingest solved Odoo tickets into the unified Postgres + pgvector KB.

Examples:
  # Preview tickets in team 18 from 2026-01-01 to 2026-12-31 (no LLM or DB writes):
  python3 scripts/ingest_tickets.py --team-id 18 --date-from 2026-01-01 --date-to 2026-12-31 --dry-run

  # Ingest specific teams and date range:
  python3 scripts/ingest_tickets.py --team-id 18,19 --date-from 2026-06-01 --max-tickets 50

  # Ingest specific ticket IDs (regardless of checkpoint):
  python3 scripts/ingest_tickets.py --ticket-ids 2,7,15
  # Ingest from production (read-only) without changing .env used by api/poller:
  INGEST_ODOO_URL=https://prod.odoo.com INGEST_ODOO_DB=prod_db INGEST_ODOO_API_KEY=... \
    python3 scripts/ingest_tickets.py --team-id 18 --date-from 2026-01-01 --date-to 2026-12-31 \
    --stages Closed --source-prefix prod --checkpoint-name prod_solved_tickets --dry-run
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings, load_routing_config
from app.ingestion import ingest_solved_tickets
from app.kb_store import KBStore
from app.odoo_client import OdooJSON2Client


def _parse_int_csv(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    values = [int(part.strip()) for part in raw.split(",") if part.strip()]
    return values or None


def _parse_str_csv(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    values = [part.strip() for part in raw.split(",") if part.strip()]
    return values or None


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest solved Odoo Helpdesk tickets into KB")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--max-tickets", type=int, default=200)
    parser.add_argument("--team-id", type=str, default=None, help="Comma-separated helpdesk team IDs (e.g. 18,19)")
    parser.add_argument("--date-from", type=str, default=None, help="Start date YYYY-MM-DD (or 'YYYY-MM-DD HH:MM:SS')")
    parser.add_argument("--date-to", type=str, default=None, help="End date YYYY-MM-DD (or 'YYYY-MM-DD HH:MM:SS')")
    parser.add_argument(
        "--date-field",
        choices=["create_date", "write_date"],
        default="create_date",
        help="Date field used for --date-from / --date-to (default: create_date)",
    )
    parser.add_argument("--ticket-ids", type=str, default=None, help="Comma-separated specific ticket IDs (e.g. 2,7,15)")
    parser.add_argument("--stages", type=str, default=None, help="Override solved stage names (comma-separated, e.g. Closed)")
    parser.add_argument("--dry-run", action="store_true", help="List matching tickets without calling LLM or writing to DB")
    parser.add_argument("--dedup-similarity", type=float, default=0.93)
    parser.add_argument("--checkpoint-name", type=str, default="odoo_solved_tickets")
    parser.add_argument(
        "--source-prefix",
        type=str,
        default="ticket",
        help="Prefix for kb_articles.external_key (use e.g. 'prod' to avoid colliding with local ticket IDs)",
    )
    parser.add_argument("--reset-checkpoint", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

    settings = Settings.from_env()
    routing = load_routing_config(settings.module_routing_file)

    # Allow pointing ingestion at a separate Odoo instance (e.g. production) via
    # INGEST_ODOO_* env vars without modifying .env used by the running api/poller.
    has_override = any(
        os.getenv(name, "").strip()
        for name in ("INGEST_ODOO_URL", "INGEST_ODOO_DB", "INGEST_ODOO_API_KEY")
    )
    if has_override:
        odoo_url = os.getenv("INGEST_ODOO_URL", "").strip().rstrip("/")
        odoo_db = os.getenv("INGEST_ODOO_DB", "").strip()
        odoo_api_key = os.getenv("INGEST_ODOO_API_KEY", "").strip()
        odoo_module_field = os.getenv("INGEST_ODOO_MODULE_FIELD", settings.odoo_module_field).strip()
        if not odoo_url or not odoo_api_key:
            parser.error(
                "When using INGEST_ODOO_* overrides, both INGEST_ODOO_URL and INGEST_ODOO_API_KEY must be set."
            )
    else:
        odoo_url = settings.odoo_url
        odoo_db = settings.odoo_db
        odoo_api_key = settings.odoo_api_key
        odoo_module_field = settings.odoo_module_field

    logging.info(
        "Connecting to Odoo source url=%s db=%s (read_only=True, source_prefix=%s)",
        odoo_url,
        odoo_db or "<default>",
        args.source_prefix,
    )
    odoo = OdooJSON2Client(
        base_url=odoo_url,
        api_key=odoo_api_key,
        database=odoo_db,
        module_field=odoo_module_field,
        read_only=True,
    )
    ollama = settings.build_llm_client()
    store = KBStore(settings.database_url)

    solved_stages = _parse_str_csv(args.stages) or settings.odoo_solved_stages
    stats = ingest_solved_tickets(
        odoo=odoo,
        ollama=ollama,
        store=store,
        routing=routing,
        solved_stages=solved_stages,
        team_ids=_parse_int_csv(args.team_id),
        date_from=args.date_from,
        date_to=args.date_to,
        date_field=args.date_field,
        ticket_ids=_parse_int_csv(args.ticket_ids),
        batch_size=args.batch_size,
        max_tickets=args.max_tickets,
        dedup_similarity=args.dedup_similarity,
        source_name=args.checkpoint_name,
        external_key_prefix=args.source_prefix,
        reset_checkpoint=args.reset_checkpoint,
        dry_run=args.dry_run,
    )
    print(f"Ingestion complete: {stats}")


if __name__ == "__main__":
    main()
