import unittest

from app.router import detect_modules, route_ticket
from app.schemas import KBHit, KeywordOverride, ModuleRule, RoutingConfig, TeamInfo, Ticket, UserInfo


class FakeOllama:
    def __init__(self, response: dict) -> None:
        self.response = response
        self.calls = 0

    def chat_json(self, system_prompt, user_prompt, json_schema):
        self.calls += 1
        return self.response


class RouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.routing = RoutingConfig(
            modules={
                "module1": ModuleRule("module1", "Module 1", ["mod1", "inventory"], team_id=1, user_id=10, backup_user_id=11),
                "module2": ModuleRule("module2", "Module 2", ["mod2", "payroll"], team_id=2, user_id=20),
            },
            keyword_overrides=[
                KeywordOverride("Security", ["data breach", "phishing"], team_id=9, user_id=90),
            ],
        )
        self.teams = [
            TeamInfo(1, "ERP Ops", [10, 11]),
            TeamInfo(2, "HR Ops", [20, 21]),
            TeamInfo(9, "Security", [90]),
        ]
        self.users = [
            UserInfo(10, "User One", True),
            UserInfo(11, "Backup One", True),
            UserInfo(20, "User Two", True),
            UserInfo(21, "User Two B", True),
            UserInfo(90, "Sec Lead", True),
        ]

    def test_module_field_routes_deterministically_without_llm(self) -> None:
        ticket = Ticket(id=1, name="Stock error", description="Cannot validate", module_raw="module1")
        ollama = FakeOllama({"team_id": 2, "user_id": 20, "confidence": 0.99, "reason": "unused"})
        decision = route_ticket(
            ticket, routing=self.routing, kb_hits=[], teams=self.teams, active_users=self.users, ollama_client=ollama
        )
        self.assertEqual(decision.routing_method, "module_rule")
        self.assertEqual(decision.team_id, 1)
        self.assertEqual(decision.user_id, 10)
        self.assertEqual(decision.detected_module, "module1")
        self.assertEqual(ollama.calls, 0)

    def test_module_rule_uses_backup_when_primary_inactive(self) -> None:
        inactive_users = [u for u in self.users if u.id != 10]
        ticket = Ticket(id=2, name="Need help with mod1", description="Adjust qty")
        decision = route_ticket(
            ticket, routing=self.routing, kb_hits=[], teams=self.teams, active_users=inactive_users
        )
        self.assertEqual(decision.routing_method, "module_rule")
        self.assertEqual(decision.user_id, 11)

    def test_keyword_override_takes_precedence(self) -> None:
        ticket = Ticket(id=3, name="Phishing attempt in mod1", module_raw="module1")
        decision = route_ticket(
            ticket, routing=self.routing, kb_hits=[], teams=self.teams, active_users=self.users
        )
        self.assertEqual(decision.routing_method, "keyword_override")
        self.assertEqual(decision.team_id, 9)
        self.assertEqual(decision.user_id, 90)

    def test_fallback_runs_only_when_no_module(self) -> None:
        ticket = Ticket(id=4, name="Printing issue", description="PDF report looks misaligned")
        hits = [
            KBHit(
                id=101,
                title="PDF font fix",
                problem_summary="Misaligned report",
                resolution_steps="Reset paper format",
                team_id=2,
                resolved_by_user_id=21,
                score=0.05,
                status="approved",
            )
        ]
        ollama = FakeOllama({"team_id": 2, "user_id": 21, "confidence": 0.88, "reason": "Best match"})
        decision = route_ticket(
            ticket, routing=self.routing, kb_hits=hits, teams=self.teams, active_users=self.users, ollama_client=ollama
        )
        self.assertEqual(decision.routing_method, "historical_ai")
        self.assertEqual(decision.team_id, 2)
        self.assertEqual(decision.user_id, 21)
        self.assertEqual(ollama.calls, 1)

    def test_fallback_low_confidence_assigns_team_only(self) -> None:
        ticket = Ticket(id=5, name="Strange error", description="Help")
        hits = [
            KBHit(
                id=102,
                title="Misc error",
                problem_summary="",
                resolution_steps="Check logs",
                team_id=2,
                resolved_by_user_id=20,
                score=0.03,
            )
        ]
        ollama = FakeOllama({"team_id": 2, "user_id": 20, "confidence": 0.45, "reason": "Unclear"})
        decision = route_ticket(
            ticket,
            routing=self.routing,
            kb_hits=hits,
            teams=self.teams,
            active_users=self.users,
            ollama_client=ollama,
            min_confidence=0.70,
        )
        self.assertEqual(decision.team_id, 2)
        self.assertIsNone(decision.user_id)

    def test_ambiguous_multiple_modules_falls_back(self) -> None:
        ticket = Ticket(id=6, name="Issue touching inventory and payroll", description="")
        self.assertEqual(detect_modules(ticket, self.routing), ["module1", "module2"])
        hits = [
            KBHit(id=103, title="Cross module", problem_summary="", resolution_steps="Check", team_id=1, resolved_by_user_id=10, score=0.04)
        ]
        ollama = FakeOllama({"team_id": 1, "user_id": 10, "confidence": 0.80, "reason": "Primary ERP"})
        decision = route_ticket(
            ticket, routing=self.routing, kb_hits=hits, teams=self.teams, active_users=self.users, ollama_client=ollama
        )
        self.assertEqual(decision.routing_method, "historical_ai")
        self.assertEqual(decision.matched_modules, ["module1", "module2"])

    def test_allows_active_user_outside_incomplete_team_member_ids_by_default(self) -> None:
        # Mirrors real Odoo setup where team_id=19 only lists admin [2] in member_ids
        teams = [TeamInfo(19, "SAP S/4 Hana Public Cloud - MM", [2])]
        users = [UserInfo(2, "Admin", True), UserInfo(22, "Clara Mon", True)]
        routing = RoutingConfig(
            modules={"mm": ModuleRule("mm", "MM", ["material management"], team_id=19, user_id=22)}
        )
        ticket = Ticket(id=7, name="PO issue in MM", description="")
        decision = route_ticket(ticket, routing=routing, kb_hits=[], teams=teams, active_users=users)
        self.assertEqual(decision.team_id, 19)
        self.assertEqual(decision.user_id, 22)

        strict = route_ticket(
            ticket,
            routing=routing,
            kb_hits=[],
            teams=teams,
            active_users=users,
            enforce_team_membership=True,
        )
        self.assertEqual(strict.team_id, 19)
        self.assertIsNone(strict.user_id)


if __name__ == "__main__":
    unittest.main()
