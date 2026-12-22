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


if __name__ == "__main__":
    unittest.main()
