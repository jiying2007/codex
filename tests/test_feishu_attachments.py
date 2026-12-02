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

    def test_recall_before_receipt_and_during_download_never_publishes(self):
        self.assertEqual([],self.files.recall_message("tenant","chat","om_file"))
        with self.assertRaisesRegex(files.AttachmentError,"recalled"):
            self.receive()
        self.assertFalse(self.downloads)
        # The same platform message ID in another tenant is independent.
        other = InboundEvent("feishu_message","tenant2","chat","owner","om_file","附件")
        identity,state = self.files.receive(other,self.topic,self.allowed,True,self.resource,self.download)
        self.assertEqual("ready",state)
        event = InboundEvent("feishu_message","tenant","chat","owner","om_during","附件")
        @contextlib.contextmanager
        def recalled(*args):
            self.files.recall_message("tenant","chat","om_during")
            yield io.BytesIO(self.payload)
        with self.assertRaises(files.AttachmentError):
            self.files.receive(event,"root:om_during",self.allowed,True,self.resource,recalled)
        self.assertEqual([identity],[p.name for p in self.files.root.iterdir()])

    def test_recalled_file_revokes_new_download_send_snapshot_and_cleanup(self):
        identity,state = self.receive()
        self.assertEqual("ready",state)
        self.files.recall_message("tenant","chat","om_file")
        self.files.recall_message("tenant","chat","om_file")
        self.assertEqual("expired",self.files.list_files(self.event,self.topic,self.allowed)[0]["state"])
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual([],files.snapshot_inputs(db,self.context(db),"repo"))
            self.assertEqual(1,db.execute("SELECT COUNT(*) FROM engineering_attachment_recalls").fetchone()[0])
        command = InboundEvent("feishu_message","tenant","chat","owner","om_recalled_send","/file "+identity)
        deliver = mock.Mock()
        with self.assertRaises(files.AttachmentError):
            self.files.send(command,self.topic,self.allowed,identity,deliver)
        deliver.assert_not_called()
        self.files.cleanup()
        self.assertFalse((self.files.root/identity).exists())
        with self.assertRaisesRegex(files.AttachmentError,"recalled"):
            self.receive()

    def test_recall_cancels_only_bound_task_lineage_and_blocks_derived_artifacts(self):
        identity,_ = self.receive()
        with self.store._connect() as db:
            cid = self.context(db)
            for tid,status,previous in ((1,"completed",0),(2,"running",1),(3,"queued",2),(4,"queued",0)):
                event_key = "fixture-event-"+str(tid)
                db.execute("INSERT INTO tasks(id,message_id,sender_open_id,repository,mode,status,created_at,updated_at)"
                           " VALUES (?,?,?,?,?,?,?,?)",
                           (tid,"agent:fixture-"+str(tid),"agent:"+str(os.getuid()),"repo","review",status,1,1))
                db.execute("INSERT INTO engineering_context_events(event_key,context_id,message_id,content_sha256,has_context_note,created_at)"
                           " VALUES (?,?,?,?,0,?)",(event_key,cid,"om_task_"+str(tid),"a"*64,1))
                db.execute("INSERT INTO engineering_context_tasks(task_id,context_id,event_key,policy_sha256,sources_sha256,previous_task_id)"
                           " VALUES (?,?,?,?,?,?)",(tid,cid,event_key,"a"*64,"b"*64,previous))
            digest = hashlib.sha256(self.payload).hexdigest()
            db.execute("INSERT INTO engineering_task_attachments VALUES (?,?,?,?)",(1,identity,len(self.payload),digest))
            artifact = "c"*32
            db.execute("INSERT INTO engineering_attachments "
                       "(attachment_id,context_id,tenant,chat,actor,message_id,repository,kind,name,key_sha256,state,size,sha256,created_at,expires_at)"
                       " VALUES (?,?,?,?,?,?,?,?,?,?,'ready',?,?,?,?)",
                       (artifact,cid,"tenant","chat","owner","artifact:1:"+artifact,"repo","artifact","report.md",digest,
                        len(self.payload),digest,1,int(time.time())+3600))
            db.execute("INSERT INTO engineering_task_artifacts VALUES (?,?)",(1,artifact))
        self.assertIn(artifact,[x["attachment_id"] for x in self.files.list_files(self.event,self.topic,self.allowed)])
        stopped = self.files.recall_message("tenant","chat","om_file")
        self.assertEqual({2,3},{x["id"] for x in stopped})
        self.assertEqual("completed",self.store.task_status(1))
        self.assertEqual("running",self.store.task_status(2))
        self.assertTrue(self.store.cancel_requested(2))
        self.assertEqual("canceled",self.store.task_status(3))
        self.assertEqual("queued",self.store.task_status(4))
        with self.store._connect() as db:
            self.assertTrue(files.task_has_recalled_input(db,1))
            self.assertTrue(files.task_has_recalled_input(db,2))
            self.assertTrue(files.task_has_recalled_input(db,3))
            self.assertFalse(files.task_has_recalled_input(db,4))
        self.assertNotIn(artifact,[x["attachment_id"] for x in self.files.list_files(self.event,self.topic,self.allowed)])
        command = InboundEvent("feishu_message","tenant","chat","owner","om_get_artifact","/file "+artifact)
        deliver = mock.Mock()
        with self.assertRaisesRegex(files.AttachmentError,"artifact_input_recalled"):
            self.files.send(command,self.topic,self.allowed,artifact,deliver)
        deliver.assert_not_called()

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
