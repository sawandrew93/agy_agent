import unittest

from app.ingestion import build_ingestion_domain, ingest_solved_tickets
from app.schemas import RoutingConfig, Ticket


class FakeOdoo:
    def __init__(self, tickets):
        self.tickets = tickets
        self.domains = []
        self.last_domain = None

    def search_tickets(self, domain, *, limit=100, offset=0, order="id asc"):
        self.domains.append(domain)
        self.last_domain = domain
        min_id = 0
        for clause in domain:
            if isinstance(clause, list) and len(clause) == 3 and clause[0] == "id" and clause[1] == ">":
                min_id = clause[2]
        return [t for t in self.tickets if t.id > min_id][:limit]

    def get_ticket_messages(self, ticket_id):
        return []


class FakeOllama:
    def chat_json(self, system_prompt, user_prompt, schema):
        return {
            "is_reusable": True,
            "title": "Fix PO error",
            "problem_summary": "PO blocked",
            "symptoms_keywords": ["PO"],
            "root_cause": "Config",
            "resolution_steps": "Re-save config",
            "module_hint": None,
        }

    def embed(self, text):
        return [0.1, 0.2]


class FakeStore:
    def __init__(self):
        self.checkpoint_updated = False
        self.upserted_keys = []

    def get_checkpoint(self, source_name):
        return 50

    def update_checkpoint(self, source_name, last_ticket_id, total_ingested):
        self.checkpoint_updated = True

    def find_near_duplicate(self, embedding, *, module_key=None, min_cosine_similarity=0.92):
        return None

    def upsert_kb_article(self, **kwargs):
        self.upserted_keys.append(kwargs["external_key"])
        return len(self.upserted_keys)


class IngestionFilterTests(unittest.TestCase):
    def test_build_ingestion_domain_with_team_dates_and_tickets(self) -> None:
        domain = build_ingestion_domain(
            last_id=10,
            solved_stages=["Closed"],
            team_ids=[18, 19],
            date_from="2026-01-01",
            date_to="2026-06-30",
            date_field="create_date",
            ticket_ids=[100, 101],
        )
        self.assertIn(["id", ">", 10], domain)
        self.assertIn(["id", "in", [100, 101]], domain)
        self.assertIn(["stage_id.name", "in", ["Closed"]], domain)
        self.assertIn(["team_id", "in", [18, 19]], domain)
        self.assertIn(["create_date", ">=", "2026-01-01 00:00:00"], domain)
        self.assertIn(["create_date", "<=", "2026-06-30 23:59:59"], domain)

    def test_invalid_date_field_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_ingestion_domain(date_field="bad_field")

    def test_filtered_dry_run_does_not_touch_checkpoint(self) -> None:
        odoo = FakeOdoo([Ticket(id=99, name="Sample closed ticket", team_id=18, team_name="Odoo", stage_name="Closed")])
        store = FakeStore()
        stats = ingest_solved_tickets(
            odoo=odoo,
            ollama=None,
            store=store,
            routing=RoutingConfig(),
            solved_stages=["Closed"],
            team_ids=[18],
            date_from="2026-01-01",
            dry_run=True,
            max_tickets=5,
        )
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["ingested"], 0)
        self.assertFalse(store.checkpoint_updated)
        self.assertIn(["id", ">", 0], odoo.domains[0])
        self.assertIn(["team_id", "in", [18]], odoo.domains[0])

    def test_external_key_prefix_namespaces_imported_tickets(self) -> None:
        odoo = FakeOdoo([Ticket(id=7, name="Prod ticket", team_id=18, team_name="ERP", stage_name="Closed")])
        store = FakeStore()
        stats = ingest_solved_tickets(
            odoo=odoo,
            ollama=FakeOllama(),
            store=store,
            routing=RoutingConfig(),
            solved_stages=["Closed"],
            team_ids=[18],
            external_key_prefix="prod",
            max_tickets=5,
        )
        self.assertEqual(stats["ingested"], 1)
        self.assertEqual(store.upserted_keys, ["prod:7"])
        self.assertFalse(store.checkpoint_updated)


if __name__ == "__main__":
    unittest.main()
