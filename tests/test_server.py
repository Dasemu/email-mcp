import base64
import email
import os
import unittest
from unittest import mock

os.environ.setdefault("IMAP_HOST", "imap.example.com")
os.environ.setdefault("SMTP_HOST", "smtp.example.com")
os.environ.setdefault("EMAIL_ACCOUNTS", '{"info@example.com": "pw"}')
os.environ.setdefault("EMAIL_DISPLAY_NAMES", '{"info@example.com": "Example Team"}')

import server  # noqa: E402

ORIGINAL = (
    b"From: Ana <ana@client.com>\r\n"
    b"To: info@example.com, bob@client.com\r\n"
    b"Cc: carla@client.com\r\n"
    b"Subject: Presupuesto\r\n"
    b"Message-ID: <orig-1@client.com>\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n\r\n"
    b"<html><head><style>p{}</style></head><body><p>Hola</p><p>Mira <a href='https://x.com/p'>esto</a></p></body></html>"
)


class FakeSMTP:
    sent = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, *a):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        FakeSMTP.sent.append((msg, to_addrs))


class FakeIMAP:
    appended = []
    stored = []

    def __init__(self, *a, **k):
        pass

    def login(self, *a):
        pass

    def logout(self):
        pass

    def select(self, *a, **k):
        return "OK", [b"1"]

    def list(self):
        return "OK", [b'(\\HasNoChildren \\Sent) "/" "Enviados"', b'(\\HasNoChildren) "/" "INBOX"']

    def append(self, folder, flags, date, data):
        FakeIMAP.appended.append((folder, data))
        return "OK", []

    def uid(self, cmd, *args):
        if cmd == "fetch":
            return "OK", [(b"1 (BODY[] {10}", ORIGINAL), b")"]
        if cmd == "STORE":
            FakeIMAP.stored.append(args)
            return "OK", []
        if cmd == "search":
            FakeIMAP.stored.append(("search",) + args)
            return "OK", [b"1"]
        return "OK", []


class EmailTests(unittest.TestCase):
    def setUp(self):
        FakeSMTP.sent.clear()
        FakeIMAP.appended.clear()
        FakeIMAP.stored.clear()
        self.patches = [mock.patch.object(server.smtplib, "SMTP_SSL", FakeSMTP),
                        mock.patch.object(server.imaplib, "IMAP4_SSL", FakeIMAP)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_html_email_with_attachment_and_sent_copy(self):
        out = server.send_email("info@example.com", "a@x.com, b@x.com", "Informe",
                                html_body="<h1>Semana</h1><p>Todo bien</p>", bcc="c@x.com",
                                attachments=[{"base64": base64.b64encode(b"%PDF-1").decode(), "filename": "informe.pdf"}])
        msg, rcpts = FakeSMTP.sent[0]
        self.assertEqual(rcpts, ["a@x.com", "b@x.com", "c@x.com"])
        self.assertNotIn("Bcc", msg)
        self.assertEqual(msg["From"], "Example Team <info@example.com>")
        self.assertTrue(msg["Message-ID"].endswith("@example.com>"))
        self.assertIsNotNone(msg["Date"])
        types = [p.get_content_type() for p in msg.walk()]
        self.assertIn("text/plain", types)
        self.assertIn("text/html", types)
        self.assertIn("application/pdf", types)
        plain = msg.get_body(("plain",)).get_content()
        self.assertIn("Semana", plain)
        self.assertNotIn("<h1>", plain)
        self.assertEqual(out["saved_to"], "Enviados")
        self.assertEqual(FakeIMAP.appended[0][0], '"Enviados"')

    def test_attachment_from_url(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = b"\x89PNG"
        resp.headers.get_content_type.return_value = "image/png"
        with mock.patch.object(server.urllib.request, "urlopen", return_value=resp):
            server.send_email("info@example.com", "a@x.com", "img", body="ver adjunto",
                              attachments=[{"url": "https://cdn.x.com/m/slide-1.png?sig=abc"}], save_to_sent=False)
        msg, _ = FakeSMTP.sent[0]
        att = [p for p in msg.walk() if p.get_filename()][0]
        self.assertEqual(att.get_filename(), "slide-1.png")
        self.assertEqual(att.get_content_type(), "image/png")

    def test_reply_all_threads_and_skips_own_address(self):
        server.reply_email("info@example.com", "INBOX", "1", body="Gracias", reply_all=True, save_to_sent=False)
        msg, rcpts = FakeSMTP.sent[0]
        self.assertEqual(msg["Subject"], "Re: Presupuesto")
        self.assertEqual(msg["In-Reply-To"], "<orig-1@client.com>")
        self.assertEqual(msg["References"], "<orig-1@client.com>")
        self.assertEqual(rcpts, ["ana@client.com", "bob@client.com", "carla@client.com"])
        self.assertIn(("1", "+FLAGS", "(\\Answered)"), FakeIMAP.stored)

    def test_get_email_converts_html_only_body(self):
        out = server.get_email("info@example.com", "INBOX", "1")
        self.assertEqual(out["message_id"], "<orig-1@client.com>")
        self.assertIn("Hola", out["body"])
        self.assertIn("esto (https://x.com/p)", out["body"])
        self.assertNotIn("p{}", out["body"])

    def test_search_quotes_query_and_combines_filters(self):
        server.search_emails("info@example.com", query='x" OR ALL "', from_address="ana@client.com",
                             since="2026-12-01", unread_only=True)
        search = [s for s in FakeIMAP.stored if s[0] == "search"][0]
        self.assertEqual(search[1:], ("CHARSET", "UTF-8", "TEXT", '"x\\" OR ALL \\""',
                                      "FROM", '"ana@client.com"', "SINCE", "01-Dec-2026", "UNSEEN"))
        with self.assertRaises(ValueError):
            server.search_emails("info@example.com")

    def test_requires_a_body(self):
        with self.assertRaises(ValueError):
            server.send_email("info@example.com", "a@x.com", "vacio")

    def test_send_email_with_file_stages_the_upload_then_attaches_it(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        import file_transfer as ft

        os.environ["MCP_PUBLIC_URL"] = "https://mcp.example.com/mcp/mail"
        caps = SimpleNamespace(extensions={ft.FILES: {"upload": {}, "download": {}}})
        attachment = {"id": "f1", "name": "offer.pdf", "mimeType": "application/pdf", "size": 4}
        with tempfile.TemporaryDirectory() as tmp:
            server.files = ft.FileStore(directory=Path(tmp))
            kwargs = dict(account="info@example.com", to="ana@client.com", subject="Offer", attachment=attachment, body="Hi")
            first = server.send_email_with_file(ctx=SimpleNamespace(client_capabilities=caps, request_state=None), **kwargs)
            self.assertEqual(FakeSMTP.sent, [])
            upload_id = first.request_state
            (Path(tmp) / f"up-{upload_id}").write_bytes(b"%PDF")
            server.files.uploads[upload_id].received = True
            out = server.send_email_with_file(ctx=SimpleNamespace(client_capabilities=caps, request_state=upload_id), **kwargs)
        self.assertEqual(out["sent_to"], ["ana@client.com"])
        msg, _ = FakeSMTP.sent[-1]
        part = [p for p in msg.iter_attachments()][0]
        self.assertEqual((part.get_filename(), part.get_content_type(), part.get_payload(decode=True)), ("offer.pdf", "application/pdf", b"%PDF"))

    def test_attachment_from_upload_id(self):
        import tempfile
        from pathlib import Path

        import file_transfer as ft

        os.environ["MCP_PUBLIC_URL"] = "https://mcp.example.com/mcp/mail"
        with tempfile.TemporaryDirectory() as tmp:
            server.files = ft.FileStore(directory=Path(tmp))
            info = server.create_upload_url()
            (Path(tmp) / f"up-{info['upload_id']}").write_bytes(b"%PDF")
            server.files.uploads[info["upload_id"]].received = True
            out = server.send_email("info@example.com", "ana@client.com", "Offer", body="Hi",
                                    attachments=[{"upload_id": info["upload_id"], "filename": "offer.pdf"}])
        self.assertEqual(out["sent_to"], ["ana@client.com"])
        part = list(FakeSMTP.sent[-1][0].iter_attachments())[0]
        self.assertEqual((part.get_filename(), part.get_payload(decode=True)), ("offer.pdf", b"%PDF"))


if __name__ == "__main__":
    unittest.main()
