"""Historical ticket ingestion pipeline: Odoo solved tickets -> clean KB cards in Postgres."""

from __future__ import annotations

import logging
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
    parts = [
        f"Subject: {ticket.name}",
        f"Team: {ticket.team_name or 'Unknown'}",
        f"Tags: {', '.join(ticket.tag_names) if ticket.tag_names else 'None'}",
        f"Module field: {ticket.module_raw or 'None'}",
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


def ingest_solved_tickets(
    *,
    odoo: OdooJSON2Client,
    ollama: OllamaClient,
    store: KBStore,
    routing: RoutingConfig,
    solved_stages: list[str],
    batch_size: int = 50,
    max_tickets: int = 200,
    dedup_similarity: float = 0.93,
    source_name: str = "odoo_solved_tickets",
    reset_checkpoint: bool = False,
) -> dict[str, int]:
    """Pull solved tickets incrementally, distill KB cards, embed with bge-m3, and upsert."""
    last_id = 0 if reset_checkpoint else store.get_checkpoint(source_name)
    stats = {"scanned": 0, "ingested": 0, "merged": 0, "skipped": 0, "failed": 0}

    while stats["scanned"] < max_tickets:
        remaining = max_tickets - stats["scanned"]
        limit = min(batch_size, remaining)
        domain: list[Any] = [["id", ">", last_id]]
        if solved_stages:
            domain.append(["stage_id.name", "in", solved_stages])

        tickets = odoo.search_tickets(domain, limit=limit, order="id asc")
        if not tickets:
            break

        for ticket in tickets:
            last_id = max(last_id, ticket.id)
            stats["scanned"] += 1
            try:
                messages = odoo.get_ticket_messages(ticket.id)
                card = distill_ticket_to_kb_card(ticket, messages, ollama, routing)
                if not card:
                    stats["skipped"] += 1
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
                embedding = ollama.embed(search_text)

                dup_id = store.find_near_duplicate(
                    embedding,
                    module_key=module_key,
                    min_cosine_similarity=dedup_similarity,
                )
                if dup_id is not None:
                    store.merge_ticket_into_article(dup_id, ticket.id)
                    stats["merged"] += 1
                    continue

                store.upsert_kb_article(
                    external_key=f"ticket:{ticket.id}",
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
            except Exception as exc:
                stats["failed"] += 1
                logger.exception("Failed ingesting ticket %s: %s", ticket.id, exc)

        store.update_checkpoint(source_name, last_id, stats["ingested"])

    return stats
