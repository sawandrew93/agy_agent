import unittest

from app.config import Settings
from app.poller import (
    NEW_TICKET_CHECKPOINT,
    SOLVED_TICKET_CHECKPOINT,
    poll_new_tickets,
    poll_solved_tickets,
)
from app.schemas import ChatterMessage, KBHit, ModuleRule, RoutingConfig, TeamInfo, Ticket, UserInfo


class FakeOdoo:
    def __init__(self, tickets, messages_by_id=None):
        self.tickets = list(tickets)
        self.messages_by_id = messages_by_id or {}
        self.domains_seen = []

    def search_tickets(self, domain, *, limit=100, offset=0, order="id asc"):
        self.domains_seen.append((domain, order, limit))
        # Minimal simulation of id desc / id > X / write_date queries used by poller tests
        if order == "id desc":
            return sorted(self.tickets, key=lambda t: t.id, reverse=True)[:limit]
        if domain and isinstance(domain[0], list) and domain[0][0] == "id" and domain[0][1] == ">":
            return [t for t in sorted(self.tickets, key=lambda x: x.id) if t.id > domain[0][2]][:limit]
        return sorted(self.tickets, key=lambda t: (t.write_date or "", t.id))[:limit]

    def get_ticket(self, ticket_id):
        for t in self.tickets:
            if t.id == ticket_id:
                return t
        return None

    def get_ticket_messages(self, ticket_id):
        return self.messages_by_id.get(ticket_id, [])

    def list_teams(self):
        return [TeamInfo(1, "ERP", [10])]

    def list_active_users(self):
        return [UserInfo(10, "Alice", True)]

    def count_open_tickets_by_user(self, user_ids, solved_stages):
        return {10: 0}

    def post_internal_note(self, ticket_id, body_html):
        return 900

    def assign_ticket(self, ticket_id, *, team_id=None, user_id=None, add_tag_name=None):
        pass


class FakeOllama:
    def __init__(self, chat_response=None):
        self.chat_response = chat_response or {
            "summary": "Summary",
            "kb_found": False,
            "suggested_steps": "",
            "missing_info_questions": [],
            "cited_kb_ids": [],
        }

    def embed(self, text):
        return [0.1, 0.2]

    def chat_json(self, system_prompt, user_prompt, json_schema):
        return self.chat_response


class FakeStore:
    def __init__(self):
        self.checkpoints = {}
        self.triage_runs = {}
        self.gaps = {}

    def get_checkpoint_state(self, source_name):
        return self.checkpoints.get(source_name)

    def update_checkpoint(self, source_name, last_ticket_id, total_ingested, *, last_write_date=None):
        prev = self.checkpoints.get(source_name) or {}
        self.checkpoints[source_name] = {
            "last_ticket_id": last_ticket_id,
            "total_ingested": total_ingested,
            "last_write_date": last_write_date if last_write_date is not None else prev.get("last_write_date"),
        }

    def has_triage_run(self, ticket_id):
        return ticket_id in self.triage_runs

    def get_triage_run(self, ticket_id):
        return self.triage_runs.get(ticket_id)

    def save_triage_run(self, result):
        self.triage_runs[result.ticket_id] = {
            "odoo_ticket_id": result.ticket_id,
            "detected_module": result.decision.detected_module,
            "predicted_team_id": result.decision.team_id,
            "predicted_user_id": result.decision.user_id,
            "cited_kb_ids": result.cited_kb_ids,
            "log_note_html": result.log_note_html,
            "posted_message_id": result.posted_message_id,
        }

    def hybrid_search(self, query_text, query_embedding, *, limit=8, module_key=None, team_id=None):
        return [KBHit(id=1, title="Test", problem_summary="", resolution_steps="Steps", module_key="module1", status="approved", score=0.1)]

    def has_kb_gap(self, ticket_id):
        return ticket_id in self.gaps

    def save_kb_gap(self, gap):
        self.gaps[gap.ticket_id] = gap
        return len(self.gaps)


class PollerTests(unittest.TestCase):
    def test_first_run_anchors_without_triaging_backlog(self) -> None:
        settings = Settings(triage_dry_run=True)
        routing = RoutingConfig(modules={"module1": ModuleRule("module1", "Module 1", [], team_id=1, user_id=10)})
        odoo = FakeOdoo([Ticket(id=50, name="Old"), Ticket(id=100, name="Latest")])
        store = FakeStore()

        stats = poll_new_tickets(settings=settings, routing=routing, odoo=odoo, ollama=FakeOllama(), store=store)
        self.assertEqual(stats["anchored_at"], 100)
        self.assertEqual(stats["triaged"], 0)
        self.assertEqual(store.checkpoints[NEW_TICKET_CHECKPOINT]["last_ticket_id"], 100)
        self.assertEqual(store.triage_runs, {})

    def test_second_run_triages_only_new_tickets(self) -> None:
        settings = Settings(triage_dry_run=True)
        routing = RoutingConfig(modules={"module1": ModuleRule("module1", "Module 1", [], team_id=1, user_id=10)})
        odoo = FakeOdoo([Ticket(id=100, name="Old"), Ticket(id=101, name="New mod1", module_raw="module1")])
        store = FakeStore()
        store.update_checkpoint(NEW_TICKET_CHECKPOINT, 100, 0)

        stats = poll_new_tickets(settings=settings, routing=routing, odoo=odoo, ollama=FakeOllama(), store=store)
        self.assertEqual(stats["triaged"], 1)
        self.assertIn(101, store.triage_runs)
        self.assertNotIn(100, store.triage_runs)
        self.assertEqual(store.checkpoints[NEW_TICKET_CHECKPOINT]["last_ticket_id"], 101)

    def test_solved_poller_anchors_then_evaluates_triaged_ticket(self) -> None:
        settings = Settings(triage_dry_run=True)
        routing = RoutingConfig(modules={"module1": ModuleRule("module1", "Module 1", [], team_id=1, user_id=10)})
        t = Ticket(id=101, name="Fixed", team_id=1, user_id=10, stage_name="Solved", write_date="2026-12-22 15:00:00")
        msgs = {101: [ChatterMessage(id=910, body="Human fix steps", message_type="comment", is_internal_note=False, author_name="Alice")]}
        odoo = FakeOdoo([t], messages_by_id=msgs)
        store = FakeStore()

        first = poll_solved_tickets(settings=settings, routing=routing, odoo=odoo, ollama=FakeOllama(), store=store)
        self.assertEqual(first["anchored"], 1)
        self.assertIn(SOLVED_TICKET_CHECKPOINT, store.checkpoints)

        store.triage_runs[101] = {
            "odoo_ticket_id": 101,
            "detected_module": "module1",
            "predicted_team_id": 1,
            "predicted_user_id": 10,
            "cited_kb_ids": [],
            "log_note_html": "<p>No KB found</p>",
            "posted_message_id": 900,
        }
        gap_ollama = FakeOllama(
            {
                "gap_type": "KB_MISSING",
                "ai_note_summary": "No KB",
                "human_reply_summary": "Human fix",
                "suggested_title": "Fix title",
                "suggested_resolution": "Human fix steps",
                "suggested_module": "module1",
            }
        )
        second = poll_solved_tickets(settings=settings, routing=routing, odoo=odoo, ollama=gap_ollama, store=store)
        self.assertEqual(second["evaluated"], 1)
        self.assertEqual(store.gaps[101].gap_type, "KB_MISSING")


if __name__ == "__main__":
    unittest.main()
