"""Runtime settings loaded from environment variables and YAML routing config."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.schemas import KeywordOverride, ModuleRule, RoutingConfig


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _env_csv(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass
class Settings:
    # Odoo JSON-2 API
    odoo_url: str = ""
    odoo_db: str = ""
    odoo_api_key: str = ""
    odoo_bot_user_id: int = 0
    odoo_module_field: str = ""
    odoo_solved_stages: list[str] = field(default_factory=lambda: ["Solved", "Closed", "Done"])
    odoo_triaged_tag: str = "AI-Triaged"

    # Rollout flags
    triage_dry_run: bool = True
    auto_assign_team: bool = False
    auto_assign_user: bool = False
    enforce_team_membership: bool = False
    fallback_min_confidence: float = 0.70

    # Security (only needed if using optional webhook endpoints)
    odoo_webhook_secret: str = ""

    # Polling mode (no Odoo webhook / admin setup required)
    poll_enabled: bool = True
    poll_interval_seconds: int = 30
    poll_solved_interval_seconds: int = 300
    poll_batch_size: int = 25

    # LLM & embeddings (supports reverse-proxied Ollama with API key OR OpenAI-compatible APIs)
    llm_provider: str = "ollama"  # 'ollama' | 'openai'
    ollama_url: str = "http://localhost:11434"
    ollama_api_key: str = ""
    ollama_chat_model: str = "qwen3.5:9b"
    ollama_embed_model: str = "bge-m3"
    embed_provider: str = ""      # defaults to llm_provider
    embed_base_url: str = ""      # defaults to ollama_url
    embed_api_key: str | None = None  # defaults to ollama_api_key
    ollama_embed_dim: int = 1024
    ollama_num_ctx: int = 12288
    ollama_timeout_seconds: int = 180

    # Database
    database_url: str = "postgresql://helpdesk_ai:helpdesk_ai@localhost:5432/helpdesk_ai"

    # Routing YAML
    module_routing_file: str = "config/module_routing.yaml"

    # Google Chat (Phase 4)
    gchat_enabled: bool = False
    gchat_kb_review_space: str = ""
    gchat_verify_audience: str = ""
    gchat_service_account_json: str = ""
    gchat_allowed_domain: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            odoo_url=os.getenv("ODOO_URL", "").rstrip("/"),
            odoo_db=os.getenv("ODOO_DB", "").strip(),
            odoo_api_key=os.getenv("ODOO_API_KEY", "").strip(),
            odoo_bot_user_id=_env_int("ODOO_BOT_USER_ID", 0),
            odoo_module_field=os.getenv("ODOO_MODULE_FIELD", "").strip(),
            odoo_solved_stages=_env_csv("ODOO_SOLVED_STAGES", "Solved,Closed,Done"),
            odoo_triaged_tag=os.getenv("ODOO_TRIAGED_TAG", "AI-Triaged").strip(),
            triage_dry_run=_env_bool("TRIAGE_DRY_RUN", True),
            auto_assign_team=_env_bool("AUTO_ASSIGN_TEAM", False),
            auto_assign_user=_env_bool("AUTO_ASSIGN_USER", False),
            enforce_team_membership=_env_bool("ENFORCE_TEAM_MEMBERSHIP", False),
            fallback_min_confidence=_env_float("FALLBACK_MIN_CONFIDENCE", 0.70),
            odoo_webhook_secret=os.getenv("ODOO_WEBHOOK_SECRET", "").strip(),
            poll_enabled=_env_bool("POLL_ENABLED", True),
            poll_interval_seconds=_env_int("POLL_INTERVAL_SECONDS", 30),
            poll_solved_interval_seconds=_env_int("POLL_SOLVED_INTERVAL_SECONDS", 300),
            poll_batch_size=_env_int("POLL_BATCH_SIZE", 25),
            llm_provider=(os.getenv("LLM_PROVIDER", "ollama").strip().lower() or "ollama"),
            ollama_url=(os.getenv("LLM_BASE_URL") or os.getenv("OLLAMA_URL") or "http://localhost:11434").rstrip("/"),
            ollama_api_key=(os.getenv("LLM_API_KEY") or os.getenv("OLLAMA_API_KEY") or "").strip(),
            ollama_chat_model=(os.getenv("LLM_CHAT_MODEL") or os.getenv("OLLAMA_CHAT_MODEL") or "qwen3.5:9b").strip(),
            ollama_embed_model=(os.getenv("EMBED_MODEL") or os.getenv("OLLAMA_EMBED_MODEL") or "bge-m3").strip(),
            embed_provider=os.getenv("EMBED_PROVIDER", "").strip().lower(),
            embed_base_url=os.getenv("EMBED_BASE_URL", "").rstrip("/"),
            embed_api_key=os.getenv("EMBED_API_KEY", "").strip() or None,
            ollama_embed_dim=_env_int("OLLAMA_EMBED_DIM", 1024),
            ollama_num_ctx=_env_int("OLLAMA_NUM_CTX", 12288),
            ollama_timeout_seconds=_env_int("OLLAMA_TIMEOUT_SECONDS", 180),
            database_url=os.getenv(
                "DATABASE_URL",
                "postgresql://helpdesk_ai:helpdesk_ai@localhost:5432/helpdesk_ai",
            ).strip(),
            module_routing_file=os.getenv("MODULE_ROUTING_FILE", "config/module_routing.yaml").strip(),
            gchat_enabled=_env_bool("GCHAT_ENABLED", False),
            gchat_kb_review_space=os.getenv("GCHAT_KB_REVIEW_SPACE", "").strip(),
            gchat_verify_audience=os.getenv("GCHAT_VERIFY_AUDIENCE", "").strip(),
            gchat_service_account_json=os.getenv("GCHAT_SERVICE_ACCOUNT_JSON", "").strip(),
            gchat_allowed_domain=os.getenv("GCHAT_ALLOWED_DOMAIN", "").strip(),
        )


    def build_llm_client(self):
        """Construct an OllamaClient configured for Ollama or OpenAI-compatible endpoints."""
        from app.ollama_client import OllamaClient

        return OllamaClient(
            base_url=self.ollama_url,
            chat_model=self.ollama_chat_model,
            embed_model=self.ollama_embed_model,
            provider=self.llm_provider,
            api_key=self.ollama_api_key,
            embed_provider=self.embed_provider or None,
            embed_base_url=self.embed_base_url or None,
            embed_api_key=self.embed_api_key,
            num_ctx=self.ollama_num_ctx,
            timeout=self.ollama_timeout_seconds,
        )


def load_routing_config(path: str | Path) -> RoutingConfig:
    """Load deterministic module routing and keyword overrides from YAML."""
    file_path = Path(path)
    if not file_path.exists():
        return RoutingConfig()

    import yaml  # Local import so core modules remain usable without PyYAML if unused

    raw: dict[str, Any] = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    modules: dict[str, ModuleRule] = {}
    for key, entry in (raw.get("modules") or {}).items():
        if not isinstance(entry, dict):
            continue
        norm_key = str(key).strip().lower()
        aliases = [str(a).strip() for a in (entry.get("aliases") or []) if str(a).strip()]
        display_name = str(entry.get("display_name") or key).strip()
        modules[norm_key] = ModuleRule(
            key=norm_key,
            display_name=display_name,
            aliases=aliases,
            team_id=int(entry["team_id"]) if entry.get("team_id") is not None else None,
            user_id=int(entry["user_id"]) if entry.get("user_id") is not None else None,
            backup_user_id=(
                int(entry["backup_user_id"]) if entry.get("backup_user_id") is not None else None
            ),
        )

    overrides: list[KeywordOverride] = []
    for entry in raw.get("keyword_overrides") or []:
        if not isinstance(entry, dict):
            continue
        keywords = [str(k).strip() for k in (entry.get("keywords") or []) if str(k).strip()]
        if not keywords:
            continue
        overrides.append(
            KeywordOverride(
                name=str(entry.get("name") or "Override").strip(),
                keywords=keywords,
                team_id=int(entry["team_id"]) if entry.get("team_id") is not None else None,
                user_id=int(entry["user_id"]) if entry.get("user_id") is not None else None,
            )
        )

    return RoutingConfig(modules=modules, keyword_overrides=overrides)
