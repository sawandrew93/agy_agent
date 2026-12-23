#!/usr/bin/env python3
"""Inspect ingested Knowledge Base articles, triage runs, and KB gaps in Postgres.

Examples:
  python3 scripts/inspect_kb.py                      # summary + latest 20 KB articles
  python3 scripts/inspect_kb.py --team-id 18         # filter by team ID
  python3 scripts/inspect_kb.py --search "bank"      # search title/content
  python3 scripts/inspect_kb.py --id 1               # show full KB article details
  python3 scripts/inspect_kb.py --triage-runs        # show recent generated log notes
  python3 scripts/inspect_kb.py --gaps               # show pending KB/routing gaps
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.kb_store import KBStore
from app.text_utils import html_to_text


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect ingested KB data in Postgres")
    parser.add_argument("--id", type=int, default=None, help="Show full details for one KB article ID")
    parser.add_argument("--team-id", type=int, default=None, help="Filter KB articles by team ID")
    parser.add_argument("--module", type=str, default=None, help="Filter KB articles by module_key")
    parser.add_argument("--status", choices=["draft", "approved", "archived"], default=None)
    parser.add_argument("--search", type=str, default=None, help="Case-insensitive text search")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--triage-runs", action="store_true", help="Show recent triage runs / generated notes")
    parser.add_argument("--gaps", action="store_true", help="Show pending KB gaps")
    args = parser.parse_args()

    settings = Settings.from_env()
    store = KBStore(settings.database_url)

    if args.id is not None:
        article = store.get_kb_article(args.id)
        if not article:
            print(f"KB article #{args.id} not found.")
            sys.exit(1)
        print(f"=== KB #{article['id']} [{article['status']}] ===")
        print(f"Title:        {article['title']}")
        print(f"Team:         {article['team_name'] or '-'} (id={article['team_id']})")
        print(f"Module:       {article['module_key'] or '-'}")
        print(f"Resolved by:  {article['resolved_by_name'] or '-'} (id={article['resolved_by_user_id']})")
        print(f"Tickets:      {article['source_ticket_ids']} (frequency={article['frequency']})")
        print(f"Keywords:     {', '.join(article['symptoms_keywords']) or '-'}")
        print(f"Resolved at:  {article['resolved_at'] or '-'}")
        print(f"\nProblem:\n{article['problem_summary']}")
        if article["root_cause"]:
            print(f"\nRoot Cause:\n{article['root_cause']}")
        print(f"\nResolution Steps:\n{article['resolution_steps']}")
        return

    if args.triage_runs:
        runs = store.list_triage_runs(limit=args.limit)
        print(f"=== Recent Triage Runs ({len(runs)}) ===")
        for r in runs:
            mode = "DRY_RUN" if r["dry_run"] else "POSTED"
            print(
                f"\nTicket #{r['odoo_ticket_id']} [{mode}] | {r['ticket_name']}\n"
                f"  method={r['routing_method']} module={r['detected_module'] or '-'} "
                f"team={r['predicted_team_id']} user={r['predicted_user_id']} "
                f"conf={r['confidence']:.0%} cited={r['cited_kb_ids']}\n"
                f"  note: {html_to_text(r['log_note_html'])[:400]}"
            )
        return

    if args.gaps:
        gaps = store.list_pending_gaps(limit=args.limit)
        print(f"=== Pending KB Gaps ({len(gaps)}) ===")
        for g in gaps:
            print(
                f"  gap_id={g['id']:<4} ticket=#{g['odoo_ticket_id']:<6} type={g['gap_type']:<12} "
                f"module={g['suggested_module'] or '-':<10} title={g['suggested_title']}"
            )
        return

    summary = store.get_kb_summary()
    print("=== KB Summary ===")
    print(f"  Articles: {summary['total_articles']} (representing {summary['total_tickets_represented']} tickets)")
    print(f"  By status: {summary['by_status']}")
    if summary["by_team"]:
        print("  By team:")
        for t in summary["by_team"]:
            print(f"    team_id={str(t['team_id']):<5} {t['team_name']}: {t['count']}")

    articles = store.list_kb_articles(
        limit=args.limit,
        team_id=args.team_id,
        module_key=args.module,
        status=args.status,
        search=args.search,
    )
    print(f"\n=== KB Articles (showing {len(articles)}) ===")
    for a in articles:
        print(
            f"  KB #{a['id']:<4} [{a['status']:<8}] team={str(a['team_name'] or '-'):<28} "
            f"tickets={a['source_ticket_ids']} freq={a['frequency']} | {a['title']}"
        )


if __name__ == "__main__":
    main()
