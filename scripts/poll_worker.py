#!/usr/bin/env python3
"""Standalone polling worker for Odoo Helpdesk (no Odoo webhooks required).

Usage:
  python3 scripts/poll_worker.py           # continuous polling loop
  python3 scripts/poll_worker.py --once    # run one poll cycle and exit
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings, load_routing_config
from app.kb_store import KBStore
from app.odoo_client import OdooJSON2Client
from app.ollama_client import OllamaClient
from app.poller import poll_new_tickets, poll_solved_tickets

logger = logging.getLogger(__name__)
_STOP = False


def _handle_signal(signum, frame) -> None:
    global _STOP
    logger.info("Received signal %s; shutting down poller cleanly...", signum)
    _STOP = True


def _build_runtime():
    settings = Settings.from_env()
    routing = load_routing_config(settings.module_routing_file)
    odoo = OdooJSON2Client(
        base_url=settings.odoo_url,
        api_key=settings.odoo_api_key,
        database=settings.odoo_db,
        module_field=settings.odoo_module_field,
    )
    ollama = OllamaClient(
        base_url=settings.ollama_url,
        chat_model=settings.ollama_chat_model,
        embed_model=settings.ollama_embed_model,
        num_ctx=settings.ollama_num_ctx,
        timeout=settings.ollama_timeout_seconds,
    )
    store = KBStore(settings.database_url)
    return settings, routing, odoo, ollama, store


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll Odoo Helpdesk for new and solved tickets")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    settings = Settings.from_env()
    if not settings.poll_enabled and not args.once:
        logger.info("POLL_ENABLED=false; exiting poller.")
        return

    logger.info(
        "Starting Odoo poller (new=%ss, solved=%ss, dry_run=%s)",
        settings.poll_interval_seconds,
        settings.poll_solved_interval_seconds,
        settings.triage_dry_run,
    )

    last_solved_poll = 0.0
    while not _STOP:
        try:
            settings, routing, odoo, ollama, store = _build_runtime()
            new_stats = poll_new_tickets(
                settings=settings, routing=routing, odoo=odoo, ollama=ollama, store=store
            )
            if new_stats.get("triaged") or new_stats.get("failed") or "anchored_at" in new_stats:
                logger.info("New-ticket poll: %s", new_stats)

            now = time.monotonic()
            if args.once or (now - last_solved_poll) >= settings.poll_solved_interval_seconds:
                solved_stats = poll_solved_tickets(
                    settings=settings, routing=routing, odoo=odoo, ollama=ollama, store=store
                )
                if solved_stats.get("evaluated") or solved_stats.get("failed") or solved_stats.get("anchored"):
                    logger.info("Solved-ticket poll: %s", solved_stats)
                last_solved_poll = now
        except Exception:
            logger.exception("Poller cycle error")

        if args.once:
            break

        # Sleep in 1s chunks so SIGTERM stops promptly.
        for _ in range(max(1, settings.poll_interval_seconds)):
            if _STOP:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
