#!/usr/bin/env python3
"""G0: offline, credential-free Codex App Server protocol observation.

This probe never starts/resumes a thread or turn and never touches the Bot DB.
Run against a trusted standalone native Codex executable on the deployment host.
It does not qualify production, approvals, billing, or shared-client control.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time

MAX_FRAME = 1024 * 1024
MAX_SCHEMA = 64 * 1024 * 1024
CLIENT_METHODS = frozenset((
    "initialize", "thread/list", "thread/start", "thread/resume",
    "turn/start", "turn/steer", "turn/interrupt",
))
SERVER_METHODS = frozenset((
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval", "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
))
NOTIFICATION_METHODS = frozenset(("turn/completed", "serverRequest/resolved"))


class ProbeError(RuntimeError):
    pass


def methods_in_schema(schema):
    """Inventory literal method discriminants, not arbitrary string matches."""
    found = set()
    stack = [schema]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            props = value.get("properties")
            if isinstance(props, dict) and isinstance(props.get("method"), dict):
                method = props["method"]
                literals = method.get("enum", [method.get("const")])
                if isinstance(literals, list):
                    found.update(v for v in literals if isinstance(v, str))
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return found


def inventory(directory):
    observations = {}
    for name, expected in (
        ("ClientRequest", CLIENT_METHODS),
        ("ServerRequest", SERVER_METHODS),
        ("ServerNotification", NOTIFICATION_METHODS),
    ):
        path = directory / (name + ".json")
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SCHEMA:
            raise ProbeError("schema_missing_or_invalid")
        raw = path.read_bytes()
        if len(raw) > MAX_SCHEMA:
            raise ProbeError("schema_too_large")
        try:
            methods = methods_in_schema(json.loads(raw))
        except (ValueError, RecursionError) as exc:
            raise ProbeError("invalid_schema") from exc
        observations[name] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "present": sorted(expected & methods),
            "missing": sorted(expected - methods),
        }
    return observations


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProbeError("duplicate_json_key")
        result[key] = value
    return result


class ReadOnlyRPC:
    """Bounded stdio client for only the three G0 messages.

    A server request is unexpected in this probe; fail closed without approval.
    Responses are matched by exact typed ID, never by a notification's contents.
    """
    def __init__(self, process, timeout):
        self.process = process
        self.deadline = time.monotonic() + timeout
        self.buffer = bytearray()
        self.notifications = 0

    def send(self, message):
        data = json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(data) > 4096:
            raise ProbeError("oversize_request")
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def receive(self):
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while True:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise ProbeError("rpc_timeout")
                end = self.buffer.find(b"\n")
                if end >= 0:
                    if end > MAX_FRAME:
                        raise ProbeError("oversize_frame")
                    raw = bytes(self.buffer[:end])
                    del self.buffer[:end + 1]
                    try:
                        value = json.loads(raw, object_pairs_hook=_unique_pairs)
                    except (ValueError, RecursionError) as exc:
                        raise ProbeError("invalid_json") from exc
                    if not isinstance(value, dict):
                        raise ProbeError("invalid_frame")
                    return value
                if len(self.buffer) > MAX_FRAME:
                    raise ProbeError("oversize_frame")
                if not selector.select(remaining):
                    raise ProbeError("rpc_timeout")
                data = os.read(self.process.stdout.fileno(), 65536)
                if not data:
                    raise ProbeError("unexpected_eof")
                self.buffer.extend(data)

    def result(self, request_id):
        while True:
            frame = self.receive()
            if "method" in frame:
                if "id" in frame:
                    raise ProbeError("unexpected_server_request")
                if not isinstance(frame["method"], str) or frame["method"] == "error":
                    raise ProbeError("unexpected_notification")
                self.notifications += 1
                if self.notifications > 128:
                    raise ProbeError("notification_limit")
                continue
            if type(frame.get("id")) is not type(request_id) or frame.get("id") != request_id:
                raise ProbeError("response_id_mismatch")
            if "error" in frame or not isinstance(frame.get("result"), dict):
                raise ProbeError("rpc_rejected")
            return frame["result"]

    def observe(self):
        self.send({"id": "init", "method": "initialize", "params": {
            "clientInfo": {"name": "feishu_engineering_probe",
                           "title": "Feishu engineering probe", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }})
        init = self.result("init")
        if not isinstance(init.get("userAgent"), str) or not init["userAgent"]:
            raise ProbeError("invalid_initialize_result")
        self.send({"method": "initialized", "params": {}})
        self.send({"id": "list", "method": "thread/list", "params": {"limit": 1}})
        listed = self.result("list")
        if listed.get("data") != [] or listed.get("nextCursor") is not None:
            raise ProbeError("unexpected_nonempty_probe_home")
        return {"initialize": True, "empty_thread_list": True}


def _stop(process):
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=3)
    if process.stdout is not None:
        process.stdout.close()
    return process.returncode


def observe_rpc(argv, timeout, env, diagnostic=False):
    # Keep stderr private by default. Diagnostic output is opt-in and intended
    # for the credential-free reference runner; never publish live Bot logs.
    with tempfile.TemporaryFile(mode="w+b") as errors:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=errors, env=env, bufsize=0,
                                start_new_session=True)
        try:
            try:
                result = ReadOnlyRPC(proc, timeout).observe()
            finally:
                exit_code = _stop(proc)
            if exit_code != 0:
                raise ProbeError("rpc_shutdown_failed")
            return result
        except (ProbeError, OSError):
            if diagnostic:
                errors.seek(max(0, errors.seek(0, os.SEEK_END) - 4096))
                # JSON encoding prevents control characters/log command injection.
                print("isolated_probe_stderr=" + json.dumps(
                    errors.read(4096).decode("utf-8", errors="replace")),
                    file=sys.stderr)
            raise


def sandbox_prefix(bwrap, codex, work):
    argv = [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(name)
        if path.is_symlink():
            argv.extend(("--symlink", os.readlink(name), name))
        elif path.is_dir():
            argv.extend(("--ro-bind", name, name))
    # Dynamic loader cache only; no host HOME, /etc tree, repo, auth or tokens.
    if Path("/etc/ld.so.cache").is_file():
        argv.extend(("--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"))
    argv.extend(("--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                 "--dir", "/probe", "--ro-bind", str(codex), "/probe/codex",
                 "--bind", str(work), "/work", "--chdir", "/work",
                 "--setenv", "HOME", "/work/home",
                 "--setenv", "CODEX_HOME", "/work/home/codex",
                 "--setenv", "PATH", "/usr/bin:/bin",
                 "--setenv", "XDG_CONFIG_HOME", "/work/home/config",
                 "--setenv", "XDG_CACHE_HOME", "/work/home/cache",
                 "--setenv", "XDG_DATA_HOME", "/work/home/data",
                 "--setenv", "XDG_STATE_HOME", "/work/home/state",
                 "--setenv", "LANG", "C.UTF-8", "--", "/probe/codex"))
    return argv


def prepare_private_home(work):
    # Codex requires CODEX_HOME to exist before the native process starts.
    home = work / "home"
    home.mkdir(mode=0o700)
    for name in ("codex", "config", "cache", "data", "state"):
        (home / name).mkdir(mode=0o700)
    (work / "schemas").mkdir(mode=0o700)


def probe(codex_bin, timeout, diagnostic=False):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise ProbeError("bubblewrap_unavailable")
    codex = Path(codex_bin).resolve(strict=True)
    if not codex.is_file() or not os.access(codex, os.X_OK):
        raise ProbeError("codex_binary_unavailable")
    with codex.open("rb") as stream:
        if stream.read(4) != b"\x7fELF":
            raise ProbeError("standalone_native_elf_required")
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    with tempfile.TemporaryDirectory(prefix="feishu-native-probe-") as root:
        work = Path(root)
        prepare_private_home(work)
        prefix = sandbox_prefix(Path(bwrap).resolve(), codex, work)
        version = subprocess.run(prefix + ["--version"], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=timeout, check=True).stdout
        if not re.fullmatch(rb"codex-cli [0-9][0-9A-Za-z.+-]{0,80}\s*", version):
            raise ProbeError("unexpected_version")
        subprocess.run(prefix + ["app-server", "generate-json-schema",
                                 "--out", "/work/schemas", "--experimental"],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=timeout, check=True)
        schemas = inventory(work / "schemas")
        rpc = observe_rpc(prefix + ["app-server", "--listen", "stdio://"], timeout, env, diagnostic)
        return {
            "codex_version": version.decode("ascii").strip(),
            "schema": schemas,
            "rpc": rpc,
            "status": "PASS" if not any(s["missing"] for s in schemas.values()) else "BLOCKED",
            "model_calls": 0,
            "production_qualified": False,
            "live_feishu": "NOT_RUN",
            "live_billing": "NOT_RUN",
            "live_approval_routing": "NOT_RUN",
            "live_client_handoff": "NOT_RUN",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-bin", required=True, help="trusted standalone native executable")
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--diagnostic", action="store_true",
                        help="opt-in bounded stderr for isolated reference runner only; do not publish host diagnostics")
    args = parser.parse_args()
    if not 1 <= args.timeout <= 120:
        parser.error("--timeout must be 1..120 seconds")
    try:
        result = probe(args.codex_bin, args.timeout, args.diagnostic)
    except (ProbeError, OSError, subprocess.SubprocessError) as exc:
        result = {"status": "BLOCKED", "reason": str(exc) if isinstance(exc, ProbeError)
                  else type(exc).__name__, "model_calls": 0, "production_qualified": False}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
