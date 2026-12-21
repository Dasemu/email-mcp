import hashlib
import base64
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["MCP_PUBLIC_URL"] = "https://mcp.example.com/mcp/test"

from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import file_transfer as ft  # noqa: E402


class FakeMcp:
    def __init__(self):
        self.routes = []

    def custom_route(self, path, methods, **_):
        def deco(fn):
            self.routes.append(Route(path, fn, methods=methods))
            return fn
        return deco


def make_ctx(upload=True, download=True, state=None):
    settings = {}
    if upload:
        settings["upload"] = {}
    if download:
        settings["download"] = {}
    caps = SimpleNamespace(extensions={ft.FILES: settings})
    return SimpleNamespace(client_capabilities=caps, request_state=state)


class FileTransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ft.FileStore(directory=Path(self.tmp.name))
        mcp = FakeMcp()
        self.store.register_routes(mcp)
        self.client = TestClient(Starlette(routes=mcp.routes))
        self.args = {"path": "a.txt", "file": {"id": "f1", "name": "a.txt", "mimeType": "text/plain", "size": 5}}

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, args=None, **kw):
        result = self.store.request_upload(make_ctx(), "save", args or self.args, **kw)
        upload_id = result.request_state
        target = result.meta[ft.FILES]["uploads"][0]
        return upload_id, target

    def test_schema_marks_the_file_argument(self):
        schema = ft.file_schema(accept=["application/pdf"], max_size=10)
        self.assertEqual(schema["x-mcp-file"], {"accept": ["application/pdf"], "maxSize": 10})
        self.assertEqual(schema["required"], ["id", "mimeType", "size"])

    def test_declaration_is_read_per_call(self):
        self.assertTrue(ft.declared(make_ctx(), "upload"))
        self.assertFalse(ft.declared(make_ctx(upload=False), "upload"))
        self.assertFalse(ft.declared(SimpleNamespace(client_capabilities=None), "upload"))
        ctx = make_ctx()
        ctx.client_capabilities.extensions[ft.FILES]["revision"] = "9"
        self.assertFalse(ft.declared(ctx, "upload"))

    def test_full_upload_round_trip(self):
        upload_id, target = self.start()
        self.assertEqual(target["credentials"], "omit")
        self.assertTrue(target["url"].startswith("https://mcp.example.com/mcp/test/files/"))
        path = "/" + target["url"].split("/files/")[1]
        self.assertEqual(self.client.put(f"/files{path}", content=b"hello").status_code, 200)
        staged = self.store.finish_upload(make_ctx(state=upload_id), "save", self.args)
        self.assertEqual(staged.read_bytes(), b"hello")

    def test_wrong_size_is_rejected_and_nothing_is_staged(self):
        upload_id, target = self.start()
        response = self.client.put("/files/" + target["url"].split("/files/")[1], content=b"too long!")
        self.assertEqual(response.status_code, 400)
        with self.assertRaises(ft.FileTransferError):
            self.store.finish_upload(make_ctx(state=upload_id), "save", self.args)

    def test_second_call_must_match_and_is_single_use(self):
        upload_id, target = self.start()
        self.client.put("/files/" + target["url"].split("/files/")[1], content=b"hello")
        other = {**self.args, "path": "b.txt"}
        with self.assertRaises(ValueError):
            self.store.finish_upload(make_ctx(state=upload_id), "save", other)
        self.store.finish_upload(make_ctx(state=upload_id), "save", self.args)
        with self.assertRaises(ValueError):
            self.store.finish_upload(make_ctx(state=upload_id), "save", self.args)

    def test_digest_is_verified(self):
        digest = base64.urlsafe_b64encode(hashlib.sha256(b"hello").digest()).rstrip(b"=").decode()
        args = {**self.args, "file": {**self.args["file"], "digest": {"algorithm": "sha-256", "value": digest}}}
        upload_id, target = self.start(args)
        self.client.put("/files/" + target["url"].split("/files/")[1], content=b"HELLO")
        with self.assertRaises(ft.FileTransferError):
            self.store.finish_upload(make_ctx(state=upload_id), "save", args)

    def test_refusals(self):
        with self.assertRaises(ft.FileTransferError):
            self.store.request_upload(make_ctx(upload=False), "save", self.args)
        with self.assertRaises(ft.FileTransferError):
            self.store.request_upload(make_ctx(), "save", self.args, max_size=2)
        with self.assertRaises(ft.FileTransferError):
            self.store.request_upload(make_ctx(), "save", self.args, accept=["application/pdf"])
        empty = {**self.args, "file": {**self.args["file"], "size": 0}}
        self.assertIsNone(self.store.request_upload(make_ctx(), "save", empty))

    def test_unknown_or_replayed_put_is_404(self):
        self.assertEqual(self.client.put("/files/" + "a" * 43, content=b"x").status_code, 404)
        _, target = self.start()
        url = "/files/" + target["url"].split("/files/")[1]
        self.assertEqual(self.client.put(url, content=b"hello").status_code, 200)
        self.assertEqual(self.client.put(url, content=b"hello").status_code, 404)

    def test_download_target_and_range_get(self):
        source = Path(self.tmp.name) / "out.bin"
        source.write_bytes(bytes(range(200)))
        result = self.store.offer_download(make_ctx(), source, "out.bin", "application/octet-stream", delete_after=False)
        target = result.meta[ft.FILES]["downloads"][0]
        self.assertEqual((target["size"], target["credentials"]), (200, "omit"))
        self.assertNotIn(target["url"], result.content[0].text)
        url = "/files/" + target["url"].split("/files/")[1]
        self.assertEqual(self.client.get(url).content, bytes(range(200)))
        partial = self.client.get(url, headers={"Range": "bytes=10-19"})
        self.assertEqual((partial.status_code, partial.content), (206, bytes(range(10, 20))))

    def test_download_without_declaration_delivers_nothing(self):
        source = Path(self.tmp.name) / "x"
        source.write_bytes(b"x")
        result = self.store.offer_download(make_ctx(download=False), source, "x")
        self.assertIsNone(result.meta)
        self.assertIn("No file was delivered", result.content[0].text)

    def test_expired_download_is_gone(self):
        source = Path(self.tmp.name) / "x"
        source.write_bytes(b"x")
        result = self.store.offer_download(make_ctx(), source, "x")
        url = "/files/" + result.meta[ft.FILES]["downloads"][0]["url"].split("/files/")[1]
        for item in self.store.downloads.values():
            item.expires = time.time() - 1
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_link_upload_accepts_any_size_up_to_the_limit_and_is_single_use(self):
        info = self.store.reserve_upload(max_size=8)
        self.assertIn("/files/", info["upload_url"])
        path = "/files/" + info["upload_id"]
        self.assertEqual(self.client.put(path, content=b"123456789").status_code, 413)
        info = self.store.reserve_upload(max_size=8)
        path = "/files/" + info["upload_id"]
        with self.assertRaises(ft.FileTransferError):
            self.store.take_upload(info["upload_id"])  # nothing uploaded yet
        self.assertEqual(self.client.put(path, content=b"abc").status_code, 200)
        staged = self.store.take_upload(info["upload_id"])
        self.assertEqual(staged.read_bytes(), b"abc")
        with self.assertRaises(ft.FileTransferError):
            self.store.take_upload(info["upload_id"])

    def test_download_link(self):
        source = Path(self.tmp.name) / "d.bin"
        source.write_bytes(b"data")
        link = self.store.stage_download_link(source, "d.bin", "application/octet-stream", delete_after=False)
        self.assertEqual((link["size"], link["name"]), (4, "d.bin"))
        self.assertEqual(self.client.get("/files/" + link["download_url"].split("/files/")[1]).content, b"data")


if __name__ == "__main__":
    unittest.main()
