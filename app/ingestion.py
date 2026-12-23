"""Historical ticket ingestion pipeline: Odoo solved tickets -> clean KB cards in Postgres."""

from __future__ import annotations

import logging
import time
from typing import Any

from app.kb_store import KBStore
from app.odoo_client import OdooJSON2Client
from app.ollama_client import OllamaClient
from app.router import detect_modules
from app.schemas import ChatterMessage, RoutingConfig, Ticket
from app.text_utils import clean_ticket_text

logger = logging.getLogger(__name__)

KB_CARD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_reusable": {"type": "boolean"},
        "title": {"type": "string"},
        "problem_summary": {"type": "string"},
        "symptoms_keywords": {"type": "array", "items": {"type": "string"}},
        "root_cause": {"type": "string"},
        "resolution_steps": {"type": "string"},
        "module_hint": {"type": ["string", "null"]},
    },
    "required": [
        "is_reusable",
        "title",
        "problem_summary",
        "symptoms_keywords",
        "root_cause",
        "resolution_steps",
        "module_hint",
    ],
}


def build_ticket_transcript(ticket: Ticket, messages: list[ChatterMessage]) -> str:
    """Format a ticket and its chatter into clean, redacted plain text for KB distillation."""
    props_summary = (
        ", ".join(f"{k}={v}" for k, v in ticket.properties.items() if k not in {"Person 1", "Person 2", "Person 3", "Person1", "Person2", "Person3"})
        if ticket.properties
        else "None"
    )
    parts = [
        f"Subject: {ticket.name}",
        f"Team: {ticket.team_name or 'Unknown'}",
        f"Tags: {', '.join(ticket.tag_names) if ticket.tag_names else 'None'}",
        f"Module field: {ticket.module_raw or 'None'}",
        f"Properties: {props_summary}",
        f"Initial Description:\n{clean_ticket_text(ticket.description, redact=True)[:2500]}",
        "Conversation / Notes:",
    ]
    for msg in messages[-20:]:
        cleaned = clean_ticket_text(msg.body, redact=True)
        if not cleaned:
            continue
        kind = "INTERNAL NOTE" if msg.is_internal_note else "PUBLIC REPLY"
        author = msg.author_name or "Unknown"
        parts.append(f"[{kind} | {author}] {cleaned[:1200]}")
    return "\n\n".join(parts)


def distill_ticket_to_kb_card(
    ticket: Ticket,
    messages: list[ChatterMessage],
    ollama: OllamaClient,
    routing: RoutingConfig,
) -> dict[str, Any] | None:
    """Use qwen3.5 to extract a clean, reusable KB card from a resolved ticket."""
    transcript = build_ticket_transcript(ticket, messages)
    module_keys = list(routing.modules.keys())
    system_prompt = (
        "You convert solved Odoo Helpdesk tickets into concise, reusable internal Knowledge Base cards.\n"
        "- Set is_reusable=false for spam, duplicates with no answer, 'never mind', or pure scheduling chatter.\n"
        "- Remove customer names, company secrets, and noise; keep technical error messages, codes, and exact steps.\n"
        "- Write resolution_steps clearly so another support agent can follow them.\n"
        f"- For module_hint, choose from {module_keys} if clearly applicable, otherwise null."
    )
    card = ollama.chat_json(system_prompt, transcript, KB_CARD_SCHEMA)
    if not card.get("is_reusable"):
        return None
    if not str(card.get("resolution_steps") or "").strip():
        return None
    return card


def _normalize_date_bound(value: str, *, end_of_day: bool) -> str:
    text = value.strip()
    if len(text) == 10:  # YYYY-MM-DD
        return f"{text} {'23:59:59' if end_of_day else '00:00:00'}"
    return text


def build_ingestion_domain(
    *,
    last_id: int = 0,
    solved_stages: list[str] | None = None,
    team_ids: list[int] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_field: str = "create_date",
    ticket_ids: list[int] | None = None,
) -> list[Any]:
    """Build an Odoo search domain for selective KB ticket ingestion."""
    if date_field not in {"create_date", "write_date"}:
        raise ValueError(f"Unsupported date_field '{date_field}'. Use 'create_date' or 'write_date'.")

    domain: list[Any] = [["id", ">", int(last_id)]]
    if ticket_ids:
        domain.append(["id", "in", [int(tid) for tid in ticket_ids]])
    if solved_stages:
        domain.append(["stage_id.name", "in", list(solved_stages)])
    if team_ids:
        domain.append(["team_id", "in", [int(tid) for tid in team_ids]])
    if date_from:
        domain.append([date_field, ">=", _normalize_date_bound(date_from, end_of_day=False)])
    if date_to:
        domain.append([date_field, "<=", _normalize_date_bound(date_to, end_of_day=True)])
    return domain


def ingest_solved_tickets(
    *,
    odoo: OdooJSON2Client,
    ollama: OllamaClient,
    store: KBStore,
    routing: RoutingConfig,
    solved_stages: list[str],
    team_ids: list[int] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_field: str = "create_date",
    ticket_ids: list[int] | None = None,
    batch_size: int = 50,
    max_tickets: int = 200,
    dedup_similarity: float = 0.93,
    source_name: str = "odoo_solved_tickets",
    external_key_prefix: str = "ticket",
    reset_checkpoint: bool = False,
    dry_run: bool = False,
    use_checkpoint: bool | None = None,
) -> dict[str, int]:
    """Pull solved tickets incrementally, distill KB cards, embed with bge-m3, and upsert.

    When ad-hoc filters (team_ids, date_from, date_to, ticket_ids) are passed and
    `use_checkpoint` is not explicitly set, the global checkpoint is left untouched so
    filtered runs don't skip other teams/dates later.
    """
    key_prefix = (external_key_prefix or "ticket").strip().rstrip(":")
    if not key_prefix:
        raise ValueError("external_key_prefix must not be empty")
    has_filters = bool(team_ids or date_from or date_to or ticket_ids)
    track_checkpoint = (not has_filters and not dry_run) if use_checkpoint is None else (use_checkpoint and not dry_run)

    last_id = 0 if (reset_checkpoint or not track_checkpoint) else store.get_checkpoint(source_name)
    stats = {"scanned": 0, "ingested": 0, "merged": 0, "skipped": 0, "failed": 0}
    logger.info(
        "Starting ingestion (id>%s, max=%s, batch=%s, stages=%s, teams=%s, %s=[%s..%s], ticket_ids=%s, dry_run=%s, checkpoint=%s)",
        last_id,
        max_tickets,
        batch_size,
        solved_stages,
        team_ids,
        date_field,
        date_from,
        date_to,
        ticket_ids,
        dry_run,
        source_name if track_checkpoint else "disabled",
    )

    while stats["scanned"] < max_tickets:
        remaining = max_tickets - stats["scanned"]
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

        logger.info("Fetching up to %s matching tickets with id > %s from Odoo...", limit, last_id)
        tickets = odoo.search_tickets(domain, limit=limit, order="id asc")
        if not tickets:
            logger.info("No matching solved tickets found.")
            break

        for ticket in tickets:
            t0 = time.monotonic()
            last_id = max(last_id, ticket.id)
            stats["scanned"] += 1
            if dry_run:
                logger.info(
                    "  [DRY RUN %s/%s] ticket=#%s | stage=%s | team=%s (%s) | create_date=%s | %s",
                    stats["scanned"],
                    max_tickets,
                    ticket.id,
                    ticket.stage_name or "-",
                    ticket.team_name or "-",
                    ticket.team_id,
                    ticket.create_date or "-",
                    ticket.name[:80],
                )
                stats["skipped"] += 1
                continue

            try:
                logger.info(
                    "[%s/%s] Reading messages for ticket #%s (team=%s, date=%s): %s",
                    stats["scanned"],
                    max_tickets,
                    ticket.id,
                    ticket.team_name or "-",
                    ticket.create_date or "-",
                    ticket.name[:80],
                )
                messages = odoo.get_ticket_messages(ticket.id)
                logger.info("  Distilling KB card via LLM (%s messages)...", len(messages))
                card = distill_ticket_to_kb_card(ticket, messages, ollama, routing)
                if not card:
                    stats["skipped"] += 1
                    logger.info("  Skipped ticket #%s (not reusable / empty resolution) [%.1fs]", ticket.id, time.monotonic() - t0)
                    continue

                detected = detect_modules(ticket, routing)
                module_key = (
                    detected[0]
                    if len(detected) == 1
                    else (str(card.get("module_hint")).strip().lower() if card.get("module_hint") else None)
                )
                if module_key and module_key not in routing.modules:
                    module_key = None

                keywords = [str(k).strip() for k in (card.get("symptoms_keywords") or []) if str(k).strip()]
                search_text = "\n".join(
                    [
                        str(card.get("title") or ticket.name),
                        str(card.get("problem_summary") or ""),
                        " ".join(keywords),
                        str(card.get("root_cause") or ""),
                        str(card.get("resolution_steps") or ""),
                    ]
                ).strip()
                logger.info("  Embedding KB card '%s'...", str(card.get("title") or ticket.name)[:70])
                embedding = ollama.embed(search_text)

                dup_id = store.find_near_duplicate(
                    embedding,
                    module_key=module_key,
                    min_cosine_similarity=dedup_similarity,
                )
                if dup_id is not None:
                    store.merge_ticket_into_article(dup_id, ticket.id)
                    stats["merged"] += 1
                    logger.info("  Merged ticket #%s into existing KB #%s [%.1fs]", ticket.id, dup_id, time.monotonic() - t0)
                    continue

                kb_id = store.upsert_kb_article(
                    external_key=f"{key_prefix}:{ticket.id}",
                    title=str(card.get("title") or ticket.name).strip(),
                    problem_summary=str(card.get("problem_summary") or "").strip(),
                    symptoms_keywords=keywords,
                    root_cause=str(card.get("root_cause") or "").strip(),
                    resolution_steps=str(card.get("resolution_steps") or "").strip(),
                    team_id=ticket.team_id,
                    team_name=ticket.team_name,
                    module_key=module_key,
                    resolved_by_user_id=ticket.user_id,
                    resolved_by_name=ticket.user_name,
                    source_ticket_ids=[ticket.id],
                    status="draft",
                    search_text=search_text,
                    embedding=embedding,
                    resolved_at=ticket.write_date,
                )
                stats["ingested"] += 1
                logger.info("  Saved KB #%s from ticket #%s [%.1fs]", kb_id, ticket.id, time.monotonic() - t0)
            except Exception as exc:
                stats["failed"] += 1
                logger.exception("Failed ingesting ticket %s: %s", ticket.id, exc)

        if track_checkpoint:
            store.update_checkpoint(source_name, last_id, stats["ingested"])
            logger.info("Batch checkpoint updated: last_id=%s stats=%s", last_id, stats)

    return stats
