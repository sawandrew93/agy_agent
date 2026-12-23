"""Module-first deterministic ticket router with 2-stage historical AI fallback.

Order of precedence:
1. Hard keyword overrides (e.g., VIP or security incidents)
2. Explicit module match -> mapped team_id / user_id (module1 -> user1)
   - Reads structured ticket field (`module_raw`), tags, and text aliases.
   - If multiple distinct modules match, treats as ambiguous and falls back.
3. Fallback (ONLY when ticket has no unambiguous module match):
   - Aggregates (team_id, user_id) from top similar historical KB hits
   - Filters to active users who belong to the team
   - Asks qwen3.5 to select from that small candidate shortlist with JSON schema
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from app.schemas import KBHit, ModuleRule, RouteDecision, RoutingConfig, TeamInfo, Ticket, UserInfo
from app.text_utils import clean_ticket_text


def _normalize_phrase(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _term_in_text(term: str, haystack: str) -> bool:
    norm = _normalize_phrase(term)
    if not norm:
        return False
    # Use word-ish boundaries for ASCII terms; plain substring works for non-Latin scripts.
    if norm.isascii():
        pattern = r"(?<![a-z0-9])" + re.escape(norm) + r"(?![a-z0-9])"
        return re.search(pattern, haystack) is not None
    return norm in haystack


def detect_modules(ticket: Ticket, routing: RoutingConfig) -> list[str]:
    """Return normalized module keys detected on the ticket (structured field first, then tags/text)."""
    if not routing.modules:
        return []

    def _match_value(value: str) -> str | None:
        norm_val = _normalize_phrase(value)
        if not norm_val:
            return None
        for key, rule in routing.modules.items():
            candidates = [key, rule.display_name, *rule.aliases]
            if any(_normalize_phrase(c) == norm_val for c in candidates):
                return key
        return None

    # 1. Structured Odoo field (highest trust)
    if ticket.module_raw:
        exact = _match_value(ticket.module_raw)
        if exact:
            return [exact]
        # Allow comma-separated or free-text value inside the field
        raw_lower = _normalize_phrase(ticket.module_raw)
        field_matches = [
            key
            for key, rule in routing.modules.items()
            if any(_term_in_text(c, raw_lower) for c in [key, rule.display_name, *rule.aliases])
        ]
        if field_matches:
            return sorted(set(field_matches))

    # 2. Ticket tags
    tag_matches: set[str] = set()
    for tag in ticket.tag_names:
        matched = _match_value(tag)
        if matched:
            tag_matches.add(matched)
    if tag_matches:
        return sorted(tag_matches)

    # 3. Subject + cleaned description alias scan
    combined_text = _normalize_phrase(
        f"{ticket.name}\n{clean_ticket_text(ticket.description)}"
    )
    text_matches: set[str] = set()
    for key, rule in routing.modules.items():
        if any(_term_in_text(c, combined_text) for c in [key, rule.display_name, *rule.aliases]):
            text_matches.add(key)
    return sorted(text_matches)


def _pick_module_user(
    rule: ModuleRule,
    teams_by_id: dict[int, TeamInfo],
    active_users: dict[int, UserInfo],
    *,
    enforce_team_membership: bool = False,
) -> tuple[int | None, str]:
    team = teams_by_id.get(rule.team_id) if rule.team_id else None
    member_set = (
        set(team.member_ids) if (enforce_team_membership and team and team.member_ids) else None
    )

    for label, uid in [("primary", rule.user_id), ("backup", rule.backup_user_id)]:
        if not uid:
            continue
        if uid not in active_users:
            continue
        if member_set is not None and uid not in member_set:
            continue
        return uid, f"{label} owner"

    return None, "no eligible active owner"


def _build_fallback_candidates(
    kb_hits: list[KBHit],
    teams_by_id: dict[int, TeamInfo],
    active_users: dict[int, UserInfo],
    open_ticket_counts: dict[int, int] | None = None,
    *,
    enforce_team_membership: bool = False,
    max_teams: int = 5,
    max_users_per_team: int = 5,
) -> list[dict[str, Any]]:
    team_scores: dict[int, float] = defaultdict(float)
    user_scores: dict[tuple[int, int], float] = defaultdict(float)
    user_topics: dict[tuple[int, int], list[str]] = defaultdict(list)

    for hit in kb_hits:
        if not hit.team_id or hit.team_id not in teams_by_id:
            continue
        weight = max(hit.score, 0.01) * (1.25 if hit.status == "approved" else 1.0)
        team_scores[hit.team_id] += weight

        uid = hit.resolved_by_user_id
        team = teams_by_id[hit.team_id]
        member_ok = (not enforce_team_membership) or (not team.member_ids) or (uid in team.member_ids)
        if uid and uid in active_users and member_ok:
            user_scores[(hit.team_id, uid)] += weight
            if hit.title and len(user_topics[(hit.team_id, uid)]) < 3:
                user_topics[(hit.team_id, uid)].append(hit.title)

    ranked_teams = sorted(team_scores.items(), key=lambda item: item[1], reverse=True)[:max_teams]
    candidates: list[dict[str, Any]] = []
    for tid, t_score in ranked_teams:
        team = teams_by_id[tid]
        members = [
            (uid, u_score)
            for (team_key, uid), u_score in user_scores.items()
            if team_key == tid
        ]
        members.sort(key=lambda item: item[1], reverse=True)
        member_payload = [
            {
                "user_id": uid,
                "user_name": active_users[uid].name,
                "historical_score": round(u_score, 4),
                "open_tickets": (open_ticket_counts or {}).get(uid, 0),
                "recent_similar_titles": user_topics[(tid, uid)],
            }
            for uid, u_score in members[:max_users_per_team]
        ]
        candidates.append(
            {
                "team_id": tid,
                "team_name": team.name,
                "historical_score": round(t_score, 4),
                "candidates": member_payload,
            }
        )
    return candidates


def route_ticket(
    ticket: Ticket,
    *,
    routing: RoutingConfig,
    kb_hits: list[KBHit],
    teams: list[TeamInfo],
    active_users: list[UserInfo],
    ollama_client: Any = None,
    open_ticket_counts: dict[int, int] | None = None,
    min_confidence: float = 0.70,
    enforce_team_membership: bool = False,
) -> RouteDecision:
    """Choose team_id and user_id using keyword override -> module rule -> historical AI fallback."""
    teams_by_id = {t.id: t for t in teams}
    users_by_id = {u.id: u for u in active_users if u.active}

    combined_text = _normalize_phrase(f"{ticket.name}\n{clean_ticket_text(ticket.description)}")

    # 1. Hard keyword overrides
    for override in routing.keyword_overrides:
        if any(_term_in_text(kw, combined_text) for kw in override.keywords):
            uid = override.user_id if (override.user_id in users_by_id) else None
            tid = override.team_id if (override.team_id in teams_by_id) else None
            return RouteDecision(
                routing_method="keyword_override",
                team_id=tid,
                user_id=uid,
                confidence=1.0,
                reason=f"Matched keyword override '{override.name}'.",
            )

    # 2. Deterministic module-first routing
    matched_modules = detect_modules(ticket, routing)
    if len(matched_modules) == 1:
        mod_key = matched_modules[0]
        rule = routing.modules[mod_key]
        tid = rule.team_id if (rule.team_id in teams_by_id) else None
        uid, owner_note = _pick_module_user(
            rule,
            teams_by_id,
            users_by_id,
            enforce_team_membership=enforce_team_membership,
        )
        return RouteDecision(
            routing_method="module_rule",
            team_id=tid,
            user_id=uid,
            detected_module=mod_key,
            matched_modules=matched_modules,
            confidence=1.0 if (tid and uid) else 0.75,
            reason=f"Detected module '{rule.display_name}' ({owner_note}).",
        )

    # 3. Fallback: historical similarity + qwen3.5 shortlist selection
    candidates = _build_fallback_candidates(
        kb_hits,
        teams_by_id,
        users_by_id,
        open_ticket_counts=open_ticket_counts,
        enforce_team_membership=enforce_team_membership,
    )
    if not candidates:
        return RouteDecision(
            routing_method="unassigned",
            detected_module=None,
            matched_modules=matched_modules,
            confidence=0.0,
            reason=(
                f"Ambiguous modules {matched_modules} and no similar historical tickets found."
                if len(matched_modules) > 1
                else "No module detected and no similar historical tickets found."
            ),
        )

    valid_team_ids = {c["team_id"] for c in candidates}
    valid_user_by_team = {
        c["team_id"]: {m["user_id"] for m in c["candidates"]} for c in candidates
    }

    if ollama_client is None:
        top = candidates[0]
        top_user = top["candidates"][0]["user_id"] if top["candidates"] else None
        return RouteDecision(
            routing_method="historical_ai",
            team_id=top["team_id"],
            user_id=top_user,
            matched_modules=matched_modules,
            confidence=0.5,
            reason="Selected top historical candidate (no LLM client configured).",
        )

    schema = {
        "type": "object",
        "properties": {
            "team_id": {"type": ["integer", "null"]},
            "user_id": {"type": ["integer", "null"]},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "reason": {"type": "string"},
        },
        "required": ["team_id", "user_id", "confidence", "reason"],
    }
    system_prompt = (
        "You route incoming Odoo Helpdesk tickets that did not include a clear module.\n"
        "Pick strictly from the provided candidate team_id and user_id values based on historical similarity "
        "and open ticket workload. Never invent IDs. If uncertain, return a lower confidence score."
    )
    ambiguity_note = (
        f"Note: multiple modules were mentioned ({matched_modules}); pick the best single owner.\n"
        if len(matched_modules) > 1
        else ""
    )
    user_prompt = (
        f"{ambiguity_note}"
        f"Ticket Subject: {ticket.name}\n"
        f"Ticket Body:\n{clean_ticket_text(ticket.description)[:2500]}\n\n"
        f"Candidate Teams & Users (from similar resolved tickets):\n{candidates}"
    )

    llm_out = ollama_client.chat_json(system_prompt, user_prompt, schema)
    chosen_team = llm_out.get("team_id")
    chosen_user = llm_out.get("user_id")
    confidence = float(llm_out.get("confidence") or 0.0)
    reason = str(llm_out.get("reason") or "Selected from historical ticket similarity.").strip()

    # Code-side safety validation
    if chosen_team not in valid_team_ids:
        chosen_team = candidates[0]["team_id"]
        chosen_user = None
        confidence = min(confidence, 0.4)
        reason = f"LLM returned invalid team; defaulted to top historical team. ({reason})"
    elif chosen_user is not None and chosen_user not in valid_user_by_team.get(chosen_team, set()):
        chosen_user = None
        reason = f"{reason} (User cleared: not an eligible member of chosen team.)"

    # Low-confidence safeguard: assign team only
    if confidence < min_confidence:
        chosen_user = None
        reason = f"Low confidence ({confidence:.2f} < {min_confidence:.2f}); team-only suggested. {reason}"

    return RouteDecision(
        routing_method="historical_ai",
        team_id=chosen_team,
        user_id=chosen_user,
        detected_module=None,
        matched_modules=matched_modules,
        confidence=confidence,
        reason=reason,
    )
