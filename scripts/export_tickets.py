#!/usr/bin/env python3
"""Read-only export of Helpdesk tickets from production to a local JSON snapshot.

Always connects with OdooJSON2Client(read_only=True), never writes to production,
never sends emails, and redacts email addresses inside text by default.

Example:
  set -a && source .env.prod-ingest && set +a
  python3 scripts/export_tickets.py \
    --team-id 18,19 --date-from 2026-01-01 --date-to 2026-12-31 \
    --stages Closed --max-tickets 50 --output data/prod_tickets.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.odoo_client import OdooJSON2Client
from app.ticket_transfer import export_tickets_from_odoo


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
    parser = argparse.ArgumentParser(description="Read-only export of Odoo Helpdesk tickets to JSON")
    parser.add_argument("--team-id", type=str, default=None, help="Comma-separated helpdesk team IDs")
    parser.add_argument("--date-from", type=str, default=None, help="Start date YYYY-MM-DD (or 'YYYY-MM-DD HH:MM:SS')")
    parser.add_argument("--date-to", type=str, default=None, help="End date YYYY-MM-DD (or 'YYYY-MM-DD HH:MM:SS')")
    parser.add_argument(
        "--date-field",
        choices=["create_date", "write_date"],
        default="create_date",
        help="Date field used for --date-from / --date-to (default: create_date)",
    )
    parser.add_argument("--stages", type=str, default=None, help="Comma-separated stage names (e.g. Closed). Omit for all stages.")
    parser.add_argument("--ticket-ids", type=str, default=None, help="Comma-separated specific ticket IDs")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--max-tickets", type=int, default=200)
    parser.add_argument("--no-messages", action="store_true", help="Skip exporting chatter messages")
    parser.add_argument("--keep-emails-in-text", action="store_true", help="Do not redact email addresses inside text bodies")
    parser.add_argument("--output", type=str, default="data/prod_tickets.json", help="Output JSON snapshot path")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

    odoo_url = os.getenv("INGEST_ODOO_URL", "").strip().rstrip("/")
    odoo_db = os.getenv("INGEST_ODOO_DB", "").strip()
    odoo_api_key = os.getenv("INGEST_ODOO_API_KEY", "").strip()
    odoo_module_field = os.getenv("INGEST_ODOO_MODULE_FIELD", "").strip()
    if not odoo_url or not odoo_api_key:
        parser.error(
            "Set INGEST_ODOO_URL and INGEST_ODOO_API_KEY (and usually INGEST_ODOO_DB) "
            "so export explicitly targets your production source without touching .env."
        )

    logging.info("Exporting READ-ONLY from url=%s db=%s", odoo_url, odoo_db or "<default>")
    odoo = OdooJSON2Client(
        base_url=odoo_url,
        api_key=odoo_api_key,
        database=odoo_db,
        module_field=odoo_module_field,
        read_only=True,
    )
    snapshot = export_tickets_from_odoo(
        odoo=odoo,
        team_ids=_parse_int_csv(args.team_id),
        solved_stages=_parse_str_csv(args.stages),
        date_from=args.date_from,
        date_to=args.date_to,
        date_field=args.date_field,
        ticket_ids=_parse_int_csv(args.ticket_ids),
        batch_size=args.batch_size,
        max_tickets=args.max_tickets,
        include_messages=not args.no_messages,
        redact_emails_in_text=not args.keep_emails_in_text,
    )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Export complete: {snapshot['count']} ticket(s) saved to {out_path}")


if __name__ == "__main__":
    main()
