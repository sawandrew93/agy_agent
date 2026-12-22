#!/usr/bin/env python3
"""Phase 1 CLI: ingest solved Odoo tickets into the unified Postgres + pgvector KB.

Usage:
  python3 scripts/ingest_tickets.py --max-tickets 200 --batch-size 25
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings, load_routing_config
from app.ingestion import ingest_solved_tickets
from app.kb_store import KBStore
from app.odoo_client import OdooJSON2Client
from app.ollama_client import OllamaClient


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest solved Odoo Helpdesk tickets into KB")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--max-tickets", type=int, default=200)
    parser.add_argument("--dedup-similarity", type=float, default=0.93)
    parser.add_argument("--reset-checkpoint", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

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

    stats = ingest_solved_tickets(
        odoo=odoo,
        ollama=ollama,
        store=store,
        routing=routing,
        solved_stages=settings.odoo_solved_stages,
        batch_size=args.batch_size,
        max_tickets=args.max_tickets,
        dedup_similarity=args.dedup_similarity,
        reset_checkpoint=args.reset_checkpoint,
    )
    print(f"Ingestion complete: {stats}")


if __name__ == "__main__":
    main()
