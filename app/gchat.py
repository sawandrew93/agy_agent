"""Google Chat integration helpers (Cards v2 KB review notifications + @Agent commands).

Ready for Phase 4: wire up GCHAT_ENABLED=true, Google Chat App HTTPS URL (e.g. Cloudflare Tunnel),
and bearer JWT verification before exposing to the internet.
"""

from __future__ import annotations

import re
from typing import Any

from app.schemas import GapResult


def build_kb_gap_card(gap_id: int, gap: GapResult, odoo_url: str = "") -> dict[str, Any]:
    """Build a Google Chat Card v2 payload with Approve / Dismiss actions."""
    ticket_link = (
        f"{odoo_url.rstrip('/')}/web#id={gap.ticket_id}&model=helpdesk.ticket&view_type=form"
        if odoo_url
        else ""
    )
    widgets: list[dict[str, Any]] = [
        {
            "decoratedText": {
                "topLabel": "Gap Type",
                "text": f"<b>{gap.gap_type}</b> (Ticket #{gap.ticket_id})",
            }
        }
    ]
    if gap.suggested_module:
        widgets.append(
            {
                "decoratedText": {
                    "topLabel": "Module",
                    "text": gap.suggested_module,
                }
            }
        )
    if gap.ai_note_summary:
        widgets.append(
            {
                "textParagraph": {
                    "text": f"<b>AI Initial Note:</b> {gap.ai_note_summary}",
                }
            }
        )
    if gap.human_reply_summary:
        widgets.append(
            {
                "textParagraph": {
                    "text": f"<b>Human Final Resolution:</b> {gap.human_reply_summary}",
                }
            }
        )
    if gap.gap_type == "ROUTING_FIX":
        widgets.append(
            {
                "textParagraph": {
                    "text": (
                        f"<b>Routing changed:</b> team {gap.predicted_team_id} → {gap.actual_team_id}, "
                        f"user {gap.predicted_user_id} → {gap.actual_user_id}"
                    ),
                }
            }
        )
    if gap.suggested_title or gap.suggested_resolution:
        widgets.append(
            {
                "textParagraph": {
                    "text": (
                        f"<b>Draft KB Article:</b> {gap.suggested_title or '(untitled)'}\n"
                        f"{gap.suggested_resolution or ''}"
                    ),
                }
            }
        )

    buttons: list[dict[str, Any]] = [
        {
            "text": "Approve",
            "onClick": {
                "action": {
                    "function": "kb_gap_approve",
                    "parameters": [{"key": "gap_id", "value": str(gap_id)}],
                }
            },
        },
        {
            "text": "Dismiss",
            "onClick": {
                "action": {
                    "function": "kb_gap_dismiss",
                    "parameters": [{"key": "gap_id", "value": str(gap_id)}],
                }
            },
        },
    ]
    if ticket_link:
        buttons.append(
            {
                "text": "Open Ticket",
                "onClick": {"openLink": {"url": ticket_link}},
            }
        )
    widgets.append({"buttonList": {"buttons": buttons}})

    return {
        "cardsV2": [
            {
                "cardId": f"kb-gap-{gap_id}",
                "card": {
                    "header": {
                        "title": "KB Review Suggested",
                        "subtitle": f"Ticket #{gap.ticket_id} • {gap.gap_type}",
                    },
                    "sections": [{"widgets": widgets}],
                },
            }
        ]
    }


def parse_chat_command(text: str) -> tuple[str, str]:
    """Strip @mention prefix and classify simple Google Chat space commands.

    Returns (command, argument):
    - ("gaps", "")
    - ("triage", "1234")
    - ("summarize", "1234")
    - ("kb_search", "<query>")
    - ("help", "")
    """
    cleaned = re.sub(r"@\S+", "", text or "").strip()
    lower = cleaned.lower()

    if not cleaned or lower in {"help", "commands"}:
        return "help", ""
    if "gap" in lower and ("kb" in lower or "list" in lower or "pending" in lower):
        return "gaps", ""

    triage_match = re.search(r"\b(?:re-?triage|triage)\s+#?(\d+)\b", lower)
    if triage_match:
        return "triage", triage_match.group(1)

    summary_match = re.search(r"\b(?:summarize|summary|ticket|status)\s+#?(\d+)\b", lower)
    if summary_match:
        return "summarize", summary_match.group(1)

    return "kb_search", cleaned


def verify_gchat_domain(sender_email: str, allowed_domain: str) -> bool:
    if not allowed_domain:
        return True
    domain = allowed_domain.lstrip("@").lower()
    return sender_email.lower().endswith(f"@{domain}")
