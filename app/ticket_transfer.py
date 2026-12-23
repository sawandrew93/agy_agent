"""Safe production -> testing Odoo Helpdesk ticket export/import utilities.

Design goals:
- Export MUST use a read-only OdooJSON2Client (never modifies production or sends mail).
- Customer email addresses are NEVER exported as fields, and email addresses inside text
  are redacted by default.
- Import refuses to target the same (url, db) as the export source.
- Import checks outgoing mail servers (ir.mail_server), stage email templates, and active
  automation rules (base.automation) on the testing DB when readable.
- Every write on the testing DB uses NO_MAIL_CONTEXT, clears recipient fields
  (partner_id, partner_email, email_cc), and posts chatter strictly as internal notes
  (subtype_xmlid='mail.mt_note').
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.ingestion import build_ingestion_domain
from app.odoo_client import OdooAPIError, OdooJSON2Client

logger = logging.getLogger(__name__)

NO_MAIL_CONTEXT: dict[str, Any] = {
    "tracking_disable": True,
    "mail_create_nosubscribe": True,
    "mail_create_nolog": True,
    "mail_notrack": True,
    "mail_auto_subscribe_no_notify": True,
    "mail_notify_force_send": False,
    "no_reset_password": True,
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _norm_db(db: str) -> str:
    return (db or "").strip().lower()


def _redact_emails(text: str) -> str:
    if not text:
        return text
    return _EMAIL_RE.sub("[EMAIL_REDACTED]", text)


def _ensure_read_only(client: OdooJSON2Client) -> None:
    if not getattr(client, "read_only", False):
        raise PermissionError("Export client MUST be created with read_only=True")


def export_tickets_from_odoo(
    *,
    odoo: OdooJSON2Client,
    team_ids: list[int] | None = None,
    solved_stages: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_field: str = "create_date",
    ticket_ids: list[int] | None = None,
    batch_size: int = 25,
    max_tickets: int = 200,
    include_messages: bool = True,
    redact_emails_in_text: bool = True,
) -> dict[str, Any]:
    """Read tickets and chatter from a source Odoo DB using a strictly read-only client."""
    _ensure_read_only(odoo)

    last_id = 0
    exported: list[dict[str, Any]] = []
    scanned = 0

    while scanned < max_tickets:
        remaining = max_tickets - scanned
        limit = min(batch_size, remaining)
        domain = build_ingestion_domain(
            last_id=last_id,
            solved_stages=solved_stages,
            team_ids=team_ids,
            date_from=date_from,
            date_to=date_to,
            date_field=date_field,
            ticket_ids=ticket_ids,
        )
        tickets = odoo.search_tickets(domain, limit=limit, order="id asc")
        if not tickets:
            break

        for ticket in tickets:
            last_id = max(last_id, ticket.id)
            scanned += 1
            messages_data: list[dict[str, Any]] = []
            if include_messages:
                for msg in odoo.get_ticket_messages(ticket.id):
                    body = _redact_emails(msg.body) if redact_emails_in_text else msg.body
                    messages_data.append(
                        {
                            "id": msg.id,
                            "body": body,
                            "message_type": msg.message_type,
                            "subtype_name": msg.subtype_name,
                            "is_internal_note": msg.is_internal_note,
                            "author_name": msg.author_name,
                            "date": msg.date,
                        }
                    )

            description = _redact_emails(ticket.description) if redact_emails_in_text else ticket.description
            name = _redact_emails(ticket.name) if redact_emails_in_text else ticket.name
            props = {
                k: (_redact_emails(str(v)) if redact_emails_in_text else str(v))
                for k, v in (ticket.properties or {}).items()
            }
            exported.append(
                {
                    "id": ticket.id,
                    "name": name,
                    "description": description,
                    "team_id": ticket.team_id,
                    "team_name": ticket.team_name,
                    "user_id": ticket.user_id,
                    "user_name": ticket.user_name,
                    "partner_name": ticket.partner_name,
                    "stage_id": ticket.stage_id,
                    "stage_name": ticket.stage_name,
                    "tag_names": list(ticket.tag_names or []),
                    "module_raw": ticket.module_raw,
                    "properties": props,
                    "create_date": ticket.create_date,
                    "write_date": ticket.write_date,
                    "messages": messages_data,
                }
            )
            logger.info(
                "Exported %s/%s: ticket=#%s | stage=%s | team=%s | msgs=%s | %s",
                scanned,
                max_tickets,
                ticket.id,
                ticket.stage_name or "-",
                ticket.team_name or "-",
                len(messages_data),
                name[:70],
            )

    return {
        "schema_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_url": odoo.base_url,
        "source_db": odoo.database,
        "redact_emails_in_text": redact_emails_in_text,
        "filters": {
            "team_ids": team_ids,
            "solved_stages": solved_stages,
            "date_from": date_from,
            "date_to": date_to,
            "date_field": date_field,
            "ticket_ids": ticket_ids,
            "max_tickets": max_tickets,
        },
        "count": len(exported),
        "tickets": exported,
    }


def _try_read_active_mail_servers(odoo: OdooJSON2Client) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        rows = odoo.call(
            "ir.mail_server",
            "search_read",
            {"domain": [["active", "=", True]], "fields": ["id", "name", "smtp_host"]},
        )
        return list(rows or []), None
    except OdooAPIError as exc:
        return None, f"Could not inspect ir.mail_server (HTTP {exc.status_code}); verify outgoing mail is disabled on test DB."
    except Exception as exc:
        return None, f"Could not inspect ir.mail_server ({exc}); verify outgoing mail is disabled on test DB."


def _try_read_stage_templates(odoo: OdooJSON2Client) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        meta = odoo.call("helpdesk.stage", "fields_get", {"attributes": ["type"]})
        if "template_id" not in meta:
            return [], None
        rows = odoo.call(
            "helpdesk.stage",
            "search_read",
            {"domain": [["template_id", "!=", False]], "fields": ["id", "name", "template_id"]},
        )
        return list(rows or []), None
    except OdooAPIError as exc:
        return None, f"Could not inspect helpdesk.stage templates (HTTP {exc.status_code})."
    except Exception as exc:
        return None, f"Could not inspect helpdesk.stage templates ({exc})."


def _try_read_helpdesk_automations(odoo: OdooJSON2Client) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        rows = odoo.call(
            "base.automation",
            "search_read",
            {
                "domain": [["active", "=", True], ["model_id.model", "=", "helpdesk.ticket"]],
                "fields": ["id", "name"],
            },
        )
        return list(rows or []), None
    except OdooAPIError as exc:
        return None, f"Could not inspect base.automation rules (HTTP {exc.status_code})."
    except Exception as exc:
        return None, f"Could not inspect base.automation rules ({exc})."


def check_target_safety(
    target_odoo: OdooJSON2Client,
    *,
    source_url: str,
    source_db: str,
    allow_active_mail_server: bool = False,
) -> dict[str, Any]:
    """Validate that target DB is not the export source and inspect mail/automation risks."""
    if _norm_url(target_odoo.base_url) == _norm_url(source_url) and _norm_db(target_odoo.database) == _norm_db(source_db):
        raise RuntimeError(
            f"REFUSING TO IMPORT: target ({target_odoo.base_url} / {target_odoo.database}) "
            "matches the export source database!"
        )

    warnings: list[str] = []
    mail_servers, ms_err = _try_read_active_mail_servers(target_odoo)
    if ms_err:
        warnings.append(ms_err)
    elif mail_servers:
        names = ", ".join(f"#{r.get('id')} {r.get('name')} ({r.get('smtp_host')})" for r in mail_servers)
        if not allow_active_mail_server:
            raise RuntimeError(
                f"REFUSING TO IMPORT: target DB has active outgoing mail server(s): {names}. "
                "Disable/neutralize them on the test DB first, or pass --allow-active-mail-server "
                "(emails are still suppressed via NO_MAIL_CONTEXT, cleared recipients, and mail.mt_note)."
            )
        warnings.append(f"Active outgoing mail server(s) detected on target DB: {names}")

    stage_templates, st_err = _try_read_stage_templates(target_odoo)
    if st_err:
        warnings.append(st_err)
    elif stage_templates:
        names = ", ".join(f"#{r.get('id')} {r.get('name')}" for r in stage_templates)
        warnings.append(
            f"Stage email templates configured on target DB ({names}); recipient fields are cleared so no emails can be addressed."
        )

    automations, auto_err = _try_read_helpdesk_automations(target_odoo)
    if auto_err:
        warnings.append(auto_err)
    elif automations:
        names = ", ".join(f"#{r.get('id')} {r.get('name')}" for r in automations)
        warnings.append(
            f"Active automation rule(s) on helpdesk.ticket in target DB ({names}); review them if any send notifications."
        )

    return {
        "active_mail_servers": mail_servers or [],
        "stage_templates": stage_templates or [],
        "helpdesk_automations": automations or [],
        "warnings": warnings,
    }


def _load_import_map(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): int(v) for k, v in (raw or {}).items()}


def _save_import_map(path: Path, mapping: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _build_target_property_values(
    ticket_props: dict[str, str],
    target_prop_defs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Map exported {label: value} properties onto target team's ticket_properties hex keys."""
    if not ticket_props or not target_prop_defs:
        return {}
    by_label = {
        str(p.get("string") or "").strip().lower(): p
        for p in target_prop_defs
        if isinstance(p, dict) and p.get("name") and p.get("string") and p.get("type") != "separator"
    }
    mapped: dict[str, Any] = {}
    for label, value in ticket_props.items():
        info = by_label.get(str(label).strip().lower())
        if not info:
            continue
        pname = str(info["name"])
        ptype = info.get("type")
        if ptype == "selection":
            val_lower = str(value).strip().lower()
            for opt_key, opt_label in info.get("selection") or []:
                if str(opt_label).strip().lower() == val_lower or str(opt_key).strip().lower() == val_lower:
                    mapped[pname] = opt_key
                    break
        elif ptype == "boolean":
            mapped[pname] = str(value).strip().lower() in {"yes", "true", "1"}
        elif ptype == "char":
            mapped[pname] = str(value)
    return mapped


def _format_imported_note_html(msg: dict[str, Any], prod_ticket_id: int) -> str:
    kind = "INTERNAL NOTE" if msg.get("is_internal_note") else "PUBLIC REPLY"
    author = html.escape(str(msg.get("author_name") or "Unknown"))
    date = html.escape(str(msg.get("date") or ""))
    header = f"<p><strong>[Imported {kind} | prod #{prod_ticket_id} | {author} | {date}]</strong></p>"
    body = str(msg.get("body") or "")
    if not body.strip():
        return header
    return header + "\n" + body


def import_tickets_to_odoo(
    *,
    payload: dict[str, Any],
    target_odoo: OdooJSON2Client,
    map_file: Path,
    target_team_id: int | None = None,
    target_stage_name: str | None = None,
    assign_users: bool = False,
    import_messages: bool = True,
    create_missing_tags: bool = True,
    prefix_subject: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    allow_active_mail_server: bool = False,
) -> dict[str, Any]:
    """Import an exported JSON snapshot into a testing Odoo DB without sending emails."""
    source_url = str(payload.get("source_url") or "")
    source_db = str(payload.get("source_db") or "")
    tickets = list(payload.get("tickets") or [])
    if limit is not None:
        tickets = tickets[:limit]

    safety = check_target_safety(
        target_odoo,
        source_url=source_url,
        source_db=source_db,
        allow_active_mail_server=allow_active_mail_server,
    )
    for w in safety["warnings"]:
        logger.warning("SAFETY NOTICE: %s", w)

    # Read target schema/lookups (read-only).
    ticket_meta = target_odoo.get_ticket_fields_metadata()
    has_partner_email = "partner_email" in ticket_meta
    has_email_cc = "email_cc" in ticket_meta
    has_partner_id = "partner_id" in ticket_meta
    has_properties = "properties" in ticket_meta

    team_rows = target_odoo.call(
        "helpdesk.team",
        "search_read",
        {"domain": [], "fields": ["id", "name", "ticket_properties"]},
    )
    teams_by_name = {str(r.get("name") or "").strip().lower(): r for r in team_rows}
    teams_by_id = {int(r["id"]): r for r in team_rows}

    stage_rows = target_odoo.call(
        "helpdesk.stage",
        "search_read",
        {"domain": [], "fields": ["id", "name"]},
    )
    stages_by_name = {str(r.get("name") or "").strip().lower(): int(r["id"]) for r in stage_rows}

    tag_rows = target_odoo.call(
        "helpdesk.tag",
        "search_read",
        {"domain": [], "fields": ["id", "name"]},
    )
    tags_by_name = {str(r.get("name") or "").strip().lower(): int(r["id"]) for r in tag_rows}

    users_by_name: dict[str, int] = {}
    if assign_users:
        for user in target_odoo.list_active_users():
            users_by_name[user.name.strip().lower()] = user.id

    mapping = _load_import_map(map_file)
    stats = {"total": len(tickets), "imported": 0, "skipped_existing": 0, "skipped_no_team": 0, "notes_posted": 0, "failed": 0}

    for item in tickets:
        prod_id = int(item["id"])
        key = str(prod_id)
        if key in mapping:
            stats["skipped_existing"] += 1
            logger.info("Skipping prod ticket #%s (already imported as test #%s)", prod_id, mapping[key])
            continue

        # Resolve target team.
        team_row = None
        if target_team_id is not None:
            team_row = teams_by_id.get(int(target_team_id))
        else:
            src_team_name = str(item.get("team_name") or "").strip().lower()
            team_row = teams_by_name.get(src_team_name)
        if not team_row:
            stats["skipped_no_team"] += 1
            logger.warning(
                "Skipping prod ticket #%s: no matching team on test DB for '%s' (pass --target-team-id to map it).",
                prod_id,
                item.get("team_name"),
            )
            continue
        resolved_team_id = int(team_row["id"])

        # Resolve target stage.
        stage_lookup = (target_stage_name or item.get("stage_name") or "").strip().lower()
        resolved_stage_id = stages_by_name.get(stage_lookup)

        # Resolve tags (creating missing only if not dry_run).
        resolved_tag_ids: list[int] = []
        for raw_tag in item.get("tag_names") or []:
            tname = str(raw_tag).strip()
            if not tname:
                continue
            tkey = tname.lower()
            tid = tags_by_name.get(tkey)
            if tid is None and create_missing_tags and not dry_run:
                created = target_odoo.call(
                    "helpdesk.tag",
                    "create",
                    {"vals_list": [{"name": tname}]},
                    context=NO_MAIL_CONTEXT,
                )
                if isinstance(created, list) and created:
                    tid = int(created[0])
                elif isinstance(created, int):
                    tid = created
                if tid is not None:
                    tags_by_name[tkey] = tid
            if tid is not None:
                resolved_tag_ids.append(tid)

        # Build ticket values (explicitly zero out all customer/email recipient fields).
        subject = str(item.get("name") or f"Ticket {prod_id}").strip()
        if prefix_subject:
            subject = f"[PROD-{prod_id}] {subject}"
        vals: dict[str, Any] = {
            "name": subject,
            "description": str(item.get("description") or ""),
            "team_id": resolved_team_id,
        }
        if resolved_stage_id is not None:
            vals["stage_id"] = resolved_stage_id
        if resolved_tag_ids:
            vals["tag_ids"] = [[6, 0, resolved_tag_ids]]
        if has_partner_id:
            vals["partner_id"] = False
        if has_partner_email:
            vals["partner_email"] = False
        if has_email_cc:
            vals["email_cc"] = False
        if assign_users and item.get("user_name"):
            uid = users_by_name.get(str(item["user_name"]).strip().lower())
            if uid is not None:
                vals["user_id"] = uid
        if has_properties and item.get("properties"):
            mapped_props = _build_target_property_values(
                item["properties"], team_row.get("ticket_properties") or []
            )
            if mapped_props:
                vals["properties"] = mapped_props

        if dry_run:
            logger.info(
                "[DRY RUN] Would import prod #%s -> test team_id=%s stage_id=%s tags=%s msgs=%s | %s",
                prod_id,
                resolved_team_id,
                resolved_stage_id,
                resolved_tag_ids,
                len(item.get("messages") or []) if import_messages else 0,
                subject[:70],
            )
            stats["imported"] += 1
            continue

        try:
            created = target_odoo.call(
                "helpdesk.ticket",
                "create",
                {"vals_list": [vals]},
                context=NO_MAIL_CONTEXT,
            )
            new_id = int(created[0]) if isinstance(created, list) else int(created)

            # Metadata marker internal note so we always know the source ticket without touching email/subject.
            meta_note = (
                f"<p><strong>[Imported from production ticket #{prod_id}]</strong><br>"
                f"Original team: {html.escape(str(item.get('team_name') or '-'))} | "
                f"Original stage: {html.escape(str(item.get('stage_name') or '-'))} | "
                f"Original owner: {html.escape(str(item.get('user_name') or '-'))} | "
                f"Created: {html.escape(str(item.get('create_date') or '-'))}</p>"
            )
            target_odoo.call(
                "helpdesk.ticket",
                "message_post",
                {
                    "ids": [new_id],
                    "body": meta_note,
                    "message_type": "comment",
                    "subtype_xmlid": "mail.mt_note",
                },
                context=NO_MAIL_CONTEXT,
            )
            stats["notes_posted"] += 1

            if import_messages:
                for msg in item.get("messages") or []:
                    note_html = _format_imported_note_html(msg, prod_id)
                    target_odoo.call(
                        "helpdesk.ticket",
                        "message_post",
                        {
                            "ids": [new_id],
                            "body": note_html,
                            "message_type": "comment",
                            "subtype_xmlid": "mail.mt_note",
                        },
                        context=NO_MAIL_CONTEXT,
                    )
                    stats["notes_posted"] += 1

            mapping[key] = new_id
            _save_import_map(map_file, mapping)
            stats["imported"] += 1
            logger.info(
                "Imported prod #%s -> test #%s (team_id=%s, stage_id=%s, notes=%s)",
                prod_id,
                new_id,
                resolved_team_id,
                resolved_stage_id,
                1 + (len(item.get("messages") or []) if import_messages else 0),
            )
        except Exception as exc:
            stats["failed"] += 1
            logger.exception("Failed importing prod ticket #%s: %s", prod_id, exc)

    stats["warnings"] = safety["warnings"]
    return stats
