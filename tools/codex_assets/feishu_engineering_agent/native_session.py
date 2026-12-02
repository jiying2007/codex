"""Native single-thread, single-turn controller for an isolated accounting unit.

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


def native_server_args(config, accounting_id=None):
    """One production and qualification command constructor, no exec fallback."""
    from .budget import provider_overrides, provider_session_overrides
    args = provider_overrides(config)
    if accounting_id is not None:
        args.extend(provider_session_overrides(accounting_id))
    return args + [
        "-c", 'approval_policy="on-request"',
        "-c", 'sandbox_workspace_write.network_access=false',
        # Default-mode user input must be an explicitly available native
        # tool. Autonomous Goal continuation is not admitted by this
        # single-turn accounting controller until separately qualified.
        "-c", 'features.default_mode_request_user_input=true',
        "-c", 'features.goals=false',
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
        thread_id, turn_id = self._target()
        if authorize(thread_id, turn_id, "interrupt") is not True:
            raise NativeTurnError("control_not_authorized")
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
                 timeout=900, interaction_timeout=INTERACTION_TIMEOUT_SEC):
        """Run exactly one paid turn; callbacks must be bounded and nonblocking.

        on_request(token, params) registers a pending interaction, not an
        approval. The authenticated control path may call respond/steer/
        interrupt while this worker keeps reading events.
        """
        if (type(interaction_timeout) not in (int, float) or not 0 < interaction_timeout <= INTERACTION_TIMEOUT_SEC):
            raise NativeTurnError("invalid_interaction_timeout")
        payload = _input(text)
        with self._lock:
            if self.binding is None or self._used or self._finished:
                raise NativeTurnError("invalid_turn_start_state")
            if authorize(self.binding) is not True:
                raise NativeTurnError("turn_not_authorized")
            self._used = True
        deadline = time.monotonic() + timeout
        started = False
        acknowledged = False
        ack_status = None
        terminal = None
        final_text = ""
        fallback_text = ""
        thread_id = self.binding.thread_id
        # The start response and notifications may interleave. Only an exact
        # turn/started notification or exact start response establishes identity.
        # A server request can never establish its own authority.
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                launch = pool.submit(self._call, "turn/start",
                                     {"threadId": thread_id, "input": payload},
                                     min(timeout, 30))
                while True:
                    if not acknowledged and launch.done():
                        response = launch.result()
                        turn = response.get("turn") if isinstance(response, dict) else None
                        if not isinstance(turn, dict) or turn.get("status") not in ("inProgress", "completed", "failed", "interrupted"):
                            raise NativeTurnError("invalid_turn_start_receipt")
                        self._set_turn(turn.get("id"))
                        ack_status = turn["status"]
                        acknowledged = True
                    if terminal is not None and acknowledged and started:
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
                                self._finished = True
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
                self._requests.clear()
                self._request_deadlines.clear()
