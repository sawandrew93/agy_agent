import unittest

from app.config import Settings
from app.gap_loop import evaluate_closed_ticket
from app.gchat import build_kb_gap_card, parse_chat_command
from app.schemas import ChatterMessage, GapResult, KBHit, ModuleRule, RoutingConfig, TeamInfo, Ticket, UserInfo
from app.triage import triage_ticket


class FakeOdoo:
    def __init__(self, ticket: Ticket, messages=None):
        self.ticket = ticket
        self.messages = messages or []
        self.posted_notes = []
        self.assignments = []

    def get_ticket(self, ticket_id):
        return self.ticket if self.ticket.id == ticket_id else None

    def get_ticket_messages(self, ticket_id):
        return self.messages

    def list_teams(self):
        return [TeamInfo(1, "ERP", [10])]

    def list_active_users(self):
        return [UserInfo(10, "Alice", True)]

    def count_open_tickets_by_user(self, user_ids, solved_stages):
        return {10: 2}

    def post_internal_note(self, ticket_id, body_html):
        self.posted_notes.append((ticket_id, body_html))
        return 900

    def assign_ticket(self, ticket_id, *, team_id=None, user_id=None, add_tag_name=None):
        self.assignments.append((ticket_id, team_id, user_id, add_tag_name))


class FakeOllama:
    def __init__(self, chat_response):
        self.chat_response = chat_response

    def embed(self, text):
        return [0.1, 0.2]

    def chat_json(self, system_prompt, user_prompt, json_schema):
        return self.chat_response


class FakeStore:
    def __init__(self, kb_hits=None, triage_run=None):
        self.kb_hits = kb_hits or []
        self.triage_run = triage_run
        self.saved_triage = []
        self.saved_gaps = []

    def has_triage_run(self, ticket_id):
        return False

    def hybrid_search(self, query_text, query_embedding, *, limit=8, module_key=None, team_id=None):
        return self.kb_hits

    def save_triage_run(self, result):
        self.saved_triage.append(result)

    def get_triage_run(self, ticket_id):
        return self.triage_run

    def save_kb_gap(self, gap):
        self.saved_gaps.append(gap)
        return 1


class TriageAndGapTests(unittest.TestCase):
    def test_triage_dry_run_skips_odoo_writes(self) -> None:
        settings = Settings(triage_dry_run=True, auto_assign_team=True, auto_assign_user=True)
        routing = RoutingConfig(modules={"module1": ModuleRule("module1", "Module 1", [], team_id=1, user_id=10)})
        odoo = FakeOdoo(Ticket(id=7, name="Mod1 error", description="<p>Broken</p>", module_raw="module1"))
        ollama = FakeOllama(
            {
                "summary": "Module 1 error",
                "kb_found": True,
                "suggested_steps": "Step 1: Clear cache.",
                "missing_info_questions": ["Which warehouse?"],
                "cited_kb_ids": [55, 999],  # 999 should be filtered out
            }
        )
        store = FakeStore(
            kb_hits=[
                KBHit(id=55, title="Clear cache fix", problem_summary="", resolution_steps="Clear cache", module_key="module1", status="approved", score=0.1)
            ]
        )

        result = triage_ticket(7, settings=settings, routing=routing, odoo=odoo, ollama=ollama, store=store)
        self.assertEqual(result.decision.routing_method, "module_rule")
        self.assertEqual(result.cited_kb_ids, [55])
        self.assertEqual(odoo.posted_notes, [])
        self.assertEqual(odoo.assignments, [])
        self.assertEqual(len(store.saved_triage), 1)
        self.assertIn("KB #55", result.log_note_html)
        self.assertNotIn("999", result.log_note_html)

    def test_gap_loop_detects_kb_missing_and_builds_card(self) -> None:
        routing = RoutingConfig(modules={"module1": ModuleRule("module1", "Module 1", [], team_id=1, user_id=10)})
        ticket = Ticket(id=7, name="Mod1 error", team_id=1, user_id=10)
        messages = [
            ChatterMessage(id=900, body="AI note", message_type="comment", is_internal_note=True),
            ChatterMessage(id=905, body="Restart queue worker and retry.", message_type="comment", is_internal_note=False, author_name="Alice"),
        ]
        odoo = FakeOdoo(ticket, messages=messages)
        ollama = FakeOllama(
            {
                "gap_type": "KB_MISSING",
                "ai_note_summary": "No KB hit",
                "human_reply_summary": "Restarted queue worker",
                "suggested_title": "Queue worker stuck in Module 1",
                "suggested_resolution": "Restart queue worker and retry.",
                "suggested_module": "module1",
            }
        )
        store = FakeStore(
            triage_run={
                "odoo_ticket_id": 7,
                "detected_module": "module1",
                "predicted_team_id": 1,
                "predicted_user_id": 10,
                "cited_kb_ids": [],
                "log_note_html": "<p>No KB found</p>",
                "posted_message_id": 900,
            }
        )
        gap = evaluate_closed_ticket(7, odoo=odoo, ollama=ollama, store=store, routing=routing)
        self.assertIsNotNone(gap)
        self.assertEqual(gap.gap_type, "KB_MISSING")
        card = build_kb_gap_card(12, gap, odoo_url="https://example.odoo.com")
        self.assertIn("cardsV2", card)
        self.assertEqual(parse_chat_command("@Agent re-triage #123"), ("triage", "123"))
        self.assertEqual(parse_chat_command("@Agent kb gaps"), ("gaps", ""))


if __name__ == "__main__":
    unittest.main()
