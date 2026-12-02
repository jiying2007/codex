"""Durable terminal-result notifications, never model replay.

Only the existing authenticated Feishu task can originate a reply. The
platform reply UUID is fixed per exact chunk; retry is bounded well inside
the provider's one-hour deduplication window. No arbitrary send or handoff
code is stored in this queue.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid

from .attachments import task_has_recalled_input
from .native_interactions import redact_native_text

WINDOW_SEC = 20 * 60
MAX_ATTEMPTS = 4
MAX_CHUNKS = 64


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS engineering_result_outbox (
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            sequence INTEGER NOT NULL,
            reply_uuid TEXT NOT NULL UNIQUE,
            binding_sha256 TEXT NOT NULL,
            body TEXT NOT NULL,
            body_sha256 TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            next_attempt INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK(status IN ('pending','sending','sent','unknown','revoked')),
            remote_message_id TEXT,
            PRIMARY KEY(task_id,sequence)
        );
        CREATE INDEX IF NOT EXISTS engineering_result_outbox_pending
            ON engineering_result_outbox(status,next_attempt,task_id,sequence);
    """)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _binding(config,db,task_id,now):
    from ..feishu_codex_bot import engineering_policy_digest
    row=db.execute(
        "SELECT t.id,t.status,t.repository,t.mode,t.sender_open_id,x.policy_sha256,c.tenant,c.chat,c.actor,c.topic,"
        "e.message_id,o.body_sha256,o.expires_at,n.status AS native_status,n.thread_id AS native_thread,"
        "n.turn_id AS native_turn,x.thread_id FROM tasks t "
        "JOIN engineering_context_tasks x ON x.task_id=t.id "
        "JOIN engineering_contexts c ON c.context_id=x.context_id "
        "JOIN engineering_context_events e ON e.event_key=x.event_key "
        "JOIN engineering_task_outputs o ON o.task_id=t.id "
        "JOIN engineering_native_turns n ON n.task_id=t.id WHERE t.id=?",(task_id,)).fetchone()
    if (row is None or row["status"]!="completed" or row["sender_open_id"]!="agent:"+str(os.getuid())
            or row["chat"]!=config.target_chat_id or row["expires_at"]<=now
            or not re.fullmatch(r"om_[A-Za-z0-9_-]{1,128}",row["message_id"])
            or row["native_status"]!="completed" or not row["native_turn"]
            or not row["thread_id"] or row["thread_id"]!=row["native_thread"]
            or not config.engineering_enabled):
        return None
    repo=config.repositories.get(row["repository"])
    if (repo is None or not config.sender_allowed(row["actor"],repo)
            or row["mode"] not in repo.allowed_modes or row["mode"] not in repo.agent_allowed_modes
            or row["policy_sha256"]!=engineering_policy_digest(config,repo,row["mode"],os.getuid())
            or task_has_recalled_input(db,task_id)):
        return None
    if db.execute("SELECT 1 FROM engineering_attachment_recalls WHERE tenant=? AND chat=? AND message_id=?",
                  (row["tenant"],row["chat"],row["message_id"])).fetchone():
        return None
    identity={name:row[name] for name in ("id","repository","mode","policy_sha256","tenant","chat",
                                          "actor","topic","message_id","body_sha256","native_thread","native_turn")}
    identity["app_id"]=config.app_id
    return row,_digest(json.dumps(identity,ensure_ascii=False,sort_keys=True,separators=(",",":")))


def enqueue(config,db,task_id,text,note=""):
    """Called inside the same transaction as completion and the result body."""
    from ..feishu_codex_bot import split_reply
    if not db.in_transaction:
        raise ValueError("outbox_requires_completion_transaction")
    now=int(time.time())
    binding=_binding(config,db,task_id,now)
    if binding is None:
        # Completion must not claim a failed send or fall back to a broad chat.
        return False
    row,scope_sha=binding
    chunks=split_reply(redact_native_text(config,text+note),config.reply_chunk_chars)
    if not 0<len(chunks)<=MAX_CHUNKS:
        raise ValueError("outbox_chunk_limit")
    for sequence,body in enumerate(chunks):
        db.execute("INSERT INTO engineering_result_outbox "
                   "(task_id,sequence,reply_uuid,binding_sha256,body,body_sha256,created_at,expires_at,next_attempt,status) "
                   "VALUES (?,?,?,?,?,?,?,?,?,'pending')",
                   (task_id,sequence,str(uuid.uuid4()),scope_sha,body,_digest(body),now,
                    min(row["expires_at"],now+WINDOW_SEC),now))
    return True


class ResultOutbox:
    def __init__(self,config,store,transport):
        self.config,self.store,self.transport=config,store,transport

    def recover(self):
        # Only the sole Bot, before starting its dispatcher. A crashed send
        # can retry the original UUID, not create a new send intent.
        with self.store._connect() as db:
            if not self.config.engineering_enabled:
                db.execute("UPDATE engineering_result_outbox SET status='revoked',body='' "
                           "WHERE status IN ('pending','sending')")
            else:
                db.execute("UPDATE engineering_result_outbox SET status='pending' WHERE status='sending'")

    def _claim(self,now):
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE engineering_result_outbox SET status='unknown',body='' "
                       "WHERE status='pending' AND (expires_at<=? OR created_at>? OR attempts>=?)",
                       (now,now,MAX_ATTEMPTS))
            # Preserve chunk order: if an earlier chunk is unknown/revoked,
            # later chunks cannot claim a complete result. /result is explicit.
            db.execute("UPDATE engineering_result_outbox SET status='revoked',body='' "
                       "WHERE status='pending' AND EXISTS (SELECT 1 FROM engineering_result_outbox prev "
                       "WHERE prev.task_id=engineering_result_outbox.task_id "
                       "AND prev.sequence<engineering_result_outbox.sequence AND prev.status IN ('unknown','revoked'))")
            row=db.execute(
                "SELECT * FROM engineering_result_outbox q WHERE q.status='pending' AND q.next_attempt<=? "
                "AND NOT EXISTS (SELECT 1 FROM engineering_result_outbox prev WHERE prev.task_id=q.task_id "
                "AND prev.sequence<q.sequence AND prev.status!='sent') ORDER BY q.task_id,q.sequence LIMIT 1",
                (now,)).fetchone()
            if row is None:
                return None
            bound=_binding(self.config,db,row["task_id"],now)
            if (bound is None or bound[1]!=row["binding_sha256"] or _digest(row["body"])!=row["body_sha256"]
                    or redact_native_text(self.config,row["body"])!=row["body"]):
                db.execute("UPDATE engineering_result_outbox SET status='revoked',body='' "
                           "WHERE task_id=? AND sequence=? AND status='pending'",(row["task_id"],row["sequence"]))
                return None
            db.execute("UPDATE engineering_result_outbox SET status='sending',attempts=attempts+1 "
                       "WHERE task_id=? AND sequence=? AND status='pending'",(row["task_id"],row["sequence"]))
            return dict(row),dict(bound[0])

    def dispatch_once(self):
        now=int(time.time())
        claim=self._claim(now)
        if claim is None:
            return False
        row,binding=claim
        message_id=None
        revoked=False
        try:
            # No DB transaction spans a remote call. Recheck right before
            # sending; an already in-flight reply cannot be withdrawn here.
            with self.store._connect() as db:
                current=_binding(self.config,db,row["task_id"],int(time.time()))
                revoked=current is None or current[1]!=row["binding_sha256"]
            if not revoked and now<=int(time.time())<row["expires_at"]:
                response=self.transport.send_result_chunk(binding["chat"],row["body"],
                                                          binding["message_id"],row["reply_uuid"])
                if isinstance(response,str) and re.fullmatch(r"om_[A-Za-z0-9_-]{1,128}",response):
                    message_id=response
        except Exception:
            # Unknown remote effect. Retry only the exact same UUID, subject
            # to the deadline; never restart the model or allocate a new UUID.
            pass
        finished=int(time.time())
        attempts=row["attempts"]+1
        if message_id:
            status="sent"
        elif revoked:
            status="revoked"
        elif attempts>=MAX_ATTEMPTS or finished<now or finished>=row["expires_at"]:
            status="unknown"
        else:
            status="pending"
        with self.store._connect() as db:
            db.execute("UPDATE engineering_result_outbox SET status=?,next_attempt=?,remote_message_id=?,"
                       "body=CASE WHEN ?='pending' THEN body ELSE '' END "
                       "WHERE task_id=? AND sequence=? AND status='sending' AND attempts=?",
                       (status,finished+min(60,5*2**attempts),message_id,status,
                        row["task_id"],row["sequence"],attempts))
        return True

    def cleanup(self):
        # Retain minimal receipts for the same period as existing results.
        with self.store._connect() as db:
            now=int(time.time())
            db.execute("UPDATE engineering_result_outbox SET status='unknown',body='' "
                       "WHERE status='pending' AND (expires_at<=? OR created_at>? OR attempts>=?)",
                       (now,now,MAX_ATTEMPTS))
            db.execute("DELETE FROM engineering_result_outbox WHERE created_at<? AND status IN ('sent','unknown','revoked')",
                       (now-7*24*60*60,))
