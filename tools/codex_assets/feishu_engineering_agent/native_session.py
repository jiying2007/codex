"""Native single-thread controller for an isolated accounting unit.

The caller owns subprocess isolation, billing admission, authenticated interaction
routing and durable effects. No automatic approval or retry is performed here.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import PurePosixPath
import threading
import time
import uuid

from .native_rpc import NativeRpc, RpcFault, ServerRequestToken


REQUEST_METHODS = frozenset((
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
))
MAX_TEXT = 48000
MAX_RESULT_TEXT = 12000
INTERACTION_TIMEOUT_SEC = 300
MAX_GOAL_TURNS = 32
MIN_GOAL_TOKENS = 1000
MAX_GOAL_TOKENS = 200000
GOAL_STATUSES = frozenset(('active','paused','blocked','usageLimited','budgetLimited','complete'))


def valid_goal_budget(value):
    return type(value) is int and MIN_GOAL_TOKENS<=value<=MAX_GOAL_TOKENS


def native_server_args(config, accounting_id=None, *, goal_token_budget=0, scoped_permissions=False):
    """One production and qualification command constructor, no exec fallback."""
    from .budget import provider_overrides, provider_session_overrides
    args = provider_overrides(config)
    if accounting_id is not None:
        args.extend(provider_session_overrides(accounting_id))
    if goal_token_budget and not valid_goal_budget(goal_token_budget):
        raise NativeTurnError("invalid_goal_token_budget")
    goal_args = ["-c", "features.goals=true", "-c", "goals.max_goal_token_budget="+str(goal_token_budget)] if goal_token_budget else ["-c", "features.goals=false"]
    return args + goal_args + [
        "-c", 'approval_policy="on-request"',
        "-c", 'sandbox_workspace_write.network_access=false',
        # Default-mode user questions remain explicit native interactions.
        "-c", 'features.default_mode_request_user_input=true',
        "-c", "features.request_permissions_tool="+("true" if scoped_permissions else "false"),
        # include_only is a filter, not an environment source. The native
        # Linux sandbox launcher needs a real PATH to find system Bubblewrap.
        # Do not inherit the server's dedicated provider credential.
        "-c", 'shell_environment_policy.inherit="none"',
        "-c", 'shell_environment_policy.set.PATH="/usr/local/bin:/usr/bin:/bin"',
        "-c", 'shell_environment_policy.include_only=["PATH","HOME","LANG","LC_ALL","LC_CTYPE","TERM","TMPDIR"]',
        "app-server", "--listen", "stdio://",
    ]


class NativeTurnError(RuntimeError):
    """Native effect may be unknown; never automatically replay a paid turn."""


def _identifier(value):
    if not isinstance(value, str):
        raise NativeTurnError("invalid_native_identifier")
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, AttributeError):
        raise NativeTurnError("invalid_native_identifier") from None
    return value


def _input(text):
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT or "\x00" in text:
        raise NativeTurnError("invalid_turn_input")
    return [{"type": "text", "text": text, "text_elements": []}]


@dataclass(frozen=True)
class ThreadBinding:
    thread_id: str
    cwd: str
    model: str
    provider: str
    mode: str


@dataclass(frozen=True)
class TurnReceipt:
    thread_id: str
    turn_id: str
    status: str
    text: str


class NativeSession:
    def __init__(self, connection: NativeRpc):
        self.connection = connection
        self._lock = threading.RLock()
        self.binding = None
        self._initialized = False
        self._used = False
        self._active_turn = ""
        self._finished = False
        self._requests = {}
        self._request_deadlines = {}
        self._terminal_verified = False
        self._goal_running = False
        self._goal_stop_requested = False

    def _call(self, method, params, timeout):
        return self.connection.call(method, params, request_id=uuid.uuid4().hex, timeout=timeout)

    def initialize(self, timeout=15):
        if self._initialized:
            raise NativeTurnError("already_initialized")
        result = self._call("initialize", {
            "clientInfo": {"name": "feishu_engineering", "title": "Feishu engineering", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, timeout)
        if not isinstance(result, dict) or not isinstance(result.get("userAgent"), str) or not result["userAgent"]:
            raise NativeTurnError("invalid_initialize_result")
        self.connection.notify("initialized", {}, timeout=timeout)
        self._initialized = True

    def open_thread(self, *, cwd, model, provider, mode, resume_id=None, timeout=30):
        if not self._initialized or self.binding is not None:
            raise NativeTurnError("invalid_thread_open_state")
        if (not isinstance(cwd, str) or not PurePosixPath(cwd).is_absolute()
                or ".." in PurePosixPath(cwd).parts or "\x00" in cwd
                or mode not in ("read-only", "workspace-write")
                or not isinstance(model, str) or not model or len(model) > 256
                or not isinstance(provider, str) or not provider or len(provider) > 128):
            raise NativeTurnError("invalid_thread_policy")
        params = {"cwd": cwd, "model": model, "modelProvider": provider,
                  "approvalPolicy": "on-request", "approvalsReviewer": "user", "sandbox": mode}
        if resume_id is None:
            params["ephemeral"] = False
            method = "thread/start"
        else:
            params.update(threadId=_identifier(resume_id), excludeTurns=True)
            method = "thread/resume"
        result = self._call(method, params, timeout)
        if not isinstance(result, dict) or not isinstance(result.get("thread"), dict):
            raise NativeTurnError("invalid_thread_receipt")
        thread = result["thread"]
        thread_id = _identifier(thread.get("id"))
        sandbox = result.get("sandbox")
        status = thread.get("status")
        sandbox_type = "workspaceWrite" if mode == "workspace-write" else "readOnly"
        if (resume_id is not None and thread_id != resume_id
                or result.get("cwd") != cwd or thread.get("cwd") != cwd
                or result.get("model") != model or result.get("modelProvider") != provider
                or thread.get("modelProvider") != provider or thread.get("ephemeral") is not False
                or result.get("approvalPolicy") != "on-request"
                or result.get("approvalsReviewer") != "user"
                or not isinstance(sandbox, dict) or sandbox.get("type") != sandbox_type
                or sandbox.get("networkAccess", False) is not False
                or not isinstance(status, dict) or status.get("type") != "idle"):
            raise NativeTurnError("thread_policy_or_identity_mismatch")
        roots = sandbox.get("writableRoots", [])
        if not isinstance(roots, list) or any(root != cwd for root in roots):
            raise NativeTurnError("unexpected_writable_roots")
        self.binding = ThreadBinding(thread_id, cwd, model, provider, mode)
        return self.binding

    def release_thread(self, timeout=15):
        """Release only our idle or terminal native thread; never delete history."""
        with self._lock:
            if self.binding is None or (self._used and not self._terminal_verified):
                raise NativeTurnError("thread_release_while_running")
            thread_id = self.binding.thread_id
            self._finished = True
        response = self._call("thread/unsubscribe", {"threadId": thread_id}, timeout)
        if not isinstance(response, dict) or response.get("status") != "unsubscribed":
            raise NativeTurnError("thread_release_receipt_invalid")
        return True

    def _set_turn(self, turn_id):
        turn_id = _identifier(turn_id)
        with self._lock:
            if self._active_turn and self._active_turn != turn_id:
                raise NativeTurnError("turn_identity_mismatch")
            self._active_turn = turn_id
        return turn_id

    def _target(self):
        with self._lock:
            if self.binding is None or not self._active_turn or self._finished:
                raise NativeTurnError("no_active_turn")
            return self.binding.thread_id, self._active_turn

    def steer(self, text, *, authorize, timeout=15):
        thread_id, turn_id = self._target()
        payload = _input(text)
        if authorize(thread_id, turn_id, "steer") is not True:
            raise NativeTurnError("control_not_authorized")
        result = self._call("turn/steer", {"threadId": thread_id,
                            "expectedTurnId": turn_id, "input": payload}, timeout)
        if not isinstance(result, dict) or result.get("turnId") != turn_id:
            raise NativeTurnError("steer_receipt_mismatch")

    def interrupt(self, *, authorize, timeout=15):
        with self._lock:
            goal_running = self._goal_running
            if goal_running:
                thread_id,turn_id = self.binding.thread_id,self._active_turn
            else:
                thread_id,turn_id = self._target()
        if authorize(thread_id, turn_id, "interrupt") is not True:
            raise NativeTurnError("control_not_authorized")
        if goal_running:
            with self._lock:
                self._goal_stop_requested=True
            paused=self._call("thread/goal/set",{"threadId":thread_id,"status":"paused","origin":"user"},timeout)
            value=paused.get("goal") if isinstance(paused,dict) else None
            if not isinstance(value,dict) or value.get("threadId")!=thread_id or value.get("status")!="paused":
                raise NativeTurnError("goal_pause_receipt_invalid")
            with self._lock:
                turn_id=self._active_turn
            if not turn_id:
                return
        result = self._call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout)
        if not isinstance(result, dict):
            raise NativeTurnError("interrupt_receipt_invalid")

    def respond(self, token, result, *, authorize, timeout=15):
        # Authorization callback must enforce authenticated actor, persisted
        # policy/expiry, exact original params and method-specific response.
        thread_id, turn_id = self._target()
        if not isinstance(token, ServerRequestToken):
            raise NativeTurnError("invalid_interaction_token")
        key = (type(token.request_id), token.request_id)
        with self._lock:
            if (self._requests.get(key) != token
                    or token.thread_id != thread_id or token.turn_id != turn_id):
                raise NativeTurnError("interaction_scope_mismatch")
            if self._request_deadlines.get(key,0) <= time.monotonic():
                raise NativeTurnError("interaction_timeout")
            if authorize(token, result) is not True:
                raise NativeTurnError("interaction_not_authorized")
            self._requests.pop(key)
        self.connection.respond(token, result, timeout=timeout)

    def run_turn(self, text, *, authorize, on_request, on_resolved=None, on_started=None,
                 timeout=900, interaction_timeout=INTERACTION_TIMEOUT_SEC,
                 goal_token_budget=0,on_goal=None,on_completed=None):
        """Run one turn or one explicitly admitted native Goal accounting unit.

        on_request(token, params) registers a pending interaction, not an
        approval. The authenticated control path may call respond/steer/
        interrupt while this worker keeps reading events.
        """
        if (type(interaction_timeout) not in (int, float) or not 0 < interaction_timeout <= INTERACTION_TIMEOUT_SEC):
            raise NativeTurnError("invalid_interaction_timeout")
        payload = _input(text)
        goal_mode=goal_token_budget!=0
        if goal_mode and (not valid_goal_budget(goal_token_budget) or not all(
                callable(x) for x in (on_goal,on_started,on_completed))):
            raise NativeTurnError("invalid_goal_admission_callbacks")
        with self._lock:
            if self.binding is None or self._used or self._finished:
                raise NativeTurnError("invalid_turn_start_state")
            if authorize(self.binding) is not True:
                raise NativeTurnError("turn_not_authorized")
            self._used = True
            self._goal_running=goal_mode
        deadline = time.monotonic() + timeout
        started = False
        acknowledged = False
        ack_status = None
        terminal = None
        final_text = ""
        fallback_text = ""
        thread_id = self.binding.thread_id
        goal_state=None
        last_turn=""
        last_status=None
        seen_turns=set()
        def checked_goal(value):
            if (not isinstance(value,dict) or value.get("threadId")!=thread_id
                    or value.get("objective")!=text or type(value.get("tokenBudget")) is not int
                    or value["tokenBudget"]!=goal_token_budget or value.get("status") not in GOAL_STATUSES
                    or any(type(value.get(k)) is not int or value[k]<0 for k in ("tokensUsed","timeUsedSeconds"))):
                raise NativeTurnError("goal_identity_or_budget_changed")
            if value["status"]=="active" and value["tokensUsed"]>=goal_token_budget:
                raise NativeTurnError("goal_active_after_token_limit")
            return value
        # The start response and notifications may interleave. Only an exact
        # turn/started notification or exact start response establishes identity.
        # A server request can never establish its own authority.
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                method="thread/goal/set" if goal_mode else "turn/start"
                params=({"threadId":thread_id,"objective":text,"tokenBudget":goal_token_budget,
                         "status":"active","origin":"user"} if goal_mode else
                        {"threadId":thread_id,"input":payload})
                launch = pool.submit(self._call,method,params,min(timeout,30))
                while True:
                    if not acknowledged and launch.done():
                        response = launch.result()
                        if goal_mode:
                            ack=checked_goal(response.get("goal") if isinstance(response,dict) else None)
                            if goal_state is None:
                                goal_state=ack
                                on_goal(ack)
                        else:
                            turn = response.get("turn") if isinstance(response, dict) else None
                            if not isinstance(turn, dict) or turn.get("status") not in ("inProgress", "completed", "failed", "interrupted"):
                                raise NativeTurnError("invalid_turn_start_receipt")
                            self._set_turn(turn.get("id"))
                            ack_status = turn["status"]
                        acknowledged = True
                    if goal_mode and acknowledged and goal_state is not None and goal_state["status"]!="active" and not started:
                        # A goal can become complete while its last tool call is
                        # still running. Confirm the final native status only
                        # after a matching terminal Turn has been observed.
                        if not last_turn:
                            raise NativeTurnError("goal_stopped_without_terminal_turn")
                        remaining=deadline-time.monotonic()
                        if remaining<=0:
                            raise NativeTurnError("goal_timeout")
                        current=self._call("thread/goal/get",{"threadId":thread_id},min(remaining,10))
                        current=checked_goal(current.get("goal") if isinstance(current,dict) else None)
                        if current["status"]!=goal_state["status"] or current["tokensUsed"]<goal_state["tokensUsed"]:
                            raise NativeTurnError("goal_terminal_status_changed")
                        on_goal(current)
                        thread_read=self._call("thread/read",{"threadId":thread_id,"includeTurns":False},
                                               min(max(deadline-time.monotonic(),.01),10))
                        thread=thread_read.get("thread") if isinstance(thread_read,dict) else None
                        if (not isinstance(thread,dict) or thread.get("id")!=thread_id
                                or not isinstance(thread.get("status"),dict)
                                or thread["status"].get("type")!="idle"):
                            raise NativeTurnError("goal_terminal_thread_not_idle")
                        if (current["status"]=="complete" and last_status=="completed"
                                and current["tokensUsed"]<=goal_token_budget):
                            status="completed"
                        else:
                            status="interrupted" if self._goal_stop_requested else "failed"
                        self._terminal_verified=True
                        return TurnReceipt(thread_id,last_turn,status,(final_text or fallback_text)[-MAX_RESULT_TEXT:])
                    if not goal_mode and terminal is not None and acknowledged and started:
                        if ack_status not in ("inProgress", terminal):
                            raise NativeTurnError("terminal_status_mismatch")
                        self._terminal_verified = True
                        return TurnReceipt(thread_id, self._active_turn, terminal,
                                           (final_text or fallback_text)[-MAX_RESULT_TEXT:])
                    now = time.monotonic()
                    with self._lock:
                        if any(expires <= now for expires in self._request_deadlines.values()):
                            raise NativeTurnError("interaction_timeout")
                    remaining = deadline - now
                    if remaining <= 0:
                        raise NativeTurnError("turn_timeout")
                    event = self.connection.next_event(timeout=min(0.2, remaining))
                    if event is None:
                        continue
                    frame = event.frame
                    method = frame["method"]
                    params = frame.get("params")
                    if event.request is not None:
                        token = event.request
                        if (terminal is not None or token.method not in REQUEST_METHODS
                                or not started or not self._active_turn or token.thread_id != thread_id
                                or token.turn_id != self._active_turn or not isinstance(params, dict)):
                            raise NativeTurnError("unexpected_interaction_scope")
                        with self._lock:
                            key = (type(token.request_id), token.request_id)
                            self._requests[key] = token
                            self._request_deadlines[key] = min(deadline,time.monotonic()+interaction_timeout)
                        if on_request(token, params) is not True:
                            raise NativeTurnError("interaction_not_routed")
                        continue
                    if method == "serverRequest/resolved":
                        if not isinstance(params, dict):
                            raise NativeTurnError("invalid_resolved_event")
                        if params.get("threadId") != thread_id:
                            continue
                        request_id = params.get("requestId")
                        with self._lock:
                            key = (type(request_id), request_id)
                            self._requests.pop(key, None)
                            self._request_deadlines.pop(key, None)
                        if on_resolved is not None:
                            on_resolved(request_id)
                        continue
                    if method == "error":
                        raise NativeTurnError("native_error")
                    if method in ("thread/goal/updated","thread/goal/cleared"):
                        if not isinstance(params,dict):
                            raise NativeTurnError("invalid_goal_notification")
                        if params.get("threadId")!=thread_id:
                            if goal_mode:
                                raise NativeTurnError("foreign_goal_mutation")
                            continue
                        if not goal_mode or method=="thread/goal/cleared":
                            raise NativeTurnError("unadmitted_goal_mutation")
                        observed=checked_goal(params.get("goal"))
                        if (goal_state is not None and (observed["tokensUsed"]<goal_state["tokensUsed"]
                                or observed["timeUsedSeconds"]<goal_state["timeUsedSeconds"]
                                or (goal_state["status"]!="active" and observed["status"]=="active"))):
                            raise NativeTurnError("goal_usage_or_status_reversed")
                        goal_state=observed
                        on_goal(observed)
                        continue
                    if method not in ("turn/started", "turn/completed", "item/completed"):
                        # Other progress notifications are not terminal evidence
                        # and must not be forwarded verbatim (tool logs/secrets).
                        continue
                    if not isinstance(params, dict):
                        raise NativeTurnError("invalid_turn_event")
                    if params.get("threadId") != thread_id:
                        # Native subagents may emit events for other threads.
                        # They are never used as the parent receipt or approval.
                        continue
                    if terminal is not None:
                        raise NativeTurnError("event_after_terminal")
                    if method in ("turn/started", "turn/completed"):
                        turn = params.get("turn")
                        if not isinstance(turn, dict):
                            raise NativeTurnError("invalid_turn_event")
                        if method == "turn/started":
                            if started or turn.get("status") != "inProgress":
                                raise NativeTurnError("duplicate_or_invalid_turn_start")
                            if goal_mode:
                                candidate=_identifier(turn.get("id"))
                                if (candidate in seen_turns or len(seen_turns)>=MAX_GOAL_TURNS
                                        or (goal_state is not None and goal_state["status"]!="active")
                                        or self._goal_stop_requested):
                                    raise NativeTurnError("goal_unadmitted_continuation")
                                seen_turns.add(candidate)
                            self._set_turn(turn.get("id"))
                            started = True
                            if on_started is not None:
                                on_started(thread_id,self._active_turn)
                        else:
                            if not started or turn.get("id") != self._active_turn:
                                raise NativeTurnError("terminal_turn_mismatch")
                            status = turn.get("status")
                            if status not in ("completed", "interrupted", "failed"):
                                raise NativeTurnError("invalid_terminal_status")
                            if status == "completed" and turn.get("error") is not None:
                                raise NativeTurnError("inconsistent_completed_turn")
                            with self._lock:
                                if self._request_deadlines:
                                    raise NativeTurnError("terminal_with_unresolved_interactions")
                                if not goal_mode:
                                    self._finished = True
                            if goal_mode:
                                with self._lock:
                                    last_turn,last_status=self._active_turn,status
                                    self._active_turn=""
                                on_completed(thread_id,last_turn,status)
                                started=False
                                if status!="completed" and not self._goal_stop_requested:
                                    raise NativeTurnError("goal_turn_failed_or_interrupted")
                            else:
                                terminal = status
                    else:
                        if not started or params.get("turnId") != self._active_turn:
                            raise NativeTurnError("item_turn_mismatch")
                        item = params.get("item")
                        if not isinstance(item, dict):
                            raise NativeTurnError("invalid_completed_item")
                        if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                            phase = item.get("phase")
                            if phase == "final_answer":
                                final_text = item["text"]
                            elif phase is None:
                                fallback_text = item["text"]
        except RpcFault as exc:
            raise NativeTurnError(str(exc)) from None
        finally:
            with self._lock:
                self._finished = True
                self._goal_running = False
                self._requests.clear()
                self._request_deadlines.clear()
