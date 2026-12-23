"""Shared domain models used across ingestion, routing, triage, and gap analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Ticket:
    id: int
    name: str
    description: str = ""
    team_id: int | None = None
    team_name: str | None = None
    user_id: int | None = None
    user_name: str | None = None
    partner_id: int | None = None
    partner_name: str | None = None
    stage_id: int | None = None
    stage_name: str | None = None
    tag_names: list[str] = field(default_factory=list)
    module_raw: str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    create_uid: int | None = None
    create_date: str | None = None
    write_date: str | None = None


@dataclass
class ChatterMessage:
    id: int
    body: str
    message_type: str
    subtype_name: str | None = None
    is_internal_note: bool = False
    author_id: int | None = None
    author_name: str | None = None
    author_user_ids: list[int] = field(default_factory=list)
    date: str | None = None


@dataclass
class TeamInfo:
    id: int
    name: str
    member_ids: list[int] = field(default_factory=list)


@dataclass
class UserInfo:
    id: int
    name: str
    active: bool = True
    login: str | None = None


@dataclass
class ModuleRule:
    key: str
    display_name: str
    aliases: list[str]
    team_id: int | None = None
    user_id: int | None = None
    backup_user_id: int | None = None


@dataclass
class KeywordOverride:
    name: str
    keywords: list[str]
    team_id: int | None = None
    user_id: int | None = None


@dataclass
class RoutingConfig:
    modules: dict[str, ModuleRule] = field(default_factory=dict)
    keyword_overrides: list[KeywordOverride] = field(default_factory=list)


@dataclass
class KBHit:
    id: int
    title: str
    problem_summary: str
    resolution_steps: str
    root_cause: str = ""
    team_id: int | None = None
    team_name: str | None = None
    module_key: str | None = None
    resolved_by_user_id: int | None = None
    resolved_by_name: str | None = None
    status: str = "draft"
    frequency: int = 1
    score: float = 0.0
    source_ticket_ids: list[int] = field(default_factory=list)


@dataclass
class RouteDecision:
    routing_method: str  # 'keyword_override' | 'module_rule' | 'historical_ai' | 'unassigned'
    team_id: int | None = None
    user_id: int | None = None
    detected_module: str | None = None
    matched_modules: list[str] = field(default_factory=list)
    confidence: float = 0.0
    reason: str = ""


@dataclass
class TriageResult:
    ticket_id: int
    ticket_name: str
    decision: RouteDecision
    log_note_html: str
    cited_kb_ids: list[int] = field(default_factory=list)
    posted_message_id: int | None = None
    applied_team: bool = False
    applied_user: bool = False
    dry_run: bool = True
    skipped_reason: str | None = None


@dataclass
class GapResult:
    ticket_id: int
    gap_type: str  # 'NO_GAP' | 'KB_MISSING' | 'KB_OUTDATED' | 'ROUTING_FIX'
    ai_note_summary: str = ""
    human_reply_summary: str = ""
    predicted_team_id: int | None = None
    predicted_user_id: int | None = None
    actual_team_id: int | None = None
    actual_user_id: int | None = None
    suggested_title: str | None = None
    suggested_resolution: str | None = None
    suggested_module: str | None = None
    target_kb_id: int | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)
