"""Attachment storage and wire tests with synthetic bytes; no real Feishu."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from tools.codex_assets.feishu_codex_bot import StateStore
from tools.codex_assets.feishu_engineering_agent.service import LinkContextService
from tools.codex_assets.feishu_engineering_agent.models import InboundEvent
from tools.codex_assets.feishu_engineering_agent import attachments as files


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = StateStore(Path(temporary.name) / "state.sqlite3")
        self.service = LinkContextService(self.store)
        self.files = files.AttachmentStore(self.store)
        self.event = InboundEvent("feishu_message", "tenant", "chat", "owner", "om_file", "附件")
        self.topic = "root:om_file"
        self.allowed = frozenset(("repo", "other"))
        self.resource = files.parse_attachment("file", '{"file_key":"file_fixture","file_name":"runtime.log"}')
        self.payload = b"fixture log\n"
        self.downloads = []

    @contextlib.contextmanager
    def download(self, mid, resource):
        self.downloads.append((mid, resource.key))
        yield io.BytesIO(self.payload)

    def receive(self):
        return self.files.receive(self.event, self.topic, self.allowed, True,
                                  self.resource, self.download)

    def context(self, db):
        return db.execute("SELECT context_id FROM engineering_contexts WHERE topic=?",
                          (self.topic,)).fetchone()[0]

    def test_filename_and_key_are_not_paths(self):
        for raw in ('{"file_key":"a/../../x","file_name":"x"}',
                    '{"file_key":"key","file_name":"../x"}',
                    '{"file_key":"key","file_name":"a\\nb"}', "[]"):
            with self.subTest(raw=raw), self.assertRaises(files.AttachmentError):
                files.parse_attachment("file", raw)

    def test_receive_once_and_owner_topic_repo_scoped_listing(self):
        identity, state = self.receive()
        self.assertEqual(state, "ready")
        self.assertEqual(self.receive(), (identity, "ready"))
        self.assertEqual(len(self.downloads), 1)
        path = self.files.root / identity
        self.assertEqual(path.read_bytes(), self.payload)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.files.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(self.files.list_files(self.event, self.topic, self.allowed)), 1)
        other = InboundEvent("feishu_message", "tenant", "chat", "different", "om_other", "/files")
        self.assertEqual(self.files.list_files(other, self.topic, self.allowed), [])
        self.assertEqual(self.files.list_files(self.event, "root:other", self.allowed), [])
        with self.assertRaises(files.AttachmentError):
            self.files.receive(self.event, "root:other", self.allowed, True,
                               self.resource, self.download)

    def test_group_requires_bound_topic(self):
        with self.assertRaises(files.AttachmentError):
            self.files.receive(self.event, self.topic, self.allowed, False,
                               self.resource, self.download)
        self.assertFalse(self.downloads)

    def test_pending_reservation_blocks_paid_snapshot_then_binds_first_repository(self):
        reservation = self.files.reserve(self.event, self.topic, self.allowed, True, self.resource)
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cid = self.context(db)
            with self.assertRaisesRegex(files.AttachmentError, "尚在接收"):
                files.snapshot_inputs(db, cid, "repo")
        identity, status = self.files.receive(self.event, self.topic, self.allowed, True,
                                              self.resource, self.download, reservation=reservation)
        self.assertEqual(status, "ready")
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = files.snapshot_inputs(db, cid, "repo")
            self.assertEqual([r["attachment_id"] for r in rows], [identity])
            self.assertIn(hashlib.sha256(self.payload).hexdigest(), files.input_description(rows))
            self.assertEqual([], files.snapshot_inputs(db, cid, "other"))

    def test_truncated_stream_and_byte_limit_fail_closed(self):
        @contextlib.contextmanager
        def short(*args):
            stream = io.BytesIO(b"short")
            stream.headers = {"Content-Length": "10"}
            yield stream
        with self.assertRaises(files.AttachmentError):
            self.files.receive(self.event, self.topic, self.allowed, True, self.resource, short)
        self.assertFalse(list(self.files.root.iterdir()))
        self.assertEqual("failed", self.files.list_files(self.event, self.topic, self.allowed)[0]["state"])
        next_event = InboundEvent("feishu_message", "tenant", "chat", "owner", "om_file2", "附件")
        with mock.patch.object(files, "MAX_INPUT", 4):
            with self.assertRaises(files.AttachmentError):
                self.files.receive(next_event, self.topic, self.allowed, True, self.resource, self.download)
        self.assertFalse(list(self.files.root.iterdir()))

    def test_file_send_once_and_corruption_rejection(self):
        identity, _ = self.receive()
        output = []
        command = InboundEvent("feishu_message", "tenant", "chat", "owner", "om_send", "/file " + identity)
        deliver = lambda name, stream: output.append((name, stream.read()))
        self.assertEqual(self.files.send(command, self.topic, self.allowed, identity, deliver), "sent")
        self.assertEqual(self.files.send(command, self.topic, self.allowed, identity, deliver), "sent")
        self.assertEqual(output, [("runtime.log", self.payload)])
        path = self.files.root / identity
        path.write_bytes(b"x" * len(self.payload))
        command2 = InboundEvent("feishu_message", "tenant", "chat", "owner", "om_send2", "/file " + identity)
        with self.assertRaisesRegex(files.AttachmentError, "hash_mismatch"):
            self.files.send(command2, self.topic, self.allowed, identity, deliver)
        self.assertEqual(len(output), 1)
        self.assertEqual(self.files.send(command2, self.topic, self.allowed, identity, deliver), "unknown")

    def test_cleanup_expiry_and_restart_reservation(self):
        identity, _ = self.receive()
        next_event = InboundEvent("feishu_message", "tenant", "chat", "owner", "om_file2", "附件")
        self.files.reserve(next_event, self.topic, self.allowed, True, self.resource)
        with self.store._connect() as db:
            db.execute("UPDATE engineering_attachments SET expires_at=? WHERE attachment_id=?",
                       (int(time.time()) - 1, identity))
        self.files.cleanup(startup=True)
        self.assertFalse(list(self.files.root.iterdir()))
        self.assertTrue(all(r["state"] == "expired" for r in self.files.list_files(self.event, self.topic, self.allowed)))

    def test_official_resource_uses_exact_message_and_no_redirect(self):
        config = mock.Mock(app_id="cli_fixture", app_secret="fixture-secret")
        class Response(io.BytesIO):
            status = 200
            headers = {"Content-Type": "application/octet-stream", "Content-Length": "3"}
        token = Response(b'{"code":0,"tenant_access_token":"t-fixture"}')
        resource = Response(b"abc")
        opener = mock.Mock()
        opener.open.side_effect = [token, resource]
        with mock.patch.object(files.urllib.request, "build_opener", return_value=opener) as factory:
            with files.open_message_resource(config, "om_file", self.resource) as stream:
                self.assertEqual(stream.read(), b"abc")
        args = factory.call_args.args
        self.assertIsInstance(args[1], files.NoRedirect)
        request1 = opener.open.call_args_list[0].args[0]
        request2 = opener.open.call_args_list[1].args[0]
        self.assertTrue(request1.full_url.endswith("/auth/v3/tenant_access_token/internal"))
        self.assertEqual(json.loads(request1.data)["app_id"], "cli_fixture")
        self.assertEqual(request2.full_url, files.BASE_URL + "/im/v1/messages/om_file/resources/file_fixture?type=file")
        self.assertEqual(request2.get_header("Authorization"), "Bearer t-fixture")


if __name__ == "__main__":
    unittest.main()
