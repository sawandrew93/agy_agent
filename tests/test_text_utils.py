import unittest

from app.text_utils import clean_ticket_text, escape_html, redact_sensitive, strip_email_noise


class TextUtilsTests(unittest.TestCase):
    def test_clean_ticket_text_strips_html_and_quotes(self) -> None:
        raw = """
        <div><p>Hello team,</p><p>Invoice INV-102 fails to post.</p>
        <p>On Mon, Jan 1, 2026 John wrote:</p>
        <p>&gt; old message</p></div>
        """
        cleaned = clean_ticket_text(raw)
        self.assertIn("Invoice INV-102 fails to post.", cleaned)
        self.assertNotIn("old message", cleaned)
        self.assertNotIn("<p>", cleaned)

    def test_strip_email_signature(self) -> None:
        text = "The inventory adjustment button throws error 403 when confirming.\n\nBest regards,\nJane Doe"
        self.assertEqual(
            strip_email_noise(text),
            "The inventory adjustment button throws error 403 when confirming.",
        )

    def test_redact_sensitive(self) -> None:
        text = "Contact john@example.com or +95 9 12345678. api_key=sk-1234567890"
        redacted = redact_sensitive(text)
        self.assertNotIn("john@example.com", redacted)
        self.assertNotIn("12345678", redacted)
        self.assertNotIn("sk-1234567890", redacted)
        self.assertIn("[EMAIL]", redacted)
        self.assertIn("[PHONE]", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_escape_html(self) -> None:
        self.assertEqual(escape_html('<script>"x"</script>'), "&lt;script&gt;&quot;x&quot;&lt;/script&gt;")


if __name__ == "__main__":
    unittest.main()
