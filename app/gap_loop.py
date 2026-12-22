"""Self-improvement loop: compare initial AI log note/route against final human resolution."""

from __future__ import annotations

from typing import Any

from app.schemas import GapResult, RoutingConfig
from app.text_utils import clean_ticket_text

GAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "gap_type": {
            "type": "string",
            "enum": ["NO_GAP", "KB_MISSING", "KB_OUTDATED", "ROUTING_FIX"],
        },
        "ai_note_summary": {"type": "string"},
        "human_reply_summary": {"type": "string"},
        "suggested_title": {"type": ["string", "null"]},
        "suggested_resolution": {"type": ["string", "null"]},
        "suggested_module": {"type": ["string", "null"]},
    },
    "required": [
        "gap_type",
        "ai_note_summary",
        "human_reply_summary",
        "suggested_title",
        "suggested_resolution",
        "suggested_module",
    ],
}


def evaluate_closed_ticket(
    ticket_id: int,
    *,
    odoo: Any,
    ollama: Any,
    store: Any,
    routing: RoutingConfig,
    bot_user_id: int = 0,
) -> GapResult | None:
    """Compare stored initial triage run with final human ticket outcome and record any KB gap."""
    triage = store.get_triage_run(ticket_id)
    if not triage:
        return None

    ticket = odoo.get_ticket(ticket_id)
    if not ticket:
        return None

    messages = odoo.get_ticket_messages(ticket_id)
    posted_msg_id = triage.get("posted_message_id") or 0

    human_replies: list[str] = []
    for msg in messages:
        if posted_msg_id and msg.id <= posted_msg_id:
            continue
        if msg.is_internal_note:
            continue
        cleaned = clean_ticket_text(msg.body, redact=True)
        if cleaned:
            human_replies.append(f"[{msg.author_name or 'Agent'}]: {cleaned[:1200]}")

    routing_changed = (
        (triage.get("predicted_team_id") is not None and ticket.team_id != triage.get("predicted_team_id"))
        or (triage.get("predicted_user_id") is not None and ticket.user_id != triage.get("predicted_user_id"))
    )

    if not human_replies and not routing_changed:
        result = GapResult(
            ticket_id=ticket.id,
            gap_type="NO_GAP",
            ai_note_summary="No post-triage public human replies found.",
            human_reply_summary="",
            predicted_team_id=triage.get("predicted_team_id"),
            predicted_user_id=triage.get("predicted_user_id"),
            actual_team_id=ticket.team_id,
            actual_user_id=ticket.user_id,
        )
        store.save_kb_gap(result)
        return result

    ai_note_text = clean_ticket_text(triage.get("log_note_html") or "")[:2000]
    human_text = "\n\n".join(human_replies[-10:]) or "(no public reply text recorded)"
    module_keys = list(routing.modules.keys())

    system_prompt = (
        "You audit an AI Helpdesk triage agent by comparing its initial internal log note and routing "
        "against the human agent's final resolution.\n"
        "Classify gap_type as:\n"
        "- NO_GAP: AI note covered the human's solution accurately and routing was correct.\n"
        "- KB_MISSING: AI had no KB answer or gave incomplete steps; human solved it with new knowledge.\n"
        "- KB_OUTDATED: AI cited KB steps that differed from or contradicted the human's final fix.\n"
        "- ROUTING_FIX: Content was fine/empty, but the ticket had to be reassigned to a different team/user.\n"
        f"For suggested_module, pick from {module_keys} if clear, else null.\n"
        "When gap_type is KB_MISSING or KB_OUTDATED, draft suggested_title and suggested_resolution."
    )
    user_prompt = (
        f"Ticket #{ticket.id}: {ticket.name}\n"
        f"Predicted team/user: {triage.get('predicted_team_id')} / {triage.get('predicted_user_id')}\n"
        f"Actual final team/user: {ticket.team_id} / {ticket.user_id}\n"
        f"Cited KB IDs: {triage.get('cited_kb_ids')}\n\n"
        f"Initial AI Log Note:\n{ai_note_text}\n\n"
        f"Final Human Replies:\n{human_text}"
    )

    llm_out = ollama.chat_json(system_prompt, user_prompt, GAP_SCHEMA)
    gap_type = str(llm_out.get("gap_type") or "NO_GAP")
    if gap_type == "NO_GAP" and routing_changed:
        gap_type = "ROUTING_FIX"

    cited_ids = triage.get("cited_kb_ids") or []
    target_kb_id = int(cited_ids[0]) if (gap_type == "KB_OUTDATED" and cited_ids) else None

    suggested_module = llm_out.get("suggested_module")
    if suggested_module and str(suggested_module).lower() not in routing.modules:
        suggested_module = triage.get("detected_module")

    result = GapResult(
        ticket_id=ticket.id,
        gap_type=gap_type,
        ai_note_summary=str(llm_out.get("ai_note_summary") or "").strip(),
        human_reply_summary=str(llm_out.get("human_reply_summary") or "").strip(),
        predicted_team_id=triage.get("predicted_team_id"),
        predicted_user_id=triage.get("predicted_user_id"),
        actual_team_id=ticket.team_id,
        actual_user_id=ticket.user_id,
        suggested_title=(str(llm_out["suggested_title"]).strip() if llm_out.get("suggested_title") else None),
        suggested_resolution=(
            str(llm_out["suggested_resolution"]).strip() if llm_out.get("suggested_resolution") else None
        ),
        suggested_module=(str(suggested_module).lower() if suggested_module else triage.get("detected_module")),
        target_kb_id=target_kb_id,
    )
    store.save_kb_gap(result)
    return result
