"""Private task outputs, using the existing attachment bytes and SQLite ledger."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import time
import uuid

from .attachments import (AttachmentStore, AttachmentError, MAX_OUTPUT, MAX_FILES,
                          CONTEXT_QUOTA, SERVICE_QUOTA, MAX_INPUT, RETENTION)

MAX_GENERATED_FILES = 8
OUTPUT_PATH = "/tmp/feishu-output"
SUFFIXES = frozenset((".txt",".log",".md",".csv",".json",".xml",".yaml",".yml",
                      ".pdf",".bin",".hex",".elf",".map",".pcap",".pcapng",
                      ".wav",".pcm",".png",".jpg",".jpeg",".zip",".gz"))
SECRET_NAME = re.compile(r"(?i)(?:secret|credential|password|private.?key|auth\.json|token)")
SECRET_BYTES = re.compile(rb"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|"
                          rb"\b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9_]{12,}|"
                          rb"bearer[ \t]+[a-z0-9._~-]{12,})|"
                          rb"(?:api[_-]?key|password|access[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{8,})")


def staging_root(config):
    return config.state_db.parent / "feishu-output-staging"


def _private_dir(path):
    info = path.lstat()
    if (path.resolve() != path.absolute() or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise AttachmentError("artifact_stage_not_private")


def validate_stage(config, path):
    root = staging_root(config)
    if (not isinstance(path, Path) or path.parent != root
            or not re.fullmatch(r"task-[1-9][0-9]{0,18}",path.name)):
        raise AttachmentError("invalid_artifact_stage")
    _private_dir(root)
    _private_dir(path)
    targets = [repo.worktree_root for repo in config.repositories.values() if repo.worktree_root is not None]
    if config.agent_codex_home is not None:
        targets.append(config.agent_codex_home)
    if any(root == target or root in target.parents or target in root.parents for target in targets):
        raise AttachmentError("artifact_stage_overlaps_writable_root")
    return path


def prepare_stage(config, task_id):
    if type(task_id) is not int or not 0 < task_id < 10**19:
        raise AttachmentError("invalid_artifact_task")
    root = staging_root(config)
    root.mkdir(mode=0o700,exist_ok=True)
    _private_dir(root)
    path = root / ("task-" + str(task_id))
    path.mkdir(mode=0o700)  # refuse stale or already existing stage
    return validate_stage(config,path)


def _safe_name(name):
    return (isinstance(name,str) and 0 < len(name) <= 128 and name.isprintable()
            and not name.startswith(".") and "/" not in name and "\\" not in name
            and Path(name).suffix.lower() in SUFFIXES and not SECRET_NAME.search(name))


def _safe_bytes(config, data):
    if not 0 < len(data) <= MAX_OUTPUT:
        raise AttachmentError("artifact_size_limit")
    secrets = (config.app_secret,config.agent_openai_api_key,
               config.agent_github_read_token,config.agent_github_write_token)
    if any(secret and secret.encode() in data for secret in secrets) or SECRET_BYTES.search(data):
        raise AttachmentError("artifact_sensitive_content")


def _read_output(path):
    fd = os.open(str(path),os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
    with os.fdopen(fd,"rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_nlink != 1 or not 0 < before.st_size <= MAX_OUTPUT):
            raise AttachmentError("artifact_not_bounded_regular_file")
        data = stream.read(MAX_OUTPUT+1)
        after = os.fstat(stream.fileno())
        if (len(data) != before.st_size or
                (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns) !=
                (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns)):
            raise AttachmentError("artifact_changed_during_capture")
        return data


def publish_artifacts(config, store, task_id, binding, report):
    """Capture only after the native process has stopped and local delivery passed.

    Returns IDs, not a message upload. Retrieval remains owner/topic/explicit
    single-chat /file ID. Outputs are not eligible for automatic input binding.
    """
    from ..feishu_codex_bot import engineering_policy_digest
    repo = config.repositories.get(binding["repo"])
    if (repo is None or not config.sender_allowed(binding["actor"],repo)
            or binding["chat"] != config.target_chat_id
            or engineering_policy_digest(config,repo,binding["mode"],os.getuid()) != binding["policy_sha256"]):
        raise AttachmentError("artifact_scope_changed")
    root = staging_root(config)
    stage = root / ("task-" + str(task_id))
    sources = []
    if stage.exists() or stage.is_symlink():
        if binding["mode"] != "edit":
            raise AttachmentError("artifact_stage_requires_edit_task")
        validate_stage(config,stage)
        with os.scandir(stage) as items:
            for item in items:
                if len(sources) >= MAX_GENERATED_FILES or not _safe_name(item.name):
                    raise AttachmentError("artifact_name_or_count_limit")
                if not item.is_file(follow_symlinks=False):
                    raise AttachmentError("artifact_not_regular")
                sources.append(Path(item.path))
    store_files = AttachmentStore(store)
    created = []
    records = []
    committed = False

    def save(name, data):
        _safe_bytes(config,data)
        identity = uuid.uuid4().hex
        dest = store_files._file(identity)
        fd = os.open(str(dest),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        created.append(dest)
        with os.fdopen(fd,"wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        records.append((identity,name,len(data),hashlib.sha256(data).hexdigest()))

    try:
        if report:
            save("task-"+str(task_id)+"-report.md",report.encode("utf-8"))
        for path in sorted(sources):
            save(path.name,_read_output(path))
        if not records:
            return []
        fd = os.open(str(store_files.root),os.O_RDONLY|os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT t.status,t.repository,x.context_id,x.policy_sha256,c.tenant,c.chat,c.actor,c.topic "
                             "FROM tasks t JOIN engineering_context_tasks x ON t.id=x.task_id "
                             "JOIN engineering_contexts c ON x.context_id=c.context_id WHERE t.id=?",
                             (task_id,)).fetchone()
            if (row is None or row["status"] != "running" or row["repository"] != binding["repo"]
                    or any(row[key]!=binding[key] for key in ("context_id","policy_sha256","tenant","chat","actor","topic"))
                    or db.execute("SELECT 1 FROM engineering_task_artifacts WHERE task_id=?",(task_id,)).fetchone()
                    or db.execute("SELECT 1 FROM task_cancel_requests WHERE task_id=?",(task_id,)).fetchone()):
                raise AttachmentError("artifact_task_receipt_changed")
            expr = "COALESCE(SUM(CASE WHEN state='receiving' THEN ? ELSE size END),0)"
            service = db.execute("SELECT "+expr+" FROM engineering_attachments WHERE state IN ('ready','receiving')",
                                 (MAX_INPUT,)).fetchone()[0]
            count, used = db.execute("SELECT COUNT(*),"+expr+" FROM engineering_attachments WHERE context_id=? AND state IN ('ready','receiving')",
                                     (MAX_INPUT,binding["context_id"])).fetchone()
            total = sum(record[2] for record in records)
            if (count+len(records)>MAX_FILES or used+total>CONTEXT_QUOTA or service+total>SERVICE_QUOTA):
                raise AttachmentError("artifact_quota_exceeded")
            now = int(time.time())
            for identity,name,size,digest in records:
                db.execute("INSERT INTO engineering_attachments "
                           "(attachment_id,context_id,tenant,chat,actor,message_id,repository,kind,name,key_sha256,state,size,sha256,created_at,expires_at) "
                           "VALUES (?,?,?,?,?,?,?,'artifact',?,?,'ready',?,?,?,?)",
                           (identity,binding["context_id"],binding["tenant"],binding["chat"],binding["actor"],
                            "artifact:"+str(task_id)+":"+identity,binding["repo"],name,digest,size,digest,now,now+RETENTION))
                db.execute("INSERT INTO engineering_task_artifacts VALUES (?,?)",(task_id,identity))
        committed = True
        if sources or stage.is_dir():
            try:
                shutil.rmtree(validate_stage(config,stage))
            except (OSError,AttachmentError):
                pass
        return [{"id":x[0],"name":x[1],"size":x[2],"sha256":x[3]} for x in records]
    finally:
        if not committed:
            for path in created:
                try:
                    path.unlink()
                except OSError:
                    pass


def cleanup_stages(config,store):
    root = staging_root(config)
    if not root.exists():
        return
    _private_dir(root)
    with os.scandir(root) as items:
        # Sweep only old inactive task directories, never a live/queued stage.
        for item in items:
            if not item.is_dir(follow_symlinks=False) or not re.fullmatch(r"task-[1-9][0-9]{0,18}",item.name):
                continue
            if item.stat(follow_symlinks=False).st_mtime > time.time()-RETENTION:
                continue
            task_id = int(item.name[5:])
            if store.task_status(task_id) in ("queued","running"):
                continue
            shutil.rmtree(validate_stage(config,Path(item.path)))
