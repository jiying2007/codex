"""Authenticated Feishu control of the current isolated native turn.

The SQLite ledger is the same ledger used by ingress and the worker. Raw
approval parameters and question answers live only in the current process or
native history, not in controller receipts. Restart invalidates all old tokens.
No privilege expansion or unverified external-tool approval is supported.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import threading
import time
import uuid

from .models import IntakeRejected
from .native_session import INTERACTION_TIMEOUT_SEC

QUESTION = "item/tool/requestUserInput"
COMMAND = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"
PERMISSIONS = "item/permissions/requestApproval"
MCP = "mcpServer/elicitation/request"
ID = re.compile(r"[a-f0-9]{32}\Z")
TTL = INTERACTION_TIMEOUT_SEC


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _native_id(value):
    if type(value) not in (int, str):
        raise IntakeRejected("invalid_native_request_id")
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _questions(params):
    questions = params.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= 5:
        raise IntakeRejected("unsupported_native_questions")
    result = {}
    for question in questions:
        if not isinstance(question, dict) or question.get("isSecret", False) is not False:
            raise IntakeRejected("secret_question_requires_local_operator")
        key = question.get("id")
        label = question.get("question")
        options = question.get("options")
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key)
                or key in result or not isinstance(label, str) or not 0 < len(label) <= 800
                or options is not None and (not isinstance(options, list) or not 1 <= len(options) <= 12)):
            raise IntakeRejected("invalid_native_question")
        labels = []
        for option in options or []:
            value = option.get("label") if isinstance(option, dict) else None
            if not isinstance(value, str) or not 0 < len(value) <= 160 or value in labels:
                raise IntakeRejected("invalid_native_question_option")
            labels.append(value)
        result[key] = (label, labels, question.get("isOther") is True or not labels)
    return result


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise IntakeRejected("duplicate_answer_key")
        result[key] = value
    return result


def scoped_file_permissions(params,binding,*,host_root=None,protected=()):
    """Confirm exact file reads or empty write directories inside the workspace.

    The qualified native Linux sandbox treats a writable root as a directory;
    granting a file as a write root can crash it. Never approve such grants.
    Reject network, special/glob paths, nonempty write directories, unknown
    environments and session-wide grants. The fixture
    may supply its explicitly mapped host root; production uses native cwd.
    """
    def reject():
        raise IntakeRejected("该原生请求不属于已允许的普通文件读取或空子目录写入；禁止扩大权限。")
    if (binding is None or binding.mode not in ("read-only","workspace-write")
            or not isinstance(params,dict) or params.get("cwd")!=binding.cwd
            or params.get("threadId")!=binding.thread_id
            or params.get("environmentId") not in (None,"local")):
        reject()
    permissions=params.get("permissions")
    if not isinstance(permissions,dict) or set(permissions)-{"fileSystem","network"}:
        reject()
    network=permissions.get("network")
    if network is not None and (not isinstance(network,dict) or set(network)!={"enabled"}
                                or network["enabled"] is not False):
        reject()
    fs=permissions.get("fileSystem")
    if (not isinstance(fs,dict) or set(fs)-{"entries","read","write","globScanMaxDepth"}
            or fs.get("globScanMaxDepth") is not None):
        reject()
    entries=fs.get("entries")
    if not isinstance(entries,list) or not 1<=len(entries)<=8:
        reject()
    runtime=pathlib.PurePosixPath(binding.cwd)
    host=pathlib.Path(host_root if host_root is not None else binding.cwd)
    try:
        if (not runtime.is_absolute() or str(runtime)!=binding.cwd or not host.is_absolute()
                or host.resolve(strict=True)!=host or not host.is_dir()):
            reject()
    except (OSError,RuntimeError):
        reject()
    normalized=[]
    seen=set()
    for entry in entries:
        if (not isinstance(entry,dict) or set(entry)!={"path","access"}
                or entry["access"] not in ("read","write")
                or (entry["access"]=="write" and binding.mode!="workspace-write")):
            reject()
        path=entry["path"]
        if (not isinstance(path,dict) or set(path)!={"type","path"} or path["type"]!="path"
                or not isinstance(path["path"],str) or not 0<len(path["path"])<=512
                or not path["path"].isprintable() or "\\" in path["path"]):
            reject()
        native=pathlib.PurePosixPath(path["path"])
        try:
            rel=native.relative_to(runtime)
            if (str(native)!=path["path"] or not rel.parts
                    or any(part.startswith(".") or part.lower() in
                           ("auth.json","credentials.json","secrets.yaml","id_rsa","id_ed25519")
                           or part.lower().endswith((".pem",".p12",".pfx",".key"))
                           for part in rel.parts)):
                reject()
            actual=host.joinpath(*rel.parts)
            if actual.resolve(strict=True)!=actual:
                reject()
            for blocked in protected:
                blocked=pathlib.Path(blocked)
                if actual==blocked or blocked in actual.parents or actual in blocked.parents:
                    reject()
            meta=actual.lstat()
            if meta.st_uid!=os.getuid() or meta.st_mode&0o022:
                reject()
            if entry["access"]=="read":
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink!=1:
                    reject()
            else:
                # Codex expects directory-valued write roots. A pre-existing
                # empty real subdirectory is the only admissible write grant;
                # no sibling, parent, .git or arbitrary broad root is added.
                if not stat.S_ISDIR(meta.st_mode) or any(actual.iterdir()):
                    reject()
        except (OSError,ValueError,RuntimeError):
            reject()
        key=(entry["access"],str(native))
        if key in seen:
            reject()
        seen.add(key)
        normalized.append({"path":{"type":"path","path":str(native)},"access":entry["access"]})
    # The pinned protocol may include its legacy projection alongside entries.
    # A conflicting projection must never be accepted.
    for access in ("read","write"):
        projection=fs.get(access)
        if projection is not None:
            if (not isinstance(projection,list) or any(not isinstance(x,str) for x in projection)
                    or len(set(projection))!=len(projection)
                    or set(projection)!={value for mode,value in seen if mode==access}):
                reject()
    return {"permissions":{"fileSystem":{"entries":normalized}},"scope":"turn"}


def permission_protected_paths(config):
    values=[config.state_db,config.lock_file,*config.deny_read_paths]
    values.extend(config.state_db.with_name(config.state_db.name+suffix) for suffix in ("-wal","-shm"))
    values.extend(config.state_db.parent/name for name in
                  ("feishu-pending-jobs","feishu-attachments","feishu-output-staging"))
    if config.agent_codex_home is not None:
        values.append(config.agent_codex_home)
    return tuple(values)


def response_for(method, params, action, body="", *, binding=None,host_root=None,protected=()):
    if action == "approve":
        if method==PERMISSIONS and binding is not None and not body:
            return scoped_file_permissions(params,binding,host_root=host_root,protected=protected)
        # Command/file-change accept can bypass the inner sandbox.
        raise IntakeRejected("当前安全策略不允许飞书批准沙箱外执行或权限扩张；请拒绝请求或停止任务。")
    if action == "deny":
        if method in (COMMAND, FILE):
            return {"decision": "decline"}
        if method == PERMISSIONS:
            return {"permissions": {}, "scope": "turn"}
        if method == MCP:
            return {"action": "decline", "content": None}
        raise IntakeRejected("用户问题请使用 /answer 或 /cancel。")
    if action != "answer" or method != QUESTION:
        raise IntakeRejected("回答类型与原生请求不匹配。")
    questions = _questions(params)
    try:
        values = json.loads(body, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        raise IntakeRejected("请用 JSON 对象按问题ID回答。") from None
    if not isinstance(values, dict) or set(values) != set(questions):
        raise IntakeRejected("必须准确回答全部原生问题ID。")
    answers = {}
    for key, value in values.items():
        _, labels, allow_other = questions[key]
        if (not isinstance(value, str) or not 0 < len(value.strip()) <= 1000
                or "\x00" in value or not allow_other and value not in labels):
            raise IntakeRejected("回答不符合原生选项或长度限制。")
        answers[key] = {"answers": [value]}
    return {"answers": answers}


def ensure_native_schema(db):
    """One native receipt schema for both local MCP and Feishu ingress."""
    db.executescript("""
    CREATE TABLE IF NOT EXISTS engineering_native_interactions (
        interaction_id TEXT PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
        generation TEXT NOT NULL, native_id TEXT NOT NULL, method TEXT NOT NULL,
        thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, params_sha256 TEXT NOT NULL,
        expires_at INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN
            ('pending','submitting','submitted','resolved','invalidated','unknown')),
        decision_event TEXT UNIQUE, decision_sha256 TEXT,
        UNIQUE(generation,native_id)
    );
    CREATE TABLE IF NOT EXISTS engineering_native_turns (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
        generation TEXT NOT NULL, thread_id TEXT NOT NULL,
        turn_id TEXT NOT NULL DEFAULT '', accounting_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('intent','completed','interrupted','failed','unknown'))
    );
    CREATE TABLE IF NOT EXISTS engineering_native_goals (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
        token_budget INTEGER NOT NULL,
        objective_sha256 TEXT NOT NULL DEFAULT '',
        observed_status TEXT NOT NULL DEFAULT '',
        tokens_used INTEGER NOT NULL DEFAULT 0,
        seconds_used INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS engineering_native_goal_turns (
        task_id INTEGER NOT NULL REFERENCES engineering_native_goals(task_id),
        sequence INTEGER NOT NULL,
        turn_id TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK(status IN ('intent','completed','interrupted','failed','unknown')),
        PRIMARY KEY(task_id,sequence)
    );
            """)


def invalidate_native_state(db):
    """Run only under the sole consumer's startup recovery transaction."""
    db.execute("UPDATE engineering_native_interactions SET status='invalidated' WHERE status='pending'")
    db.execute("UPDATE engineering_native_interactions SET status='unknown' WHERE status IN ('submitting','submitted')")
    db.execute("UPDATE engineering_native_turns SET status='unknown' WHERE status='intent'")
    db.execute("UPDATE engineering_native_goal_turns SET status='unknown' WHERE status='intent'")


def redact_native_text(config, text):
    """Do not expose configured controller credentials in outward text.

    This is defense in depth, not a complete secret-discovery guarantee.
    """
    for name in ("app_secret","agent_openai_api_key","agent_github_read_token","agent_github_write_token"):
        secret = getattr(config,name,"")
        if isinstance(secret,str) and secret:
            text = text.replace(secret,"[redacted]")
    return re.sub(r"(?i)\b(?:bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,})",
                  "[redacted]",text)


class NativeInteractions:
    def __init__(self, config, store, executor, send):
        self.config, self.store, self.executor, self.send = config, store, executor, send
        self._lock = threading.RLock()
        self._live = {}
        self._requests = {}
        self._notify_slots = threading.BoundedSemaphore(2)

    def _scope(self, task_id, event=None, topic=None, allowed=None):
        binding = self.executor.binding(task_id) if self.executor is not None else None
        if binding is None or binding["status"] != "running":
            raise IntakeRejected("当前没有可控制的远程原生回合。")
        if (self.executor._policy(binding["repo"], binding["mode"], binding["actor"], binding["chat"])
                != binding["policy_sha256"]):
            raise IntakeRejected("当前研发授权已改变。")
        if event is not None and (
                (binding["tenant"], binding["chat"], binding["actor"], binding["topic"]) !=
                (event.tenant, event.chat, event.actor, topic) or binding["repo"] not in allowed):
            raise IntakeRejected("原生请求不属于当前授权话题。")
        if self.store.cancel_requested(task_id):
            raise IntakeRejected("任务已请求停止。")
        return binding

    def attach(self, task_id, session):
        binding = self._scope(task_id)
        with self._lock:
            if task_id in self._live:
                raise IntakeRejected("native_controller_already_attached")
            self._live[task_id] = session
        return binding

    def _safe(self, value):
        # Exact configured credentials plus common token forms. Do not send
        # arbitrary command output, environment, proposed patches or URLs.
        value = value if isinstance(value, str) else ""
        value = redact_native_text(self.config,value)
        return "".join(ch if ch.isprintable() else " " for ch in value)[:800]

    def _render(self, identity, token, params, session=None):
        title = "原生交互 " + identity + "（" + token.method + "）"
        if token.method == QUESTION:
            questions = _questions(params)
            lines = [title]
            for key, (question, labels, other) in questions.items():
                lines.append(key + "：" + self._safe(question))
                if labels:
                    lines.append("选项：" + " / ".join(self._safe(x) for x in labels))
                if other:
                    lines.append("允许自定义非敏感回答。")
            lines.append("同一话题回复 /answer " + identity + ' {"问题ID":"回答"}；勿发送密码或密钥。')
            return "\n".join(lines)
        if token.method==PERMISSIONS and session is not None:
            try:
                response=scoped_file_permissions(params,session.binding,protected=permission_protected_paths(self.config))
                root=pathlib.PurePosixPath(session.binding.cwd)
                paths=[entry["access"]+" "+self._safe(str(pathlib.PurePosixPath(entry["path"]["path"]).relative_to(root)))
                       for entry in response["permissions"]["fileSystem"]["entries"]]
                return (title+"\n仅确认当前工作区已允许的普通文件读取或空子目录写入（仅本回合；不增加网络或命令权限）：\n"+
                        "\n".join(paths)+"\n同话题回复 /approve "+identity+" 或 /deny "+identity)
            except IntakeRejected:
                pass
        # Raw commands, file changes and network targets are intentionally
        # not exposed by this restrictive adapter; they are untrusted.
        return (title + "\n该请求可能扩大内层沙箱或外部工具权限，当前策略不允许批准。"
                "\n可回复 /deny " + identity + " 拒绝，或 /cancel 停止研发。")

    def _notify(self, binding, message):
        if not self._notify_slots.acquire(blocking=False):
            return  # /pending is the recovery path; no duplicate paid turn
        def deliver():
            try:
                self.send(binding["chat"], message, binding["message_id"])
            except Exception:
                pass
            finally:
                self._notify_slots.release()
        try:
            threading.Thread(target=deliver, name="native-interaction-notify", daemon=True).start()
        except Exception:
            self._notify_slots.release()

    def register(self, task_id, token, params):
        binding = self._scope(task_id)
        identity = uuid.uuid4().hex
        if _hash(params) != token.params_sha256:
            raise IntakeRejected("native_request_payload_changed")
        with self._lock:
            session = self._live.get(task_id)
            if session is None or token.generation != session.connection.generation:
                return False
            message = self._render(identity, token, params,session)
            with self.store._connect() as db:
                db.execute("INSERT INTO engineering_native_interactions "
                           "(interaction_id,task_id,generation,native_id,method,thread_id,turn_id,params_sha256,expires_at,status) "
                           "VALUES (?,?,?,?,?,?,?,?,?,'pending')",
                           (identity,task_id,token.generation,_native_id(token.request_id),token.method,
                            token.thread_id,token.turn_id,token.params_sha256,int(time.time())+TTL))
            self._requests[identity] = (task_id, token, params)
        self._notify(binding, message)
        return True

    def resolved(self, task_id, generation, request_id):
        with self._lock:
            with self.store._connect() as db:
                db.execute("UPDATE engineering_native_interactions SET status='resolved' WHERE "
                           "task_id=? AND generation=? AND native_id=? AND status IN ('pending','submitting','submitted')",
                           (task_id,generation,_native_id(request_id)))
            for identity, (tid, token, _) in list(self._requests.items()):
                if tid == task_id and token.generation == generation and _native_id(token.request_id) == _native_id(request_id):
                    self._requests.pop(identity, None)

    def detach(self, task_id):
        with self._lock:
            self._live.pop(task_id, None)
            for identity, (tid, _, _) in list(self._requests.items()):
                if tid == task_id:
                    self._requests.pop(identity, None)
            with self.store._connect() as db:
                db.execute("UPDATE engineering_native_interactions SET status='invalidated' WHERE task_id=? AND status='pending'",
                           (task_id,))
                db.execute("UPDATE engineering_native_interactions SET status='unknown' WHERE task_id=? "
                           "AND status IN ('submitting','submitted')", (task_id,))

    def started(self, task_id, thread_id, turn_id):
        binding = self._scope(task_id)
        self._notify(binding, "任务 #" + str(task_id) + " 原生回合已启动；可使用 /pending 或 /steer " + str(task_id) + " <要求>。")

    def sessions(self, event, allowed):
        """Read-only inventory of the actor's latest per-topic repository tasks."""
        if not allowed:
            return "当前没有已授权研发会话。"
        aliases = sorted(allowed)
        # Do not return task bodies, filenames, private paths, or other actors' metadata.
        placeholders = ",".join("?" for _ in aliases)
        with self.store._connect() as db:
            rows = db.execute(
                "SELECT t.id,t.repository,t.mode,t.status,c.topic,n.status AS native_status,"
                "(SELECT COUNT(*) FROM engineering_native_interactions i WHERE i.task_id=t.id "
                "AND i.status='pending' AND i.expires_at>?) AS awaiting "
                "FROM engineering_contexts c JOIN engineering_context_tasks x ON x.context_id=c.context_id "
                "JOIN tasks t ON t.id=x.task_id LEFT JOIN engineering_native_turns n ON n.task_id=t.id "
                "WHERE c.tenant=? AND c.chat=? AND c.actor=? AND t.repository IN ("+placeholders+") "
                "AND t.id=(SELECT MAX(y.task_id) FROM engineering_context_tasks y JOIN tasks q ON q.id=y.task_id "
                "WHERE y.context_id=c.context_id AND q.repository=t.repository) "
                "ORDER BY t.id DESC LIMIT 30",
                (int(time.time()),event.tenant,event.chat,event.actor,*aliases)).fetchall()
        if not rows:
            return "当前会话中没有你的已授权研发任务。"
        lines = ["你的研发会话（最近30个仓库/话题；仅状态，不读取历史正文）"]
        for row in rows:
            lines.append("#"+str(row["id"])+" "+row["repository"]+" "+row["mode"]+" "+row["status"]+
                         (" / native="+row["native_status"] if row["native_status"] else "")+
                         (" / 待确认="+str(row["awaiting"]) if row["awaiting"] else "")+" / "+row["topic"])
        lines.append("请回复对应原话题继续、查看 /pending 或发送 /steer <任务ID> <要求>；不会按全局最后会话猜测路由。")
        return "\n".join(lines)

    def pending(self, event, topic, allowed):
        with self._lock:
            snapshot = list(self._requests.items())
        messages = []
        for identity, (task_id, token, params) in snapshot:
            try:
                self._scope(task_id, event, topic, allowed)
            except IntakeRejected:
                continue
            with self.store._connect() as db:
                row = db.execute("SELECT status,expires_at FROM engineering_native_interactions WHERE interaction_id=?",
                                 (identity,)).fetchone()
            if row is not None and row["status"] == "pending" and row["expires_at"] > int(time.time()):
                with self._lock:
                    session=self._live.get(task_id)
                messages.append(self._render(identity,token,params,session))
        return "\n\n".join(messages[:5])[:12000] if messages else "当前授权话题无有效待确认请求。"

    def respond(self, event, topic, allowed, identity, action, body):
        if not isinstance(identity,str) or not ID.fullmatch(identity):
            raise IntakeRejected("invalid_interaction_id")
        with self._lock:
            entry = self._requests.get(identity)
            if entry is None:
                raise IntakeRejected("请求已解除、过期或不属于当前运行实例。")
            task_id, token, params = entry
            scope = self._scope(task_id, event, topic, allowed)
            session = self._live.get(task_id)
            if session is None:
                raise IntakeRejected("原生运行实例已离线。")
            if _hash(params) != token.params_sha256:
                raise IntakeRejected("native_request_payload_changed")
            if redact_native_text(self.config,body) != body:
                raise IntakeRejected("禁止通过原生回答传递凭据。")
            response = response_for(token.method,params,action,body,binding=session.binding,
                                    protected=permission_protected_paths(self.config))
            # Claim durable intent before writing the original RPC once.
            with self.store._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM engineering_native_interactions WHERE interaction_id=?",
                                 (identity,)).fetchone()
                if (row is None or row["status"] != "pending" or row["expires_at"] <= int(time.time())
                        or row["generation"] != token.generation or row["params_sha256"] != token.params_sha256
                        or row["native_id"] != _native_id(token.request_id)):
                    raise IntakeRejected("原生交互回执不再有效。")
                if db.execute("SELECT 1 FROM engineering_native_interactions WHERE decision_event=?",
                              (event.event_key,)).fetchone():
                    raise IntakeRejected("同一飞书确认消息已处理。")
                if db.execute("SELECT 1 FROM engineering_context_events WHERE event_key=?",
                              (event.event_key,)).fetchone():
                    raise IntakeRejected("同一飞书消息已登记。")
                db.execute("INSERT INTO engineering_context_events "
                           "(event_key,context_id,message_id,content_sha256,has_context_note,created_at) VALUES (?,?,?,?,0,?)",
                           (event.event_key,scope["context_id"],event.event_id,event.content_digest,int(time.time())))
                db.execute("INSERT INTO engineering_context_event_targets(event_key,repository) VALUES (?,?)",
                           (event.event_key,scope["repo"]))
                db.execute("UPDATE engineering_native_interactions SET status='submitting',decision_event=?,decision_sha256=? "
                           "WHERE interaction_id=?",
                           (event.event_key,_hash(response),identity))
        def authorize(candidate, payload):
            self._scope(task_id, event, topic, allowed)
            if action=="approve":
                # Re-evaluate file identity and the currently bound native
                # policy immediately before consuming the original RPC.
                if response_for(token.method,params,action,body,binding=session.binding,
                                protected=permission_protected_paths(self.config))!=payload:
                    return False
            with self.store._connect() as db:
                row = db.execute("SELECT status,decision_event,decision_sha256,expires_at FROM "
                                 "engineering_native_interactions WHERE interaction_id=?", (identity,)).fetchone()
            return (candidate == token and row is not None and row["status"] == "submitting"
                    and row["decision_event"] == event.event_key and row["decision_sha256"] == _hash(payload)
                    and row["expires_at"] > int(time.time()))
        try:
            session.respond(token, response, authorize=authorize)
        except Exception:
            with self.store._connect() as db:
                db.execute("UPDATE engineering_native_interactions SET status='unknown' "
                           "WHERE interaction_id=? AND status='submitting'", (identity,))
            raise IntakeRejected("原生响应效果未知，不自动重发。请查询当前状态。") from None
        with self.store._connect() as db:
            db.execute("UPDATE engineering_native_interactions SET status='submitted' "
                       "WHERE interaction_id=? AND status='submitting'", (identity,))
        return "已发送精确原生响应；等待原生请求解除及实际执行结果。"

    def steer(self, event, topic, allowed, task_id, text):
        if redact_native_text(self.config,text) != text:
            raise IntakeRejected("禁止通过原生干预传递凭据。")
        self._scope(task_id, event, topic, allowed)
        with self._lock:
            session = self._live.get(task_id)
        if session is None:
            raise IntakeRejected("当前没有活动原生回合。")
        # Inbound message deduplication uses the existing private receipt table;
        # durable intent is written before steering. Never silently replay.
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM engineering_context_events WHERE event_key=?",
                          (event.event_key,)).fetchone():
                raise IntakeRejected("同一干预消息已登记，不重发。")
            scope = self._scope(task_id, event, topic, allowed)
            db.execute("INSERT INTO engineering_context_events "
                       "(event_key,context_id,message_id,content_sha256,has_context_note,created_at) VALUES (?,?,?,?,0,?)",
                       (event.event_key,scope["context_id"],event.event_id,event.content_digest,int(time.time())))
            db.execute("INSERT INTO engineering_context_event_targets(event_key,repository) VALUES (?,?)",
                       (event.event_key,scope["repo"]))
        session.steer(text, authorize=lambda *_: bool(self._scope(task_id,event,topic,allowed)))
        return "原生回合已确认接收本次干预；未撤销此前执行效果。"
