#!/usr/bin/env python3
"""Inspect your Odoo 19/20 Helpdesk instance over JSON-2 API.

Prints:
1. Custom (x_*) and candidate module fields on helpdesk.ticket
2. Active helpdesk teams (ID, name, member IDs)
3. Active internal users (ID, name, login)

Usage:
  export ODOO_URL=https://your-company.odoo.com
  export ODOO_DB=your-db-name
  export ODOO_API_KEY=your-api-key
  python3 scripts/inspect_odoo_fields.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.odoo_client import OdooJSON2Client


def main() -> None:
    settings = Settings.from_env()
    odoo = OdooJSON2Client(
        base_url=settings.odoo_url,
        api_key=settings.odoo_api_key,
        database=settings.odoo_db,
        module_field=settings.odoo_module_field,
    )

    print("=== Candidate Module Fields on helpdesk.ticket ===")
    meta = odoo.get_ticket_fields_metadata()
    for field_name, info in sorted(meta.items()):
        label = str(info.get("string") or "")
        ftype = str(info.get("type") or "")
        if field_name.startswith("x_") or "module" in field_name.lower() or "module" in label.lower():
            relation = f" -> {info['relation']}" if info.get("relation") else ""
            selection = f" options={info['selection']}" if info.get("selection") else ""
            print(f"  {field_name:<28} ({ftype}{relation}) label='{label}'{selection}")

    print("\n=== Helpdesk Teams ===")
    for team in odoo.list_teams():
        print(f"  team_id={team.id:<4} name='{team.name}' members={team.member_ids}")

    print("\n=== Active Internal Users ===")
    for user in odoo.list_active_users():
        print(f"  user_id={user.id:<4} name='{user.name}' login='{user.login or ''}'")


if __name__ == "__main__":
    main()
