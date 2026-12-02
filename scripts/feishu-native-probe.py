#!/usr/bin/env python3
"""G0: offline, credential-free Codex App Server protocol observation.

This probe never starts a turn and never touches the Bot DB. Optional thread
exercise creates only a disposable isolated native thread.
Run against a trusted standalone native Codex executable on the deployment host.
It does not qualify production, approvals, billing, or shared-client control.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

# Use the same transport that will drive production G1, not a second probe protocol.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.codex_assets.feishu_engineering_agent.native_rpc import NativeRpc, RpcFault
from tools.codex_assets.feishu_engineering_agent.native_session import NativeSession, NativeTurnError, native_server_args

MAX_SCHEMA = 64 * 1024 * 1024
CLIENT_METHODS = frozenset((
    "initialize", "thread/list", "thread/start", "thread/resume", "thread/unsubscribe",
    "turn/start", "turn/steer", "turn/interrupt",
))
SERVER_METHODS = frozenset((
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval", "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
))
NOTIFICATION_METHODS = frozenset(("turn/started", "turn/completed", "item/completed", "serverRequest/resolved"))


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


def observe_readonly(connection, timeout):
    deadline = time.monotonic() + timeout
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise ProbeError("rpc_timeout")
        return value
    init = connection.call("initialize", {
        "clientInfo": {"name": "feishu_engineering_probe",
                       "title": "Feishu engineering probe", "version": "1"},
        "capabilities": {"experimentalApi": True},
    }, request_id="init", timeout=remaining())
    if not isinstance(init, dict) or not isinstance(init.get("userAgent"), str) or not init["userAgent"]:
        raise ProbeError("invalid_initialize_result")
    connection.notify("initialized", {}, timeout=remaining())
    listed = connection.call("thread/list", {"limit": 1}, request_id="list", timeout=remaining())
    if (not isinstance(listed, dict) or listed.get("data") != []
            or listed.get("nextCursor") is not None):
        raise ProbeError("unexpected_nonempty_probe_home")
    return {"initialize": True, "empty_thread_list": True}


def _stop(process, grace=2):
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=3)
    if process.stdout is not None:
        process.stdout.close()
    return process.returncode


def observe_rpc(argv, timeout, env, diagnostic=False, exercise_thread=False, exercise_mode="read-only", provider="openai"):
    # Keep stderr private by default. Diagnostic output is opt-in and intended
    # for the credential-free reference runner; never publish live Bot logs.
    with tempfile.TemporaryFile(mode="w+b") as errors:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=errors, env=env, bufsize=0,
                                start_new_session=True)
        try:
            try:
                connection = NativeRpc(proc)
                try:
                    if exercise_thread:
                        session = NativeSession(connection)
                        session.initialize(timeout=timeout)
                        session.open_thread(cwd="/work", model="gpt-5.4", provider=provider,
                                            mode=exercise_mode, timeout=timeout)
                        session.release_thread(timeout=timeout)
                        result = {"initialize": True, "isolated_thread_created": True,
                                  "thread_released": True,
                                  "effective_policy_verified": True, "turn_started": False}
                    else:
                        result = observe_readonly(connection, timeout)
                finally:
                    connection.close()
            except (RpcFault, NativeTurnError) as exc:
                raise ProbeError(str(exc)) from None
            finally:
                exit_code = _stop(proc, grace=10 if exercise_thread else 2)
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


def probe(codex_bin, timeout, diagnostic=False, exercise_thread=False):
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
        if exercise_thread:
            rpc.update(observe_rpc(prefix + ["app-server", "--listen", "stdio://"],
                                   timeout, env, diagnostic, exercise_thread=True))
            # The actual production argument constructor and custom provider
            # are exercised without a real key or any network access.
            fixture = SimpleNamespace(agent_budget_backend="litellm",
                agent_billing_source="external_gateway", agent_openai_api_key="fixture-not-a-real-key",
                agent_budget_key_alias="fixture", agent_model="gpt-5.4",
                agent_openai_base_url="http://127.0.0.1:9/v1", agent_budget_max_usd="1")
            args = native_server_args(fixture, "018f0000-0000-4000-8000-000000000019")
            result = observe_rpc(prefix + args, timeout, env, diagnostic,
                                 exercise_thread=True, exercise_mode="workspace-write",
                                 provider="feishu_agent_gateway")
            rpc["production_args_workspace_thread"] = result["effective_policy_verified"]
            rpc["production_args_thread_released"] = result["thread_released"]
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
    parser.add_argument("--exercise-thread", action="store_true",
                        help="create disposable isolated read-only and workspace-write threads, no model turn")
    args = parser.parse_args()
    if not 1 <= args.timeout <= 120:
        parser.error("--timeout must be 1..120 seconds")
    try:
        result = probe(args.codex_bin, args.timeout, args.diagnostic, args.exercise_thread)
    except (ProbeError, OSError, subprocess.SubprocessError) as exc:
        result = {"status": "BLOCKED", "reason": str(exc) if isinstance(exc, ProbeError)
                  else type(exc).__name__, "model_calls": 0, "production_qualified": False}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
