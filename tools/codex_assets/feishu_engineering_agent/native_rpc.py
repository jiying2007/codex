"""Bounded, bidirectional stdio transport for one Codex App Server generation.

Transport only: no model admission, approval policy, Feishu or Git side effects.
A controller must authorize the exact request before responding. Any ambiguous
write, timeout or protocol fault invalidates the connection; never retry a turn.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
import os
import selectors
import threading
import time
from typing import Union
import uuid


MAX_FRAME = 1024 * 1024
MAX_EVENTS = 128
MAX_REQUESTS = 4096
MAX_PENDING = 32

# The controller consumes final item and turn receipts, not per-token/tool
# deltas. These known native notifications carry no request/terminal authority.
# Dropping them before the bounded queue prevents streaming output from
# crowding out a real approval or terminal event. Unknown methods, requests
# and all other notifications still go through the strict transport.
STREAM_DELTAS = frozenset((
    "item/agentMessage/delta",
    "item/reasoning/textDelta",
    "item/reasoning/summaryTextDelta",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
    "item/plan/delta",
))


class RpcFault(RuntimeError):
    pass


def _typed_id(value):
    if type(value) is int or (type(value) is str and 0 < len(value) <= 256):
        return type(value), value
    raise RpcFault("invalid_request_id")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RpcFault("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise RpcFault("invalid_json_constant")


def _encode(value):
    try:
        return json.dumps(value, ensure_ascii=True, allow_nan=False,
                          sort_keys=True, separators=(",", ":")).encode("ascii")
    except (ValueError, TypeError, RecursionError) as exc:
        raise RpcFault("invalid_json_value") from exc


@dataclass(frozen=True)
class ServerRequestToken:
    generation: str
    request_id: Union[str, int]
    method: str
    thread_id: str
    turn_id: str
    params_sha256: str


@dataclass(frozen=True)
class NativeEvent:
    frame: dict
    request: Union[ServerRequestToken, None] = None


class NativeRpc:
    """One reader, bounded events and serialized writes.

    Distinguish server requests from client responses even when the native IDs
    coincide. IDs are typed; bool is never an integer ID. Do not reuse IDs in
    the same generation. Request tokens expire on resolve or disconnect.
    """
    def __init__(self, process, *, allow_server_requests=False):
        self.process = process
        self.generation = uuid.uuid4().hex
        self._allow_server_requests = allow_server_requests
        self._condition = threading.Condition()
        self._writer = threading.Lock()
        self._stop = threading.Event()
        self._fault = ""
        self._pending = set()
        self._seen_client = set()
        self._responses = {}
        self._seen_server = set()
        self._server = {}
        self._events = deque()
        os.set_blocking(process.stdin.fileno(), False)
        self._reader = threading.Thread(target=self._read_loop, name="codex-native-reader",
                                        daemon=True)
        self._reader.start()

    def _fail(self, reason):
        with self._condition:
            if not self._fault:
                self._fault = reason
            self._server.clear()
            self._condition.notify_all()

    def _check(self):
        if self._fault:
            raise RpcFault(self._fault)
        if self._stop.is_set():
            raise RpcFault("connection_closed")

    def _read_loop(self):
        buffer = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                while not self._stop.is_set():
                    if not selector.select(0.1):
                        continue
                    data = os.read(self.process.stdout.fileno(), 65536)
                    if not data:
                        if not self._stop.is_set():
                            raise RpcFault("unexpected_eof")
                        return
                    buffer.extend(data)
                    while True:
                        end = buffer.find(b"\n")
                        if end < 0:
                            break
                        if end > MAX_FRAME:
                            raise RpcFault("oversize_frame")
                        raw = bytes(buffer[:end])
                        del buffer[:end + 1]
                        try:
                            frame = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                                               parse_constant=_reject_constant)
                        except (ValueError, RecursionError) as exc:
                            raise RpcFault("invalid_json") from exc
                        if not isinstance(frame, dict):
                            raise RpcFault("invalid_frame")
                        self._dispatch(frame)
                    if len(buffer) > MAX_FRAME:
                        raise RpcFault("oversize_frame")
        except RpcFault as exc:
            self._fail(str(exc))
        except (OSError, ValueError):
            self._fail("rpc_read_failed")

    def _dispatch(self, frame):
        with self._condition:
            self._check()
            if "method" not in frame:
                key = _typed_id(frame.get("id"))
                if key not in self._pending or key in self._responses:
                    raise RpcFault("response_id_mismatch")
                if ("error" in frame) == ("result" in frame):
                    raise RpcFault("invalid_response")
                self._responses[key] = frame
            else:
                method = frame["method"]
                if not isinstance(method, str) or not method or method == "error":
                    raise RpcFault("unexpected_notification")
                if "error" in frame or "result" in frame:
                    raise RpcFault("invalid_event")
                token = None
                params = frame.get("params")
                if "id" in frame:
                    if not self._allow_server_requests:
                        raise RpcFault("unexpected_server_request")
                    key = _typed_id(frame["id"])
                    if (key in self._seen_server or len(self._seen_server) >= MAX_REQUESTS
                            or len(self._server) >= MAX_PENDING or not isinstance(params, dict)):
                        raise RpcFault("invalid_or_repeated_server_request")
                    thread_id, turn_id = params.get("threadId", ""), params.get("turnId", "")
                    if thread_id is None:
                        thread_id = ""
                    if turn_id is None:
                        turn_id = ""
                    if not isinstance(thread_id, str) or not isinstance(turn_id, str):
                        raise RpcFault("invalid_server_request_scope")
                    token = ServerRequestToken(self.generation, frame["id"], method,
                                               thread_id, turn_id,
                                               hashlib.sha256(_encode(params)).hexdigest())
                    self._seen_server.add(key)
                    self._server[key] = token
                elif method in STREAM_DELTAS:
                    if not isinstance(params, dict):
                        raise RpcFault("invalid_stream_notification")
                    return
                elif method == "serverRequest/resolved":
                    if not isinstance(params, dict):
                        raise RpcFault("invalid_resolved_event")
                    key = _typed_id(params.get("requestId"))
                    active = self._server.get(key)
                    if active is not None:
                        if active.thread_id and params.get("threadId") != active.thread_id:
                            raise RpcFault("resolved_scope_mismatch")
                        self._server.pop(key)
                if len(self._events) >= MAX_EVENTS:
                    raise RpcFault("event_queue_limit")
                self._events.append(NativeEvent(frame, token))
            self._condition.notify_all()

    def _send(self, frame, deadline, *, token=None):
        payload = _encode(frame) + b"\n"
        if len(payload) > MAX_FRAME:
            raise RpcFault("oversize_request")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._writer.acquire(timeout=remaining):
            self._fail("rpc_timeout")
            raise RpcFault("rpc_timeout")
        try:
            with self._condition:
                self._check()
                # Check after taking the writer lock, not while queued behind
                # another write. A resolved request cannot be sent once known
                # stale. Remote resolution racing bytes in flight remains unknown.
                if token is not None:
                    key = _typed_id(token.request_id)
                    if self._server.get(key) != token:
                        raise RpcFault("stale_server_request")
                    self._server.pop(key)
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(self.process.stdin, selectors.EVENT_WRITE)
                    offset = 0
                    while offset < len(payload):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise RpcFault("rpc_timeout")
                        try:
                            written = os.write(self.process.stdin.fileno(), payload[offset:])
                        except BlockingIOError:
                            continue
                        if written <= 0:
                            raise RpcFault("rpc_write_failed")
                        offset += written
            except (OSError, RpcFault) as exc:
                code = str(exc) if isinstance(exc, RpcFault) else "rpc_write_failed"
                self._fail(code)
                raise RpcFault(code) from None
        finally:
            self._writer.release()

    def call(self, method, params, *, request_id, timeout):
        key = _typed_id(request_id)
        deadline = time.monotonic() + timeout
        with self._condition:
            self._check()
            if (key in self._seen_client or len(self._seen_client) >= MAX_REQUESTS
                    or len(self._pending) >= MAX_PENDING):
                raise RpcFault("duplicate_or_excess_client_request")
            self._seen_client.add(key)
            self._pending.add(key)
        try:
            self._send({"id": request_id, "method": method, "params": params}, deadline)
            with self._condition:
                while key not in self._responses:
                    self._check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._fail("rpc_timeout")
                        raise RpcFault("rpc_timeout")
                    self._condition.wait(remaining)
                frame = self._responses.pop(key)
            if "error" in frame:
                raise RpcFault("rpc_rejected")
            return frame["result"]
        finally:
            with self._condition:
                self._pending.discard(key)

    def notify(self, method, params, *, timeout):
        self._send({"method": method, "params": params}, time.monotonic() + timeout)

    def next_event(self, *, timeout):
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._events:
                self._check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)
            self._check()
            return self._events.popleft()

    def respond(self, token, result, *, timeout):
        """Consume exactly one live token before writing; failures are unknown.

        The caller must first validate actor, workspace, policy and response
        schema. This transport never grants an approval or interprets text.
        """
        if not isinstance(token, ServerRequestToken) or token.generation != self.generation:
            raise RpcFault("stale_server_request")
        self._send({"id": token.request_id, "result": result},
                   time.monotonic() + timeout, token=token)

    def close(self):
        """Invalidate tokens and stop the reader; the owner reaps the process."""
        self._stop.set()
        with self._condition:
            self._server.clear()
            self._condition.notify_all()
        self._reader.join(timeout=1)
        if self._reader.is_alive():
            raise RpcFault("rpc_reader_shutdown_failed")
