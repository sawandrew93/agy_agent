import json
import unittest

from app.odoo_client import OdooAPIError, OdooJSON2Client


class OdooClientTests(unittest.TestCase):
    def test_post_internal_note_uses_json2_and_mt_note(self) -> None:
        captured = {}

        def fake_post(url, headers, payload, timeout):
            captured["url"] = url
            captured["headers"] = headers
            captured["payload"] = payload
            return 200, json.dumps(555)

        client = OdooJSON2Client(
            base_url="https://example.odoo.com",
            api_key="secret-key",
            database="prod_db",
            post_fn=fake_post,
        )
        msg_id = client.post_internal_note(42, "<p>Internal note</p>")

        self.assertEqual(msg_id, 555)
        self.assertEqual(captured["url"], "https://example.odoo.com/json/2/helpdesk.ticket/message_post")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer secret-key")
        self.assertEqual(captured["headers"]["X-Odoo-Database"], "prod_db")
        self.assertEqual(captured["payload"]["subtype_xmlid"], "mail.mt_note")
        self.assertEqual(captured["payload"]["ids"], [42])

    def test_api_error_raises_on_http_4xx(self) -> None:
        def fake_post(url, headers, payload, timeout):
            return 403, json.dumps({"message": "Access denied"})

        client = OdooJSON2Client(base_url="https://example.odoo.com", api_key="bad", post_fn=fake_post)
        with self.assertRaises(OdooAPIError) as ctx:
            client.get_ticket(1)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_resolves_team_ticket_properties_and_module_label(self) -> None:
        def fake_post(url, headers, payload, timeout):
            if url.endswith("/helpdesk.team/search_read"):
                return 200, json.dumps(
                    [
                        {
                            "id": 19,
                            "ticket_properties": [
                                {"name": "sep1", "type": "separator", "string": "Ticket Information"},
                                {
                                    "name": "hex_dept",
                                    "type": "selection",
                                    "string": "Department Name",
                                    "selection": [["d1", "Consulting - ERP"]],
                                },
                                {
                                    "name": "hex_mod",
                                    "type": "selection",
                                    "string": "Module",
                                    "selection": [["m1", "MM"]],
                                },
                            ],
                        }
                    ]
                )
            if url.endswith("/helpdesk.ticket/read"):
                return 200, json.dumps(
                    [
                        {
                            "id": 9297,
                            "name": "PO issue",
                            "description": "",
                            "team_id": [19, "SAP S/4 Hana Public Cloud - MM"],
                            "user_id": [22, "Clara Mon"],
                            "tag_ids": [],
                            "properties": {"hex_dept": "d1", "hex_mod": "m1"},
                        }
                    ]
                )
            return 200, json.dumps([])

        client = OdooJSON2Client(base_url="https://example.odoo.com", api_key="k", post_fn=fake_post)
        ticket = client.get_ticket(9297)
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket.properties["Department Name"], "Consulting - ERP")
        self.assertEqual(ticket.properties["Module"], "MM")
        self.assertEqual(ticket.module_raw, "MM")

    def test_read_only_client_allows_reads_and_blocks_writes(self) -> None:
        called = []

        def fake_post(url, headers, payload, timeout):
            called.append(url)
            return 200, json.dumps([])

        client = OdooJSON2Client(
            base_url="https://prod.odoo.com",
            api_key="prod-key",
            database="prod_db",
            read_only=True,
            post_fn=fake_post,
        )
        client.search_tickets([["team_id", "=", 18]], limit=5)
        self.assertEqual(len(called), 1)
        self.assertTrue(called[0].endswith("/helpdesk.ticket/search_read"))

        for action in (
            lambda: client.post_internal_note(42, "<p>no</p>"),
            lambda: client.assign_ticket(42, team_id=18),
            lambda: client.assign_ticket(42, add_tag_name="AI-Triaged"),
            lambda: client.call("helpdesk.ticket", "write", {"ids": [42], "vals": {"name": "x"}}),
            lambda: client.call("helpdesk.ticket", "create", {"vals_list": [{"name": "x"}]}),
            lambda: client.call("helpdesk.ticket", "unlink", {"ids": [42]}),
        ):
            with self.assertRaises(PermissionError):
                action()
        # No write HTTP call was ever sent
        self.assertEqual(len(called), 1)


if __name__ == "__main__":
    unittest.main()
