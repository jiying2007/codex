"""Explicit single-chat owner release of a completed task to the local operator.

Only a bounded summary and recorded Git coordinates cross the boundary. The
code is one-use, time-limited and stored only as a digest. This is not native
Thread adoption, a credential transfer, or permission to edit managed worktrees.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time

from .attachments import task_has_recalled_input
from .models import IntakeRejected
from .native_interactions import redact_native_text

TTL_SEC = 300
_CODE = re.compile(r"[a-f0-9]{32}\Z")


def ensure_schema(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS engineering_local_handoffs (
            code_sha256 TEXT PRIMARY KEY,
            event_key TEXT NOT NULL UNIQUE,
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            snapshot_sha256 TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('issued','redeemed','revoked')),
            redeemed_at INTEGER
        )
    """)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _snapshot_digest(value):
    return _digest(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False))


def _snapshot(config, db, task_id, now):
    from ..feishu_codex_bot import engineering_policy_digest
    row = db.execute(
        "SELECT t.id,t.repository,t.mode,t.status,t.sender_open_id,x.context_id,x.policy_sha256,"
        "x.thread_id,x.root_task_id,x.branch,x.commit_sha,x.cwd,c.tenant,c.chat,c.actor,c.topic,"
        "n.status AS native_status,n.thread_id AS native_thread,n.turn_id AS native_turn,"
        "o.body,o.body_sha256,o.expires_at "
        "FROM tasks t JOIN engineering_context_tasks x ON x.task_id=t.id "
        "JOIN engineering_contexts c ON c.context_id=x.context_id "
        "JOIN engineering_native_turns n ON n.task_id=t.id "
        "JOIN engineering_task_outputs o ON o.task_id=t.id WHERE t.id=?",(task_id,)).fetchone()
    if (row is None or row["status"]!="completed" or row["native_status"]!="completed"
            or row["sender_open_id"]!="agent:"+str(os.getuid())
            or not row["thread_id"] or row["native_thread"]!=row["thread_id"] or not row["native_turn"]
            or row["expires_at"]<=now or row["chat"]!=config.target_chat_id):
        raise IntakeRejected("交接需要仍有效的已完成研发及原生回执。")
    repo = config.repositories.get(row["repository"])
    if (not config.engineering_enabled or repo is None
            or not config.sender_allowed(row["actor"],repo)
            or row["mode"] not in repo.allowed_modes or row["mode"] not in repo.agent_allowed_modes
            or engineering_policy_digest(config,repo,row["mode"],os.getuid())!=row["policy_sha256"]):
        raise IntakeRejected("交接授权或研发策略已改变。")
    latest = db.execute(
        "SELECT MAX(t.id) FROM engineering_context_tasks x JOIN tasks t ON t.id=x.task_id "
        "WHERE x.context_id=? AND t.repository=?",(row["context_id"],row["repository"])).fetchone()[0]
    if latest!=task_id or task_has_recalled_input(db,task_id):
        raise IntakeRejected("研发版本已变化或使用过已撤回附件，禁止交接。")
    body=row["body"]
    if not isinstance(body,str) or len(body)>24000 or _digest(body)!=row["body_sha256"]:
        raise IntakeRejected("私有结果完整性核验失败。")
    git = None
    if row["mode"]=="edit":
        recorded = db.execute("SELECT branch_name,commit_hash,worktree_path FROM task_results WHERE task_id=?",
                              (task_id,)).fetchone()
        if (recorded is None or not isinstance(row["commit_sha"],str)
                or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}",row["commit_sha"])
                or type(row["root_task_id"]) is not int or row["root_task_id"]<1
                or repo.worktree_root is None
                or row["branch"]!=repo.branch_prefix+"-"+str(row["root_task_id"])
                or row["cwd"]!=str(repo.worktree_root/("task-"+str(row["root_task_id"])))
                or tuple(recorded)!=(row["branch"],row["commit_sha"],row["cwd"])):
            raise IntakeRejected("隔离 Git 交付回执不完整。")
        git={"branch":row["branch"],"recorded_commit":row["commit_sha"],
             "live_checkout_verified":False}
    snapshot = {
        "task_id":task_id,"repository":row["repository"],"mode":row["mode"],
        "result":redact_native_text(config,body),"recorded_git":git,
        "result_sha256":row["body_sha256"],"native_thread_reference":row["thread_id"],
        "handoff_kind":"explicit_summary_only",
        "native_thread_adopted":False,"model_invoked":False,
        "managed_worktree_edit_allowed":False,"local_workspace_mutated":False,
        "instructions":"在本机独立工作区核对提交和未完成事项。不要修改受管 worktree、复制认证或用个人身份恢复受管 Thread；需要回到飞书时在原话题明确提交新要求及已核对结果。",
    }
    return row,snapshot


def issue(config,store,event,topic,allowed,task_id,*,direct):
    if (direct is not True or event.source!="feishu_message" or
            event.chat!=config.target_chat_id or type(task_id) is not int or task_id<=0
            or event.text.strip()!="/handoff "+str(task_id)):
        raise IntakeRejected("交接只允许单聊原话题中的 /handoff <任务ID>。")
    now=int(time.time())
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        owner=db.execute("SELECT c.tenant,c.chat,c.actor,c.topic,t.repository FROM tasks t "
                         "JOIN engineering_context_tasks x ON x.task_id=t.id "
                         "JOIN engineering_contexts c ON c.context_id=x.context_id WHERE t.id=?",(task_id,)).fetchone()
        if (owner is None or tuple(owner)[:4]!=(event.tenant,event.chat,event.actor,topic)
                or owner["repository"] not in allowed):
            raise IntakeRejected("交接任务不属于当前授权话题。")
        row,snapshot=_snapshot(config,db,task_id,now)
        if db.execute("SELECT 1 FROM engineering_context_events WHERE event_key=?",(event.event_key,)).fetchone():
            raise IntakeRejected("此交接消息已处理；如需新交接码，请发送新消息。")
        if db.execute("SELECT 1 FROM engineering_attachments WHERE tenant=? AND chat=? AND actor=? AND message_id=?",
                      (event.tenant,event.chat,event.actor,event.event_id)).fetchone():
            raise IntakeRejected("消息身份已用于附件，不允许重放为交接。")
        code=secrets.token_hex(16)
        db.execute("INSERT INTO engineering_context_events(event_key,context_id,message_id,content_sha256,has_context_note,created_at) "
                   "VALUES (?,?,?,?,0,?)",(event.event_key,row["context_id"],event.event_id,event.content_digest,now))
        db.execute("INSERT INTO engineering_context_event_targets(event_key,repository) VALUES (?,?)",
                   (event.event_key,row["repository"]))
        db.execute("UPDATE engineering_local_handoffs SET status='revoked' WHERE task_id=? AND status='issued'",(task_id,))
        db.execute("INSERT INTO engineering_local_handoffs(code_sha256,event_key,task_id,snapshot_sha256,expires_at,status) "
                   "VALUES (?,?,?,?,?,'issued')",
                   (_digest(code),event.event_key,task_id,_snapshot_digest(snapshot),min(now+TTL_SEC,row["expires_at"])))
    return code


def redeem(config,store,code):
    """Local service-user operator only; no model or remote side effect."""
    if not isinstance(code,str) or not _CODE.fullmatch(code):
        raise IntakeRejected("无效交接码。")
    now=int(time.time())
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='engineering_local_handoffs'").fetchone():
            raise IntakeRejected("未登记有效交接。")
        row=db.execute("SELECT * FROM engineering_local_handoffs WHERE code_sha256=?",(_digest(code),)).fetchone()
        if row is None or row["status"]!="issued" or row["expires_at"]<=now:
            raise IntakeRejected("交接码不存在、过期、已撤销或已使用。")
        _,snapshot=_snapshot(config,db,row["task_id"],now)
        if _snapshot_digest(snapshot)!=row["snapshot_sha256"]:
            raise IntakeRejected("交接快照已改变。")
        if db.execute("UPDATE engineering_local_handoffs SET status='redeemed',redeemed_at=? "
                      "WHERE code_sha256=? AND status='issued' AND expires_at>?",
                      (now,row["code_sha256"],now)).rowcount!=1:
            raise IntakeRejected("交接码已失效。")
    return snapshot
