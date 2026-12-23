import json
import tempfile
import unittest
from pathlib import Path

from app.odoo_client import OdooJSON2Client
from app.schemas import ChatterMessage, Ticket
from app.ticket_transfer import (
    NO_MAIL_CONTEXT,
    check_target_safety,
    export_tickets_from_odoo,
    import_tickets_to_odoo,
)


class FakeExportOdoo:
    def __init__(self, *, read_only=True):
        self.read_only = read_only
        self.base_url = "https://prod.odoo.com"
        self.database = "prod_db"
        self.called_once = False

    def search_tickets(self, domain, *, limit=100, offset=0, order="id asc"):
        if self.called_once:
            return []
        self.called_once = True
        return [
            Ticket(
                id=101,
                name="Error for alice@customer.com",
                description="<p>Contact bob@customer.org for details</p>",
                team_id=18,
                team_name="ERP Support",
                user_id=5,
                user_name="Clara",
                partner_name="Alice Co",
                stage_id=4,
                stage_name="Closed",
                tag_names=["Urgent"],
                properties={"Module": "MM"},
                create_date="2026-06-01 09:00:00",
                write_date="2026-06-02 10:00:00",
            )
        ]

    def get_ticket_messages(self, ticket_id):
        return [
            ChatterMessage(
                id=900,
                body="<p>Replied to alice@customer.com with fix.</p>",
                message_type="comment",
                subtype_name="Discussions",
                is_internal_note=False,
                author_name="Clara",
                date="2026-06-02 09:50:00",
            )
        ]


class FakeTargetOdoo:
    def __init__(self, *, base_url="https://test.odoo.com", database="test_db", active_mail_servers=None):
        self.base_url = base_url
        self.database = database
        self.active_mail_servers = active_mail_servers or []
        self.writes = []
        self._next_id = 500

    def get_ticket_fields_metadata(self):
        return {
            "name": {"type": "char"},
            "description": {"type": "html"},
            "team_id": {"type": "many2one"},
            "stage_id": {"type": "many2one"},
            "tag_ids": {"type": "many2many"},
            "partner_id": {"type": "many2one"},
            "partner_email": {"type": "char"},
            "email_cc": {"type": "char"},
            "properties": {"type": "properties"},
        }

    def call(self, model, method, params=None, *, context=None):
        if method == "search_read":
            if model == "ir.mail_server":
                return self.active_mail_servers
            if model == "helpdesk.stage":
                return [{"id": 9, "name": "Closed"}]
            if model == "helpdesk.team":
                return [
                    {
                        "id": 2,
                        "name": "ERP Support",
                        "ticket_properties": [
                            {
                                "name": "hex_mod",
                                "type": "selection",
                                "string": "Module",
                                "selection": [["opt_mm", "MM"]],
                            }
                        ],
                    }
                ]
            if model == "helpdesk.tag":
                return [{"id": 7, "name": "Urgent"}]
            if model == "base.automation":
                return []
            return []
        if method == "fields_get":
            return {"name": {"type": "char"}}
        self.writes.append((model, method, params, context))
        if method == "create":
            new_id = self._next_id
            self._next_id += 1
            return [new_id]
        return 1

    def list_active_users(self):
        return []


class TicketTransferTests(unittest.TestCase):
    def test_export_refuses_non_read_only_client(self) -> None:
        with self.assertRaises(PermissionError):
            export_tickets_from_odoo(odoo=FakeExportOdoo(read_only=False))

    def test_export_redacts_emails_in_text_by_default(self) -> None:
        snap = export_tickets_from_odoo(odoo=FakeExportOdoo(read_only=True), team_ids=[18])
        self.assertEqual(snap["count"], 1)
        t = snap["tickets"][0]
        self.assertNotIn("alice@customer.com", t["name"])
        self.assertNotIn("bob@customer.org", t["description"])
        self.assertNotIn("alice@customer.com", t["messages"][0]["body"])
        self.assertIn("[EMAIL_REDACTED]", t["description"])

    def test_safety_blocks_same_source_and_target(self) -> None:
        target = FakeTargetOdoo(base_url="https://prod.odoo.com/", database="PROD_DB")
        with self.assertRaises(RuntimeError):
            check_target_safety(target, source_url="https://prod.odoo.com", source_db="prod_db")

    def test_safety_blocks_active_mail_server_by_default(self) -> None:
        target = FakeTargetOdoo(active_mail_servers=[{"id": 1, "name": "SMTP", "smtp_host": "smtp.real.com"}])
        with self.assertRaises(RuntimeError):
            check_target_safety(target, source_url="https://prod.odoo.com", source_db="prod_db")

    def test_import_suppresses_emails_maps_properties_and_is_idempotent(self) -> None:
        snap = export_tickets_from_odoo(odoo=FakeExportOdoo(read_only=True), team_ids=[18])
        target = FakeTargetOdoo()
        with tempfile.TemporaryDirectory() as tmp:
            map_file = Path(tmp) / "map.json"
            stats = import_tickets_to_odoo(payload=snap, target_odoo=target, map_file=map_file)
            self.assertEqual(stats["imported"], 1)
            self.assertEqual(stats["notes_posted"], 2)  # metadata note + 1 imported message

            # Ticket create cleared all recipient fields and passed NO_MAIL_CONTEXT
            model, method, params, ctx = target.writes[0]
            self.assertEqual((model, method), ("helpdesk.ticket", "create"))
            self.assertEqual(ctx, NO_MAIL_CONTEXT)
            vals = params["vals_list"][0]
            self.assertEqual(vals["team_id"], 2)
            self.assertEqual(vals["stage_id"], 9)
            self.assertEqual(vals["tag_ids"], [[6, 0, [7]]])
            self.assertIs(vals["partner_id"], False)
            self.assertIs(vals["partner_email"], False)
            self.assertIs(vals["email_cc"], False)
            self.assertEqual(vals["properties"], {"hex_mod": "opt_mm"})

            # Every message_post is mail.mt_note with NO_MAIL_CONTEXT
            for m, meth, p, c in target.writes[1:]:
                self.assertEqual((m, meth), ("helpdesk.ticket", "message_post"))
                self.assertEqual(p["subtype_xmlid"], "mail.mt_note")
                self.assertEqual(c, NO_MAIL_CONTEXT)

            # Re-running skips already-imported ticket
            stats2 = import_tickets_to_odoo(payload=snap, target_odoo=target, map_file=map_file)
            self.assertEqual(stats2["imported"], 0)
            self.assertEqual(stats2["skipped_existing"], 1)

    def test_dry_run_performs_zero_writes(self) -> None:
        snap = export_tickets_from_odoo(odoo=FakeExportOdoo(read_only=True), team_ids=[18])
        target = FakeTargetOdoo()
        with tempfile.TemporaryDirectory() as tmp:
            stats = import_tickets_to_odoo(
                payload=snap,
                target_odoo=target,
                map_file=Path(tmp) / "map.json",
                dry_run=True,
            )
            self.assertEqual(stats["imported"], 1)
            self.assertEqual(target.writes, [])

    def test_odoo_client_blocks_write_when_exporting(self) -> None:
        client = OdooJSON2Client(base_url="https://prod.odoo.com", api_key="k", read_only=True)
        with self.assertRaises(PermissionError):
            client.call("helpdesk.ticket", "create", {"vals_list": [{"name": "x"}]})


if __name__ == "__main__":
    unittest.main()
