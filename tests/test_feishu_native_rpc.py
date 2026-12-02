"""Offline duplex fixtures for the exact transport exercised by the native probe."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import os
import subprocess
import sys
import unittest

from tools.codex_assets.feishu_engineering_agent.native_rpc import NativeRpc, RpcFault


SERVER = r"""
import json, sys
case = sys.argv[1]
def read():
    return json.loads(sys.stdin.readline())
def emit(value):
    print(json.dumps(value), flush=True)
if case == "interleaved":
    call = read()
    assert call["method"] == "turn/start"
    # Server request and client call intentionally share a typed native ID.
    emit({"id": call["id"], "method": "item/commandExecution/requestApproval",
          "params": {"threadId": "thread-A", "turnId": "turn-A",
                     "command": "fixture-only"}})
    answer = read()
    assert answer == {"id": call["id"], "result": {"decision": "decline"}}
    emit({"method": "serverRequest/resolved",
          "params": {"threadId": "thread-A", "requestId": call["id"]}})
    emit({"id": call["id"], "result": {"turn": {"id": "turn-A"}}})
elif case == "stream":
    for i in range(600):
        emit({"method":"item/agentMessage/delta","params":{"threadId":"thread-A","turnId":"turn-A","delta":"x"}})
    emit({"id":19,"method":"item/commandExecution/requestApproval","params":{"threadId":"thread-A","turnId":"turn-A"}})
    assert read()=={"id":19,"result":{"decision":"decline"}}
    emit({"method":"serverRequest/resolved","params":{"threadId":"thread-A","requestId":19}})
elif case == "malformed_delta":
    emit({"method":"item/agentMessage/delta","params":[]})
elif case == "pending":
    emit({"id": 18, "method": "item/commandExecution/requestApproval",
          "params": {"threadId": "thread-A", "turnId": "turn-A"}})
elif case == "resolved":
    emit({"id": 8, "method": "item/tool/requestUserInput",
          "params": {"threadId": "thread-A", "turnId": "turn-A"}})
    emit({"method": "serverRequest/resolved",
          "params": {"threadId": "thread-A", "requestId": 8}})
elif case == "concurrent":
    a, b = read(), read()
    for call in (b, a):
        emit({"id": call["id"], "result": {"method": call["method"]}})
elif case == "wrong_scope":
    emit({"id": 9, "method": "item/fileChange/requestApproval",
          "params": {"threadId": "thread-A", "turnId": "turn-A"}})
    emit({"method": "serverRequest/resolved",
          "params": {"threadId": "thread-B", "requestId": 9}})
elif case == "bad_id":
    read()
    emit({"id": True, "result": {}})
elif case == "duplicate":
    emit({"id": "same", "method": "item/tool/requestUserInput", "params": {}})
    emit({"id": "same", "method": "item/tool/requestUserInput", "params": {}})
elif case == "disconnect":
    read()
    sys.exit(0)
assert not sys.stdin.readline()
"""


@contextmanager
def fixture(case):
    process = subprocess.Popen([sys.executable, "-u", "-c", SERVER, case],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, bufsize=0,
                               env={"PATH": os.defpath})
    rpc = NativeRpc(process, allow_server_requests=True)
    try:
        yield rpc
    finally:
        rpc.close()
        process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        process.stdout.close()


class NativeRpcTests(unittest.TestCase):
    def test_server_request_interleaved_with_same_client_id(self):
        with fixture("interleaved") as rpc, ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(rpc.call, "turn/start", {"threadId": "thread-A"},
                                 request_id=7, timeout=3)
            event = rpc.next_event(timeout=3)
            token = event.request
            self.assertEqual(token.request_id, 7)
            self.assertEqual(token.thread_id, "thread-A")
            self.assertEqual(token.turn_id, "turn-A")
            self.assertEqual(token.generation, rpc.generation)
            self.assertEqual(len(token.params_sha256), 64)
            for bad in (replace(token, generation="old"), replace(token, request_id="7"),
                        replace(token, params_sha256="changed"),
                        replace(token, thread_id="thread-B")):
                with self.assertRaisesRegex(RpcFault, "stale_server_request"):
                    rpc.respond(bad, {"decision": "accept"}, timeout=1)
            rpc.respond(token, {"decision": "decline"}, timeout=1)
            self.assertEqual(future.result(timeout=3), {"turn": {"id": "turn-A"}})
            self.assertEqual(rpc.next_event(timeout=3).frame["method"], "serverRequest/resolved")
            with self.assertRaisesRegex(RpcFault, "stale_server_request"):
                rpc.respond(token, {"decision": "accept"}, timeout=1)

    def test_stream_flood_does_not_displace_native_request(self):
        with fixture("stream") as rpc:
            event = rpc.next_event(timeout=3)
            self.assertEqual(19,event.request.request_id)
            rpc.respond(event.request,{"decision":"decline"},timeout=2)
            self.assertEqual("serverRequest/resolved",rpc.next_event(timeout=3).frame["method"])

    def test_malformed_known_delta_is_not_silently_accepted(self):
        with fixture("malformed_delta") as rpc:
            with self.assertRaisesRegex(RpcFault,"invalid_stream_notification"):
                rpc.next_event(timeout=3)

    def test_native_resolved_invalidates_token_before_reply(self):
        with fixture("resolved") as rpc:
            token = rpc.next_event(timeout=3).request
            self.assertEqual(rpc.next_event(timeout=3).frame["method"], "serverRequest/resolved")
            with self.assertRaisesRegex(RpcFault, "stale_server_request"):
                rpc.respond(token, {"answers": {}}, timeout=1)

    def test_resolved_while_response_waits_for_writer(self):
        with fixture("pending") as rpc, ThreadPoolExecutor(max_workers=1) as pool:
            token = rpc.next_event(timeout=3).request
            with rpc._writer:
                future = pool.submit(rpc.respond, token, {"decision": "decline"}, timeout=3)
                rpc._dispatch({"method": "serverRequest/resolved",
                               "params": {"threadId": "thread-A", "requestId": 18}})
            with self.assertRaisesRegex(RpcFault, "stale_server_request"):
                future.result(timeout=3)

    def test_concurrent_exact_typed_responses(self):
        with fixture("concurrent") as rpc, ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(rpc.call, "first", {}, request_id=1, timeout=3)
            b = pool.submit(rpc.call, "second", {}, request_id="1", timeout=3)
            self.assertEqual(a.result(timeout=3), {"method": "first"})
            self.assertEqual(b.result(timeout=3), {"method": "second"})
            with self.assertRaisesRegex(RpcFault, "duplicate_or_excess_client_request"):
                rpc.call("replay", {}, request_id=1, timeout=1)

    def test_bool_id_is_not_int(self):
        with fixture("bad_id") as rpc:
            with self.assertRaisesRegex(RpcFault, "invalid_request_id"):
                rpc.call("first", {}, request_id=1, timeout=3)

    def test_resolved_wrong_scope_and_repeated_server_id_fail_closed(self):
        for case, reason in (("wrong_scope", "resolved_scope_mismatch"),
                             ("duplicate", "invalid_or_repeated_server_request")):
            with self.subTest(case=case), fixture(case) as rpc:
                # The reader can deliver the first event before seeing the fault.
                with self.assertRaisesRegex(RpcFault, reason):
                    for _ in range(3):
                        rpc.next_event(timeout=3)

    def test_disconnect_pending_call_invalidates_connection(self):
        with fixture("disconnect") as rpc:
            with self.assertRaisesRegex(RpcFault, "unexpected_eof"):
                rpc.call("first", {}, request_id="1", timeout=3)
            with self.assertRaisesRegex(RpcFault, "unexpected_eof"):
                rpc.call("replay", {}, request_id="2", timeout=1)


if __name__ == "__main__":
    unittest.main()
