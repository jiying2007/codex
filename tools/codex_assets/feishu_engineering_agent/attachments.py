"""Bounded Feishu message attachments on the existing private Bot ledger.

Files are never extracted, executed, placed in Git, or implicitly shared with
another repository. The authenticated ingress owns reserve/download; the paid
admission transaction freezes the exact input snapshot.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import urllib.parse
import urllib.request
import uuid

from .models import IntakeRejected, _check_id

MAX_INPUT = 50 * 1024 * 1024
MAX_OUTPUT = 20 * 1024 * 1024
CONTEXT_QUOTA = 500 * 1024 * 1024
SERVICE_QUOTA = 10 * 1024 * 1024 * 1024
RETENTION = 7 * 24 * 60 * 60
MAX_FILES = 20
CHUNK = 65536
FILE_ID = re.compile(r"[a-f0-9]{32}\Z")
RESOURCE_KEY = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
BASE_URL = "https://open.feishu.cn/open-apis"


class AttachmentError(IntakeRejected):
    pass


@dataclass(frozen=True)
class AttachmentMessage:
    kind: str
    key: str
    name: str


def parse_attachment(kind, content):
    if kind not in ("file", "image") or not isinstance(content, str) or len(content) > 4096:
        raise AttachmentError("invalid_attachment_message")
    try:
        value = json.loads(content)
    except ValueError:
        raise AttachmentError("invalid_attachment_message") from None
    if not isinstance(value, dict):
        raise AttachmentError("invalid_attachment_message")
    key = value.get("image_key" if kind == "image" else "file_key")
    name = value.get("file_name", "image" if kind == "image" else "attachment")
    if (not isinstance(key, str) or not RESOURCE_KEY.fullmatch(key)
            or not isinstance(name, str) or not 1 <= len(name) <= 160
            or not name.isprintable() or "/" in name or "\\" in name
            or name in (".", "..")):
        raise AttachmentError("invalid_attachment_identity")
    return AttachmentMessage(kind, key, name)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def open_message_resource(config, message_id, attachment):
    """Fixed official endpoints, TLS, no proxy/redirect or arbitrary URLs.

    Only the controller uses application credentials. The stream is bounded by
    AttachmentStore, never passed to a model or persisted in API logs.
    """
    _check_id(message_id, "message_id")
    if not RESOURCE_KEY.fullmatch(attachment.key):
        raise AttachmentError("invalid_resource_key")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    body = json.dumps({"app_id": config.app_id, "app_secret": config.app_secret}).encode()
    request = urllib.request.Request(
        BASE_URL + "/auth/v3/tenant_access_token/internal", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(request, timeout=15) as response:
            raw = response.read(16385)
        if len(raw) > 16384:
            raise AttachmentError("token_response_too_large")
        value = json.loads(raw)
        token = value.get("tenant_access_token") if isinstance(value, dict) else None
        if (not isinstance(value, dict) or value.get("code") != 0
                or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,4096}", token)):
            raise AttachmentError("resource_authentication_failed")
        path = (BASE_URL + "/im/v1/messages/" + urllib.parse.quote(message_id, safe="")
                + "/resources/" + attachment.key + "?type=" + attachment.kind)
        request = urllib.request.Request(path, headers={"Authorization": "Bearer " + token,
                                                        "Accept-Encoding": "identity"})
        with opener.open(request, timeout=15) as response:
            if response.status != 200:
                raise AttachmentError("resource_http_failed")
            content_type = response.headers.get("Content-Type", "").lower()
            disposition = response.headers.get("Content-Disposition", "").lower()
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            if (encoding != "identity" or
                    ("json" in content_type and "attachment" not in disposition)):
                raise AttachmentError("resource_not_binary")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isdecimal() or not 0 < int(length) <= MAX_INPUT):
                raise AttachmentError("resource_size_limit")
            yield response
    except AttachmentError:
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        # Do not emit URLs, tokens or remote error bodies.
        raise AttachmentError("resource_download_failed") from None


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS engineering_attachments (
            attachment_id TEXT PRIMARY KEY,
            context_id TEXT NOT NULL REFERENCES engineering_contexts(context_id),
            tenant TEXT NOT NULL, chat TEXT NOT NULL, actor TEXT NOT NULL,
            message_id TEXT NOT NULL, repository TEXT NOT NULL,
            kind TEXT NOT NULL, name TEXT NOT NULL, key_sha256 TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('receiving','ready','failed','expired')),
            size INTEGER NOT NULL DEFAULT 0, sha256 TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
            UNIQUE(tenant,chat,actor,message_id)
        );
        CREATE INDEX IF NOT EXISTS engineering_attachments_context
            ON engineering_attachments(context_id,repository,state);
        CREATE TABLE IF NOT EXISTS engineering_task_attachments (
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            attachment_id TEXT NOT NULL REFERENCES engineering_attachments(attachment_id),
            size INTEGER NOT NULL, sha256 TEXT NOT NULL,
            PRIMARY KEY(task_id,attachment_id)
        );
        CREATE TABLE IF NOT EXISTS engineering_task_artifacts (
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            attachment_id TEXT PRIMARY KEY REFERENCES engineering_attachments(attachment_id)
        );
        CREATE TABLE IF NOT EXISTS engineering_attachment_recalls (
            tenant TEXT NOT NULL, chat TEXT NOT NULL, message_id TEXT NOT NULL,
            recalled_at INTEGER NOT NULL,
            PRIMARY KEY(tenant,chat,message_id)
        );
        CREATE TABLE IF NOT EXISTS engineering_attachment_sends (
            event_key TEXT PRIMARY KEY,
            attachment_id TEXT NOT NULL REFERENCES engineering_attachments(attachment_id),
            sha256 TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('intent','sent','unknown'))
        );
    """)


def _exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='engineering_attachments'").fetchone() is not None


def task_has_recalled_input(db, task_id):
    """Check the task and its precise native continuation ancestry, not repo-wide."""
    if not _exists(db):
        return False
    return db.execute(
        "WITH RECURSIVE lineage(id) AS (SELECT ? UNION SELECT x.previous_task_id "
        "FROM engineering_context_tasks x JOIN lineage l ON x.task_id=l.id WHERE x.previous_task_id>0) "
        "SELECT 1 FROM lineage l JOIN engineering_task_attachments b ON b.task_id=l.id "
        "JOIN engineering_attachments a ON a.attachment_id=b.attachment_id "
        "JOIN engineering_attachment_recalls r ON r.tenant=a.tenant AND r.chat=a.chat AND r.message_id=a.message_id "
        "LIMIT 1",(task_id,)).fetchone() is not None


def _digest(rows):
    return hashlib.sha256(json.dumps(
        [(row["attachment_id"], row["size"], row["sha256"]) for row in rows],
        separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def snapshot_inputs(db, context_id, repository):
    """Freeze input selection in the same writer transaction as task admission."""
    if not _exists(db):
        return []
    if not db.in_transaction:
        raise AttachmentError("attachment_binding_requires_transaction")
    now = int(time.time())
    if db.execute("SELECT 1 FROM engineering_attachments WHERE context_id=? "
                  "AND repository IN ('',?) AND state='receiving'",
                  (context_id, repository)).fetchone():
        raise AttachmentError("附件尚在接收，请等待接收回执后重新提交研发要求。")
    db.execute("UPDATE engineering_attachments SET repository=? "
               "WHERE context_id=? AND repository='' AND state='ready' AND expires_at>?",
               (repository, context_id, now))
    return list(db.execute(
        "SELECT attachment_id,name,size,sha256 FROM engineering_attachments "
        "WHERE context_id=? AND repository=? AND kind IN ('file','image') AND state='ready' AND expires_at>? "
        "ORDER BY attachment_id", (context_id, repository, now)))


def bind_inputs(db, task_id, rows):
    if not rows:
        return
    for row in rows:
        db.execute("INSERT INTO engineering_task_attachments VALUES (?,?,?,?)",
                   (task_id, row["attachment_id"], row["size"], row["sha256"]))
    db.execute("INSERT INTO task_sources(task_id,kind,value) VALUES "
               "(?,'attachment-snapshot-sha256',?)", (task_id, _digest(rows)))


def input_description(rows):
    return "\n".join(json.dumps({
        "path": "/tmp/feishu-inputs/" + row["attachment_id"],
        "original_name": row["name"], "size": row["size"], "sha256": row["sha256"],
    }, ensure_ascii=False, separators=(",", ":")) for row in rows)


class AttachmentStore:
    def __init__(self, store):
        self.store = store
        self.root = store.path.parent / "feishu-attachments"

    def _directory(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        info = self.root.lstat()
        if (self.root.resolve() != self.root.absolute() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise AttachmentError("attachment_directory_not_private")
        return self.root

    def _file(self, identity):
        if not isinstance(identity, str) or not FILE_ID.fullmatch(identity):
            raise AttachmentError("invalid_attachment_id")
        return self._directory() / identity

    def reserve(self, event, topic, allowed, direct, attachment):
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = (event.tenant, event.chat, event.actor)
            if db.execute("SELECT 1 FROM engineering_attachment_recalls WHERE tenant=? AND chat=? AND message_id=?",
                          (event.tenant,event.chat,event.event_id)).fetchone():
                raise AttachmentError("attachment_message_recalled")
            existing = db.execute(
                "SELECT a.*,c.topic FROM engineering_attachments a JOIN engineering_contexts c "
                "ON a.context_id=c.context_id WHERE a.tenant=? AND a.chat=? AND a.actor=? AND a.message_id=?",
                scope + (event.event_id,)).fetchone()
            key_sha = hashlib.sha256(attachment.key.encode()).hexdigest()
            if existing is not None:
                if (existing["topic"] != topic or existing["kind"] != attachment.kind
                        or existing["name"] != attachment.name or existing["key_sha256"] != key_sha
                        or (existing["repository"] and existing["repository"] not in allowed)):
                    raise AttachmentError("attachment_event_conflict")
                return existing["attachment_id"], existing["state"], False
            if db.execute("SELECT 1 FROM engineering_context_events e JOIN engineering_contexts c "
                          "ON e.context_id=c.context_id WHERE c.tenant=? AND c.chat=? AND c.actor=? AND e.message_id=?",
                          scope + (event.event_id,)).fetchone():
                raise AttachmentError("attachment_event_conflicts_with_text")
            ctx = db.execute("SELECT context_id,repo FROM engineering_contexts "
                             "WHERE tenant=? AND chat=? AND actor=? AND topic=?", scope + (topic,)).fetchone()
            now = int(time.time())
            if ctx is None:
                if not direct:
                    raise AttachmentError("请在已授权的研发话题中发送群聊附件。")
                cid = uuid.uuid4().hex
                repo = next(iter(allowed)) if len(allowed) == 1 else ""
                db.execute("INSERT INTO engineering_contexts(context_id,tenant,chat,actor,topic,repo,created_at,updated_at)"
                           " VALUES (?,?,?,?,?,?,?,?)", (cid, *scope, topic, repo, now, now))
            else:
                cid, repo = ctx["context_id"], ctx["repo"]
            if not allowed or (repo and repo not in allowed):
                raise AttachmentError("attachment_repository_not_authorized")
            # Reserve worst-case bytes for in-flight downloads in the same DB.
            expression = "COALESCE(SUM(CASE WHEN state='receiving' THEN ? ELSE size END),0)"
            service = db.execute("SELECT " + expression + " FROM engineering_attachments "
                                 "WHERE state IN ('receiving','ready')", (MAX_INPUT,)).fetchone()[0]
            count, used = db.execute("SELECT COUNT(*)," + expression + " FROM engineering_attachments "
                                     "WHERE context_id=? AND state IN ('receiving','ready')",
                                     (MAX_INPUT, cid)).fetchone()
            if count >= MAX_FILES or used + MAX_INPUT > CONTEXT_QUOTA or service + MAX_INPUT > SERVICE_QUOTA:
                raise AttachmentError("attachment_quota_exceeded")
            identity = uuid.uuid4().hex
            db.execute("INSERT INTO engineering_attachments "
                       "(attachment_id,context_id,tenant,chat,actor,message_id,repository,kind,name,key_sha256,state,created_at,expires_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,'receiving',?,?)",
                       (identity, cid, *scope, event.event_id, repo, attachment.kind, attachment.name, key_sha,
                        now, now + RETENTION))
            return identity, "receiving", True

    def receive(self, event, topic, allowed, direct, attachment, open_stream, *, reservation=None):
        identity, state, created = (self.reserve(event, topic, allowed, direct, attachment)
                                    if reservation is None else reservation)
        if not created:
            return identity, state
        with self.store._connect() as db:
            row = db.execute("SELECT a.*,c.topic FROM engineering_attachments a JOIN engineering_contexts c "
                             "ON a.context_id=c.context_id WHERE attachment_id=?", (identity,)).fetchone()
            if (row is None or row["state"] != "receiving" or row["topic"] != topic
                    or (row["tenant"],row["chat"],row["actor"],row["message_id"]) !=
                       (event.tenant,event.chat,event.actor,event.event_id)
                    or row["key_sha256"] != hashlib.sha256(attachment.key.encode()).hexdigest()
                    or row["name"] != attachment.name or row["kind"] != attachment.kind
                    or (row["repository"] and row["repository"] not in allowed)):
                raise AttachmentError("attachment_reservation_mismatch")
        path = None
        part = None
        created_part = False
        created_file = False
        try:
            path = self._file(identity)
            part = path.with_name(identity + ".part")
            digest = hashlib.sha256()
            total = 0
            deadline = time.monotonic() + 120
            descriptor = os.open(str(part), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            created_part = True
            with os.fdopen(descriptor, "wb") as stream:
                with open_stream(event.event_id, attachment) as source:
                    length = getattr(source, "headers", {}).get("Content-Length")
                    if length is not None and (not length.isdecimal() or not 0 < int(length) <= MAX_INPUT):
                        raise AttachmentError("attachment_size_limit")
                    while True:
                        if time.monotonic() >= deadline:
                            raise AttachmentError("attachment_download_timeout")
                        block = source.read(CHUNK)
                        if not isinstance(block, bytes) or len(block) > CHUNK:
                            raise AttachmentError("invalid_resource_stream")
                        if not block:
                            break
                        total += len(block)
                        if total > MAX_INPUT:
                            raise AttachmentError("attachment_size_limit")
                        digest.update(block)
                        stream.write(block)
                    if length is not None and total != int(length):
                        raise AttachmentError("attachment_incomplete_download")
                if not total:
                    raise AttachmentError("empty_attachment")
                stream.flush()
                os.fsync(stream.fileno())
            # Link, rather than overwrite, an existing target.
            os.link(part, path, follow_symlinks=False)
            created_file = True
            part.unlink()
            created_part = False
            descriptor = os.open(str(self.root), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            with self.store._connect() as db:
                result = db.execute("UPDATE engineering_attachments SET state='ready',size=?,sha256=? "
                                    "WHERE attachment_id=? AND state='receiving'",
                                    (total, digest.hexdigest(), identity))
                if result.rowcount != 1:
                    raise AttachmentError("attachment_reservation_changed")
            return identity, "ready"
        except Exception:
            # A failed receipt is never mounted. No automatic duplicate download.
            for candidate, owned in ((part, created_part), (path, created_file)):
                if owned and candidate is not None:
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
            with self.store._connect() as db:
                db.execute("UPDATE engineering_attachments SET state='failed' WHERE attachment_id=? AND state='receiving'",
                           (identity,))
            raise AttachmentError("附件接收失败；未启动模型，请核对权限或重新发送新消息。") from None

    def recall_message(self, tenant, chat, message_id):
        """Trusted platform event. Persist the tombstone before any stop signal.

        Running effects are not undone. A pending download cannot publish ready
        bytes after the transaction; queued and active descendants of the
        exact input are stopped. The same event is idempotent.
        """
        for value,field in ((tenant,"tenant"),(chat,"chat"),(message_id,"message_id")):
            _check_id(value,field)
        now = int(time.time())
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO engineering_attachment_recalls VALUES (?,?,?,?)",
                       (tenant,chat,message_id,now))
            db.execute("UPDATE engineering_attachments SET expires_at=MIN(expires_at,?),"
                       "state=CASE WHEN state='receiving' THEN 'failed' ELSE state END "
                       "WHERE tenant=? AND chat=? AND message_id=? AND kind IN ('file','image')",
                       (now,tenant,chat,message_id))
            affected = list(db.execute(
                "WITH RECURSIVE affected(id) AS ("
                "SELECT b.task_id FROM engineering_task_attachments b JOIN engineering_attachments a "
                "ON a.attachment_id=b.attachment_id WHERE a.tenant=? AND a.chat=? AND a.message_id=? "
                "AND a.kind IN ('file','image') UNION "
                "SELECT x.task_id FROM engineering_context_tasks x JOIN affected a ON x.previous_task_id=a.id) "
                "SELECT t.id,t.status,t.sender_open_id FROM affected a JOIN tasks t ON t.id=a.id "
                "WHERE t.status IN ('queued','running')",(tenant,chat,message_id)))
            for row in affected:
                if row["status"]=="queued":
                    db.execute("UPDATE tasks SET status='canceled',error_kind='AttachmentRecalled',updated_at=? "
                               "WHERE id=? AND status='queued'",(now,row["id"]))
                else:
                    db.execute("INSERT OR IGNORE INTO task_cancel_requests VALUES (?,?)",(row["id"],now))
            return [dict(row) for row in affected]

    def abandon_reservation(self, identity):
        with self.store._connect() as db:
            db.execute("UPDATE engineering_attachments SET state='failed' WHERE attachment_id=? AND state='receiving'",
                       (identity,))

    @contextmanager
    def verified_file(self, row):
        path = self._file(row["attachment_id"])
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077
                    or not 0 < info.st_size <= MAX_INPUT or info.st_size != row["size"]):
                raise AttachmentError("attachment_file_identity_mismatch")
            digest = hashlib.sha256()
            total = 0
            while True:
                block = stream.read(CHUNK)
                if not block:
                    break
                total += len(block)
                if total > row["size"]:
                    raise AttachmentError("attachment_size_changed")
                digest.update(block)
            if total != row["size"] or digest.hexdigest() != row["sha256"]:
                raise AttachmentError("attachment_hash_mismatch")
            stream.seek(0)
            yield path, stream

    def task_mounts(self, task_id, repository):
        with self.store._connect() as db:
            if not _exists(db):
                return ()
            rows = list(db.execute(
                "SELECT a.*,b.size AS bound_size,b.sha256 AS bound_sha256,x.context_id AS task_context,"
                "t.repository AS task_repository FROM engineering_task_attachments b "
                "JOIN engineering_attachments a ON a.attachment_id=b.attachment_id "
                "JOIN engineering_context_tasks x ON x.task_id=b.task_id "
                "JOIN tasks t ON t.id=b.task_id WHERE b.task_id=? ORDER BY a.attachment_id",
                (task_id,)))
            receipt = db.execute("SELECT value FROM task_sources WHERE task_id=? AND kind='attachment-snapshot-sha256'",
                                 (task_id,)).fetchone()
        if not rows and receipt is None:
            return ()
        if receipt is None or _digest(rows) != receipt[0]:
            raise AttachmentError("attachment_snapshot_mismatch")
        mounts = []
        for row in rows:
            if (row["repository"] != repository or row["task_repository"] != repository
                    or row["context_id"] != row["task_context"] or row["state"] != "ready"
                    or row["expires_at"] <= int(time.time()) or row["size"] != row["bound_size"]
                    or row["sha256"] != row["bound_sha256"]):
                raise AttachmentError("attachment_scope_or_expiry_mismatch")
            with self.verified_file(row) as (path, stream):
                mounts.append((path, "/tmp/feishu-inputs/" + row["attachment_id"]))
        return tuple(mounts)

    def list_files(self, event, topic, allowed):
        with self.store._connect() as db:
            rows = db.execute("SELECT a.attachment_id,a.name,a.repository,a.state,a.size,a.expires_at,a.kind "
                              "FROM engineering_attachments a JOIN engineering_contexts c ON a.context_id=c.context_id "
                              "WHERE a.tenant=? AND a.chat=? AND a.actor=? AND c.topic=? "
                              "AND (a.kind!='artifact' OR EXISTS (SELECT 1 FROM engineering_task_artifacts g "
                              "JOIN tasks t ON t.id=g.task_id WHERE g.attachment_id=a.attachment_id AND t.status='completed')) "
                              "ORDER BY a.created_at DESC LIMIT 50",
                              (event.tenant,event.chat,event.actor,topic)).fetchall()
            result = []
            for row in rows:
                if row["repository"] and row["repository"] not in allowed:
                    continue
                item = dict(row)
                if row["kind"] == "artifact":
                    origin = db.execute("SELECT task_id FROM engineering_task_artifacts WHERE attachment_id=?",
                                        (row["attachment_id"],)).fetchone()
                    if origin is None or task_has_recalled_input(db,origin[0]):
                        continue
                if item["state"]=="ready" and item["expires_at"]<=int(time.time()):
                    item["state"]="expired"
                result.append(item)
            return result

    def send(self, event, topic, allowed, identity, deliver):
        if not FILE_ID.fullmatch(identity):
            raise AttachmentError("invalid_attachment_id")
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT a.* FROM engineering_attachments a JOIN engineering_contexts c "
                             "ON a.context_id=c.context_id WHERE a.attachment_id=? AND "
                             "a.tenant=? AND a.chat=? AND a.actor=? AND c.topic=?",
                             (identity,event.tenant,event.chat,event.actor,topic)).fetchone()
            if (row is None or (row["repository"] and row["repository"] not in allowed)
                    or row["state"] != "ready" or row["expires_at"] <= int(time.time())
                    or not 0 < row["size"] <= MAX_OUTPUT):
                raise AttachmentError("attachment_send_not_authorized_or_available")
            if row["kind"] == "artifact" and not db.execute("SELECT 1 FROM engineering_task_artifacts g JOIN tasks t ON t.id=g.task_id "
                    "WHERE g.attachment_id=? AND t.status='completed'",(identity,)).fetchone():
                raise AttachmentError("artifact_task_not_completed")
            if row["kind"]=="artifact":
                origin = db.execute("SELECT task_id FROM engineering_task_artifacts WHERE attachment_id=?",(identity,)).fetchone()
                if origin is None or task_has_recalled_input(db,origin[0]):
                    raise AttachmentError("artifact_input_recalled")
            old = db.execute("SELECT * FROM engineering_attachment_sends WHERE event_key=?",
                             (event.event_key,)).fetchone()
            if old is not None:
                if old["attachment_id"] != identity or old["sha256"] != row["sha256"]:
                    raise AttachmentError("attachment_send_event_conflict")
                return old["state"]
            db.execute("INSERT INTO engineering_attachment_sends VALUES (?,?,?,'intent')",
                       (event.event_key,identity,row["sha256"]))
        outcome = "unknown"
        try:
            with self.verified_file(row) as (_, stream):
                # Check again immediately before handing bytes to the SDK.
                # An already in-flight remote send cannot be recalled here.
                with self.store._connect() as db:
                    current = db.execute("SELECT state,expires_at FROM engineering_attachments WHERE attachment_id=?",
                                         (identity,)).fetchone()
                    if current is None or current["state"]!="ready" or current["expires_at"]<=int(time.time()):
                        raise AttachmentError("attachment_expired_before_send")
                    if row["kind"]=="artifact":
                        origin = db.execute("SELECT task_id FROM engineering_task_artifacts WHERE attachment_id=?",(identity,)).fetchone()
                        if origin is None or task_has_recalled_input(db,origin[0]):
                            raise AttachmentError("artifact_input_recalled")
                deliver(row["name"], stream)
            outcome = "sent"
        finally:
            with self.store._connect() as db:
                db.execute("UPDATE engineering_attachment_sends SET state=? WHERE event_key=? AND state='intent'",
                           (outcome,event.event_key))
        return outcome

    def cleanup(self, startup=False):
        with self.store._connect() as db:
            if not _exists(db):
                return
            db.execute("BEGIN IMMEDIATE")
            if startup:
                db.execute("UPDATE engineering_attachments SET state='failed' WHERE state='receiving'")
                db.execute("UPDATE engineering_attachment_sends SET state='unknown' WHERE state='intent'")
            rows = db.execute("SELECT attachment_id FROM engineering_attachments a WHERE "
                              "(state='failed' OR (state='ready' AND expires_at<=?)) AND NOT EXISTS "
                              "(SELECT 1 FROM engineering_task_attachments b JOIN tasks t ON b.task_id=t.id "
                              "WHERE b.attachment_id=a.attachment_id AND t.status IN ('queued','running')) LIMIT 100",
                              (int(time.time()),)).fetchall()
            for row in rows:
                path = self._file(row["attachment_id"])
                for candidate in (path, path.with_name(path.name + ".part")):
                    try:
                        candidate.unlink()
                    except FileNotFoundError:
                        pass
                db.execute("UPDATE engineering_attachments SET state='expired' WHERE attachment_id=?",
                           (row["attachment_id"],))
