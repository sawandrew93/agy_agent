"""Odoo Helpdesk polling worker (no Odoo webhooks or admin automation rules required).

Uses only the dedicated AI user's JSON-2 API key to:
1. Poll newly created tickets (`id > last_ticket_id`) and run `triage_ticket`.
2. Poll recently solved/closed tickets (`write_date >= last_write_date`) and run `evaluate_closed_ticket`
   for tickets that were previously triaged.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.config import Settings
from app.gap_loop import evaluate_closed_ticket
from app.schemas import RoutingConfig
from app.triage import triage_ticket

logger = logging.getLogger(__name__)

NEW_TICKET_CHECKPOINT = "poll_new_tickets"
SOLVED_TICKET_CHECKPOINT = "poll_solved_tickets"


def _utc_now_odoo() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def poll_new_tickets(
    *,
    settings: Settings,
    routing: RoutingConfig,
    odoo: Any,
    ollama: Any,
    store: Any,
    batch_size: int | None = None,
) -> dict[str, int]:
    """Fetch and triage newly created Helpdesk tickets since the last checkpoint.

    On the very first run (no checkpoint saved yet), anchors the checkpoint to the current
    latest ticket ID so historical tickets are NOT triaged unexpectedly.
    """
    limit = batch_size or settings.poll_batch_size
    state = store.get_checkpoint_state(NEW_TICKET_CHECKPOINT)

    if state is None:
        latest = odoo.search_tickets([], limit=1, order="id desc")
        anchor_id = latest[0].id if latest else 0
        store.update_checkpoint(NEW_TICKET_CHECKPOINT, anchor_id, 0)
        logger.info("Initialized %s checkpoint at ticket id=%s (skipping backlog)", NEW_TICKET_CHECKPOINT, anchor_id)
        return {"anchored_at": anchor_id, "triaged": 0, "skipped": 0, "failed": 0}

    last_id = state["last_ticket_id"]
    total = state["total_ingested"]
    tickets = odoo.search_tickets([["id", ">", last_id]], limit=limit, order="id asc")

    stats = {"triaged": 0, "skipped": 0, "failed": 0}
    for ticket in tickets:
        try:
            result = triage_ticket(
                ticket.id,
                settings=settings,
                routing=routing,
                odoo=odoo,
                ollama=ollama,
                store=store,
            )
            if result.skipped_reason:
                stats["skipped"] += 1
            else:
                stats["triaged"] += 1
                total += 1
            last_id = max(last_id, ticket.id)
            store.update_checkpoint(NEW_TICKET_CHECKPOINT, last_id, total)
        except Exception:
            # Stop batch on transient failure (e.g. Ollama busy/restarting) so this ticket retries next cycle.
            stats["failed"] += 1
            logger.exception("Polling triage failed for ticket %s; will retry next cycle", ticket.id)
            break

    return stats


def poll_solved_tickets(
    *,
    settings: Settings,
    routing: RoutingConfig,
    odoo: Any,
    ollama: Any,
    store: Any,
    batch_size: int | None = None,
) -> dict[str, int]:
    """Check recently solved/closed tickets that were previously triaged for KB/routing gaps."""
    limit = batch_size or settings.poll_batch_size
    state = store.get_checkpoint_state(SOLVED_TICKET_CHECKPOINT)

    if state is None or not state.get("last_write_date"):
        anchor_ts = _utc_now_odoo()
        store.update_checkpoint(SOLVED_TICKET_CHECKPOINT, 0, 0, last_write_date=anchor_ts)
        logger.info("Initialized %s checkpoint at write_date=%s", SOLVED_TICKET_CHECKPOINT, anchor_ts)
        return {"anchored": 1, "evaluated": 0, "skipped": 0, "failed": 0}

    last_date = str(state["last_write_date"])
    last_id = int(state["last_ticket_id"] or 0)
    total = int(state["total_ingested"] or 0)

    domain: list[Any] = [
        "|",
        ["write_date", ">", last_date],
        "&",
        ["write_date", "=", last_date],
        ["id", ">", last_id],
    ]
    if settings.odoo_solved_stages:
        domain = ["&", ["stage_id.name", "in", settings.odoo_solved_stages], *domain]

    tickets = odoo.search_tickets(domain, limit=limit, order="write_date asc, id asc")
    stats = {"evaluated": 0, "skipped": 0, "failed": 0}

    for ticket in tickets:
        try:
            if store.has_kb_gap(ticket.id) or not store.has_triage_run(ticket.id):
                stats["skipped"] += 1
            else:
                gap = evaluate_closed_ticket(
                    ticket.id,
                    odoo=odoo,
                    ollama=ollama,
                    store=store,
                    routing=routing,
                    bot_user_id=settings.odoo_bot_user_id,
                )
                if gap:
                    stats["evaluated"] += 1
                    total += 1
                    logger.info("Gap evaluated ticket=%s type=%s", ticket.id, gap.gap_type)
                else:
                    stats["skipped"] += 1

            last_date = ticket.write_date or last_date
            last_id = ticket.id
            store.update_checkpoint(
                SOLVED_TICKET_CHECKPOINT,
                last_id,
                total,
                last_write_date=last_date,
            )
        except Exception:
            stats["failed"] += 1
            logger.exception("Solved-ticket gap poll failed for ticket %s; will retry next cycle", ticket.id)
            break

    return stats
