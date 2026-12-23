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

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.odoo_client import OdooJSON2Client


def main() -> None:
    settings = Settings.from_env()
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
            raise SystemExit(
                "When using INGEST_ODOO_* overrides, both INGEST_ODOO_URL and INGEST_ODOO_API_KEY must be set."
            )
    else:
        odoo_url = settings.odoo_url
        odoo_db = settings.odoo_db
        odoo_api_key = settings.odoo_api_key
        odoo_module_field = settings.odoo_module_field

    print(f"Inspecting Odoo url={odoo_url} db={odoo_db or '<default>'} (read_only=True)")
    odoo = OdooJSON2Client(
        base_url=odoo_url,
        api_key=odoo_api_key,
        database=odoo_db,
        module_field=odoo_module_field,
        read_only=True,
    )

    print("=== All Relevant Fields on helpdesk.ticket (x_*, selection, m2o, m2m, type/tag/cat) ===")
    meta = odoo.get_ticket_fields_metadata()
    skip_fields = {
        "create_uid", "write_uid", "company_id", "partner_id", "commercial_partner_id",
        "team_id", "user_id", "stage_id", "message_partner_ids", "website_message_ids",
        "activity_user_id", "activity_type_id", "activity_ids", "message_ids",
        "message_follower_ids", "rating_ids", "campaign_id", "medium_id", "source_id",
        "sla_ids", "sla_status_ids", "legend_blocked", "legend_done", "legend_normal",
    }
    for field_name, info in sorted(meta.items()):
        if field_name in skip_fields:
            continue
        label = str(info.get("string") or "")
        ftype = str(info.get("type") or "")
        interesting = (
            field_name.startswith("x_")
            or ftype in {"selection", "properties"}
            or any(
                kw in field_name.lower() or kw in label.lower()
                for kw in ("module", "classif", "type", "categ", "tag", "product", "system", "app", "owner", "solution", "topic", "propert")
            )
        )
        if interesting:
            relation = f" -> {info['relation']}" if info.get("relation") else ""
            selection = f" options={info['selection']}" if info.get("selection") else ""
            print(f"  {field_name:<35} ({ftype}{relation}) label='{label}'{selection}")

    prop_fields = [name for name, info in meta.items() if info.get("type") == "properties"]
    print(f"\n=== Properties Fields on helpdesk.ticket: {prop_fields} ===")
    try:
        team_meta = odoo.call("helpdesk.team", "fields_get", {"attributes": ["string", "type"]})
        team_prop_defs = [name for name, info in team_meta.items() if info.get("type") == "properties_definition"]
        print(f"  Properties definition fields on helpdesk.team: {team_prop_defs}")
        if team_prop_defs:
            rows = odoo.call(
                "helpdesk.team",
                "search_read",
                {"domain": [], "fields": ["id", "name", *team_prop_defs], "order": "id asc"},
            )
            for r in rows:
                for pfield in team_prop_defs:
                    items = r.get(pfield) or []
                    if not items:
                        continue
                    labels = []
                    for prop in items:
                        if not isinstance(prop, dict) or prop.get("type") == "separator":
                            continue
                        label = prop.get("string") or prop.get("name")
                        ptype = prop.get("type")
                        if ptype == "selection":
                            opts = [str(v) for _, v in (prop.get("selection") or [])]
                            labels.append(f"{label}[{len(opts)} opts]")
                            if any(kw in str(label).lower() for kw in ("module", "product", "system", "app")):
                                labels[-1] = f"{label}={opts}"
                        else:
                            labels.append(f"{label}({ptype})")
                    print(f"  team_id={r['id']:<3} {r['name']}: {', '.join(labels)}")
    except Exception as exc:
        print(f"  (could not read properties definitions: {exc})")

    print("\n=== Values in x_ticket_classificatio (from x_studio_classifications) ===")
    try:
        rows = odoo.call("x_ticket_classificatio", "search_read", {"domain": [], "fields": ["id", "display_name"], "limit": 100})
        for r in rows:
            print(f"  id={r['id']:<4} name='{r.get('display_name')}'")
    except Exception as exc:
        print(f"  (could not read x_ticket_classificatio: {exc})")

    print("\n=== Values in helpdesk.tag ===")
    try:
        rows = odoo.call("helpdesk.tag", "search_read", {"domain": [], "fields": ["id", "name"], "limit": 100})
        for r in rows:
            print(f"  id={r['id']:<4} name='{r.get('name')}'")
    except Exception as exc:
        print(f"  (could not read helpdesk.tag: {exc})")

    print("\n=== Values in helpdesk.stage ===")
    try:
        rows = odoo.call("helpdesk.stage", "search_read", {"domain": [], "fields": ["id", "name", "fold"], "limit": 50})
        for r in rows:
            print(f"  id={r['id']:<4} name='{r.get('name')}' fold={r.get('fold')}")
    except Exception as exc:
        print(f"  (could not read helpdesk.stage: {exc})")

    print("\n=== Sample 5 Recent Tickets (non-empty classification/owner/tag/team fields) ===")
    sample_fields = [
        f for f in [
            "id", "name", "team_id", "user_id", "stage_id", "tag_ids",
            "ticket_type_id", "x_studio_classifications", "x_studio_ticket_owner", *prop_fields,
        ]
        if f in meta
    ]
    try:
        rows = odoo.call("helpdesk.ticket", "search_read", {"domain": [], "fields": sample_fields, "limit": 5, "order": "id desc"})
        for r in rows:
            print(f"  {r}")
    except Exception as exc:
        print(f"  (could not read sample tickets: {exc})")

    print("\n=== Helpdesk Teams ===")
    for team in odoo.list_teams():
        print(f"  team_id={team.id:<4} name='{team.name}' members={team.member_ids}")

    print("\n=== Active Internal Users ===")
    for user in odoo.list_active_users():
        print(f"  user_id={user.id:<4} name='{user.name}' login='{user.login or ''}'")


if __name__ == "__main__":
    main()
