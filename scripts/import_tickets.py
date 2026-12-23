#!/usr/bin/env python3
"""Import an exported ticket JSON snapshot into the TESTING Odoo database safely.

Safety protections:
- Refuses to import if target (url, db) matches the snapshot's source (url, db).
- Checks ir.mail_server, helpdesk.stage templates, and base.automation rules first.
- Passes NO_MAIL_CONTEXT on every write call, clears partner_id/partner_email/email_cc,
  and posts all imported chatter messages strictly as internal notes (mail.mt_note).
- Tracks prod_id -> test_id in a local mapping file so re-runs skip already-imported tickets.

Example:
  set -a && source .env && set +a
  python3 scripts/import_tickets.py --input data/prod_tickets.json --dry-run
  python3 scripts/import_tickets.py --input data/prod_tickets.json --target-team-id 1
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.odoo_client import OdooJSON2Client
from app.ticket_transfer import import_tickets_to_odoo


def main() -> None:
    parser = argparse.ArgumentParser(description="Import exported Helpdesk tickets into a TESTING Odoo DB")
    parser.add_argument("--input", type=str, required=True, help="Path to JSON snapshot created by export_tickets.py")
    parser.add_argument(
        "--map-file",
        type=str,
        default="data/imported_ticket_map.json",
        help="Tracks prod_id -> test_id so re-runs are idempotent",
    )
    parser.add_argument("--target-team-id", type=int, default=None, help="Force all imported tickets into this test DB team ID")
    parser.add_argument("--target-stage", type=str, default=None, help="Force all imported tickets into this test DB stage name")
    parser.add_argument("--assign-users", action="store_true", help="Assign owner when exact user name exists on test DB")
    parser.add_argument("--no-messages", action="store_true", help="Do not post imported chatter messages as internal notes")
    parser.add_argument("--no-create-tags", action="store_true", help="Skip tags that do not already exist on test DB")
    parser.add_argument("--prefix-subject", action="store_true", help="Prefix ticket subject with [PROD-<id>]")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N tickets from the snapshot")
    parser.add_argument("--dry-run", action="store_true", help="Run safety checks and preview import without writing")
    parser.add_argument(
        "--allow-active-mail-server",
        action="store_true",
        help="Proceed even if active ir.mail_server records exist on the test DB",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

    in_path = Path(args.input)
    if not in_path.exists():
        parser.error(f"Input file not found: {in_path}")
    payload = json.loads(in_path.read_text(encoding="utf-8"))

    settings = Settings.from_env()
    target_url = os.getenv("TARGET_ODOO_URL", settings.odoo_url).strip().rstrip("/")
    target_db = os.getenv("TARGET_ODOO_DB", settings.odoo_db).strip()
    target_api_key = os.getenv("TARGET_ODOO_API_KEY", settings.odoo_api_key).strip()
    target_module_field = os.getenv("TARGET_ODOO_MODULE_FIELD", settings.odoo_module_field).strip()
    if not target_url or not target_api_key:
        parser.error("Target Odoo URL and API key must be set (via .env ODOO_* or TARGET_ODOO_* env vars).")

    logging.info(
        "Importing %s ticket(s) from source=%s/%s -> target=%s/%s (dry_run=%s)",
        len(payload.get("tickets") or []),
        payload.get("source_url"),
        payload.get("source_db") or "<default>",
        target_url,
        target_db or "<default>",
        args.dry_run,
    )
    target_odoo = OdooJSON2Client(
        base_url=target_url,
        api_key=target_api_key,
        database=target_db,
        module_field=target_module_field,
        read_only=False,
    )
    stats = import_tickets_to_odoo(
        payload=payload,
        target_odoo=target_odoo,
        map_file=Path(args.map_file),
        target_team_id=args.target_team_id,
        target_stage_name=args.target_stage,
        assign_users=args.assign_users,
        import_messages=not args.no_messages,
        create_missing_tags=not args.no_create_tags,
        prefix_subject=args.prefix_subject,
        limit=args.limit,
        dry_run=args.dry_run,
        allow_active_mail_server=args.allow_active_mail_server,
    )
    print(f"Import complete: {stats}")


if __name__ == "__main__":
    main()
