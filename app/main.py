"""FastAPI service hosting Odoo webhooks (ticket created/solved) and Google Chat endpoint."""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request

from app.config import Settings, load_routing_config
from app.gap_loop import evaluate_closed_ticket
from app.gchat import parse_chat_command, verify_gchat_domain
from app.kb_store import KBStore
from app.odoo_client import OdooJSON2Client
from app.triage import triage_ticket

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(title="Odoo Helpdesk AI Agent", version="0.1.0")


def _get_runtime():
    settings = Settings.from_env()
    routing = load_routing_config(settings.module_routing_file)
    odoo = OdooJSON2Client(
        base_url=settings.odoo_url,
        api_key=settings.odoo_api_key,
        database=settings.odoo_db,
        module_field=settings.odoo_module_field,
    )
    ollama = settings.build_llm_client()
    store = KBStore(settings.database_url)
    return settings, routing, odoo, ollama, store


def _verify_webhook_secret(settings: Settings, provided_secret: str | None) -> None:
    if not settings.odoo_webhook_secret:
        return
    if not provided_secret or not hmac.compare_digest(provided_secret, settings.odoo_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")


def _extract_ticket_id(payload: dict[str, Any]) -> int | None:
    for key in ("id", "_id", "ticket_id", "res_id"):
        val = payload.get(key)
        if isinstance(val, int) and val > 0:
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    return None


def _run_triage_job(ticket_id: int) -> None:
    try:
        settings, routing, odoo, ollama, store = _get_runtime()
        result = triage_ticket(
            ticket_id,
            settings=settings,
            routing=routing,
            odoo=odoo,
            ollama=ollama,
            store=store,
        )
        logger.info(
            "Triage complete ticket=%s method=%s team=%s user=%s dry_run=%s skipped=%s",
            ticket_id,
            result.decision.routing_method,
            result.decision.team_id,
            result.decision.user_id,
            result.dry_run,
            result.skipped_reason,
        )
    except Exception:
        logger.exception("Background triage failed for ticket %s", ticket_id)


def _run_gap_job(ticket_id: int) -> None:
    try:
        settings, routing, odoo, ollama, store = _get_runtime()
        gap = evaluate_closed_ticket(
            ticket_id,
            odoo=odoo,
            ollama=ollama,
            store=store,
            routing=routing,
            bot_user_id=settings.odoo_bot_user_id,
        )
        if gap:
            logger.info("Gap evaluation ticket=%s type=%s", ticket_id, gap.gap_type)
            # Phase 4: send build_kb_gap_card() to GCHAT_KB_REVIEW_SPACE when gap.gap_type != 'NO_GAP'
    except Exception:
        logger.exception("Background gap evaluation failed for ticket %s", ticket_id)


@app.get("/health")
def health() -> dict[str, str]:
    settings = Settings.from_env()
    return {
        "status": "ok",
        "llm_provider": settings.llm_provider,
        "chat_model": settings.ollama_chat_model,
        "embed_provider": settings.embed_provider or settings.llm_provider,
        "embed_model": settings.ollama_embed_model,
        "dry_run": str(settings.triage_dry_run).lower(),
    }


@app.get("/kb/summary")
def kb_summary() -> dict[str, Any]:
    """Summarize ingested KB articles by status and Helpdesk team."""
    settings = Settings.from_env()
    return KBStore(settings.database_url).get_kb_summary()


@app.get("/kb")
def list_kb(
    limit: int = 20,
    offset: int = 0,
    team_id: int | None = None,
    module: str | None = None,
    status: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Browse ingested KB articles with optional filters."""
    settings = Settings.from_env()
    items = KBStore(settings.database_url).list_kb_articles(
        limit=max(1, min(limit, 200)),
        offset=max(0, offset),
        team_id=team_id,
        module_key=module,
        status=status,
        search=search,
    )
    return {"count": len(items), "items": items}


@app.get("/kb/{article_id}")
def get_kb(article_id: int) -> dict[str, Any]:
    """Inspect a single KB article in full."""
    settings = Settings.from_env()
    article = KBStore(settings.database_url).get_kb_article(article_id)
    if not article:
        raise HTTPException(status_code=404, detail=f"KB article #{article_id} not found")
    return article


@app.get("/triage-runs")
def list_triage_runs(limit: int = 20) -> dict[str, Any]:
    """Browse recent triage runs and generated internal log notes."""
    settings = Settings.from_env()
    items = KBStore(settings.database_url).list_triage_runs(limit=max(1, min(limit, 200)))
    return {"count": len(items), "items": items}


@app.get("/kb-gaps")
def list_kb_gaps(limit: int = 20) -> dict[str, Any]:
    """List pending KB/routing gaps discovered on closed tickets."""
    settings = Settings.from_env()
    items = KBStore(settings.database_url).list_pending_gaps(limit=max(1, min(limit, 200)))
    return {"count": len(items), "items": items}


@app.post("/webhooks/odoo/ticket-created")
async def odoo_ticket_created(
    request: Request,
    background_tasks: BackgroundTasks,
    x_webhook_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    """Acknowledge Odoo's ~1s outbound webhook immediately and triage in the background."""
    settings = Settings.from_env()
    _verify_webhook_secret(settings, x_webhook_secret)
    payload = await request.json()
    ticket_id = _extract_ticket_id(payload)
    if not ticket_id:
        raise HTTPException(status_code=400, detail="Missing ticket id in webhook payload")

    background_tasks.add_task(_run_triage_job, ticket_id)
    return {"accepted": True, "ticket_id": ticket_id}


@app.post("/webhooks/odoo/ticket-solved")
async def odoo_ticket_solved(
    request: Request,
    background_tasks: BackgroundTasks,
    x_webhook_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    """Acknowledge closed/solved ticket webhook and evaluate KB/routing gaps asynchronously."""
    settings = Settings.from_env()
    _verify_webhook_secret(settings, x_webhook_secret)
    payload = await request.json()
    ticket_id = _extract_ticket_id(payload)
    if not ticket_id:
        raise HTTPException(status_code=400, detail="Missing ticket id in webhook payload")

    background_tasks.add_task(_run_gap_job, ticket_id)
    return {"accepted": True, "ticket_id": ticket_id}


@app.post("/webhooks/gchat")
async def gchat_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Handle Google Chat @Agent mentions and interactive KB review card button clicks."""
    settings, _, odoo, ollama, store = _get_runtime()
    if not settings.gchat_enabled:
        return {"text": "Google Chat integration is disabled. Set GCHAT_ENABLED=true when ready."}

    event = await request.json()
    event_type = event.get("type", "")
    sender_email = ((event.get("user") or {}).get("email") or "").strip()

    if not verify_gchat_domain(sender_email, settings.gchat_allowed_domain):
        return {"text": "Unauthorized workspace domain."}

    if event_type == "CARD_CLICKED":
        action = event.get("action") or {}
        fn = action.get("actionMethodName") or ""
        params = {p["key"]: p["value"] for p in (action.get("parameters") or []) if "key" in p}
        gap_id = int(params.get("gap_id") or 0)
        if fn == "kb_gap_approve" and gap_id:
            row = store.set_gap_status(gap_id, "approved", sender_email or "unknown")
            if not row:
                return {"text": f"KB gap #{gap_id} not found."}
            if row["suggested_resolution"]:
                search_text = f"{row['suggested_title'] or ''}\n{row['suggested_resolution']}".strip()
                emb = ollama.embed(search_text)
                store.upsert_kb_article(
                    external_key=f"gap:{gap_id}",
                    title=row["suggested_title"] or f"KB Update (Ticket #{row['odoo_ticket_id']})",
                    problem_summary=row["suggested_title"] or "",
                    symptoms_keywords=[],
                    root_cause="",
                    resolution_steps=row["suggested_resolution"],
                    team_id=row["actual_team_id"],
                    team_name=None,
                    module_key=row["suggested_module"],
                    resolved_by_user_id=row["actual_user_id"],
                    resolved_by_name=None,
                    source_ticket_ids=[row["odoo_ticket_id"]],
                    status="approved",
                    search_text=search_text,
                    embedding=emb,
                )
            return {"text": f"Approved KB gap #{gap_id} (by {sender_email})."}
        if fn == "kb_gap_dismiss" and gap_id:
            store.set_gap_status(gap_id, "dismissed", sender_email or "unknown")
            return {"text": f"Dismissed KB gap #{gap_id} (by {sender_email})."}
        return {"text": "Unknown card action."}

    if event_type == "MESSAGE":
        raw_text = ((event.get("message") or {}).get("text") or "").strip()
        cmd, arg = parse_chat_command(raw_text)
        if cmd == "help":
            return {
                "text": (
                    "Available commands:\n"
                    "- `kb gaps` — list pending KB gap reviews\n"
                    "- `summarize #1234` — fetch ticket summary\n"
                    "- `re-triage #1234` — queue AI triage for a ticket\n"
                    "- `<any question>` — search approved/draft KB articles"
                )
            }
        if cmd == "gaps":
            gaps = store.list_pending_gaps(limit=10)
            if not gaps:
                return {"text": "No pending KB gaps right now."}
            lines = [
                f"- Gap #{g['id']} | Ticket #{g['odoo_ticket_id']} | {g['gap_type']} | {g['suggested_title']}"
                for g in gaps
            ]
            return {"text": "Pending KB gaps:\n" + "\n".join(lines)}
        if cmd == "triage":
            tid = int(arg)
            background_tasks.add_task(_run_triage_job, tid)
            return {"text": f"Queued triage for ticket #{tid}."}
        if cmd == "summarize":
            tid = int(arg)
            ticket = odoo.get_ticket(tid)
            if not ticket:
                return {"text": f"Ticket #{tid} not found."}
            return {
                "text": (
                    f"Ticket #{ticket.id}: *{ticket.name}*\n"
                    f"Team: {ticket.team_name or 'Unassigned'} | "
                    f"User: {ticket.user_name or 'Unassigned'} | "
                    f"Stage: {ticket.stage_name or 'Unknown'}"
                )
            }
        if cmd == "kb_search":
            emb = ollama.embed(arg)
            hits = store.hybrid_search(arg, emb, limit=3)
            if not hits:
                return {"text": "No matching KB articles found."}
            lines = [
                f"- *KB #{h.id}* ({h.status}): {h.title}\n  {h.resolution_steps[:250]}"
                for h in hits
            ]
            return {"text": "\n".join(lines)}

    return {"text": "OK"}
