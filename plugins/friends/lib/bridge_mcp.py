"""friends MCP bridge (stdio, JSON-RPC 2.0, newline-delimited). Stdlib only.

    python bridge_mcp.py --serve codex    # loaded by the Claude Code plugin -> ask_codex, ask_codex_write, codex_review
    python bridge_mcp.py --serve claude   # registered in Codex by setup-codex -> ask_claude, ask_claude_write

Each tool call is one-shot and blocking: it spawns the other CLI headlessly,
waits for the final answer, returns it. At most MAX_PARALLEL calls run at once
and MAX_PENDING may wait; writes to the same folder are serialized.
notifications/cancelled kills a running call (whole process tree) or drops a
queued one; closing stdin cancels everything still running or queued.
If FRIENDS_NESTED is set (we are already inside a cross-call) every tool
refuses, so Claude->Codex->Claude->... loops cannot happen.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402  (exits with a clear message on Python < 3.11)

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_PENDING = 16
_out_lock = threading.Lock()


def log(*a):
    print("[friends]", *a, file=sys.stderr, flush=True)


def send(msg: dict):
    data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
    with _out_lock:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    send(msg)


def tool_text(id_, text: str, is_error: bool):
    reply(id_, {"isError": is_error, "content": [{"type": "text", "text": text}]})


# ---------------------------------------------------------------- tool catalogue

_CWD_DESC = ("Absolute path of the project directory the other agent works in (must exist). "
             "Writes are limited to it; the write tools refuse the home folder, its parents and drive roots. ")
_CLAUDE_CWD = _CWD_DESC + "Claude's file tools are also limited to reading inside it."
_CODEX_CWD = _CWD_DESC + ("Reads are NOT limited to it: Codex's sandbox lets it read other files the user can read.")
_CLAUDE_MODEL_DESC = ("Optional. Claude model family alias: 'opus', 'sonnet', 'haiku' (or another family name); "
                      "add '[1m]' for the 1M-context variant, e.g. 'opus[1m]'. Full model ids also work. "
                      "Omit to use the user's default.")
_TIMEOUT_DESC = f"Seconds. Default {core.DEFAULT_TIMEOUT}, max {core.MAX_TIMEOUT}."
_SESSION_DESC = ("Continue an earlier Codex thread: the UUID from a previous reply. "
                 "Only threads started through this server since it launched, in the same cwd, can be continued.")

TOOLS = {
    "claude": [
        {
            "name": "ask_claude",
            "description": (
                "Ask Claude Code (Anthropic) a question, read-only. Claude can read files under cwd "
                "(Read/Glob/Grep) but cannot edit, run commands or browse. Runs restricted with no "
                "CLAUDE.md, hooks, plugins or MCP servers. One-shot and blocking, fresh session each "
                "call: put all needed context in the prompt and name the files to read."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "What to ask. Be specific about the deliverable."},
                    "cwd": {"type": "string", "description": _CLAUDE_CWD},
                    "model": {"type": "string", "description": _CLAUDE_MODEL_DESC},
                    "timeout_sec": {"type": "integer", "description": _TIMEOUT_DESC},
                },
                "required": ["prompt", "cwd"],
            },
        },
        {
            "name": "ask_claude_write",
            "description": (
                "Ask Claude Code to EDIT files under cwd (Read/Glob/Grep/Edit/Write; never shell or web; "
                "file tools confined to cwd; no hooks, plugins or MCP servers). Edits are applied without "
                "asking. Use only when the user explicitly asked Claude to make changes; review the diff "
                "afterwards. One-shot, blocking."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "cwd": {"type": "string", "description": _CLAUDE_CWD},
                    "model": {"type": "string", "description": _CLAUDE_MODEL_DESC},
                    "timeout_sec": {"type": "integer", "description": _TIMEOUT_DESC},
                },
                "required": ["prompt", "cwd"],
            },
        },
    ],
    "codex": [
        {
            "name": "ask_codex",
            "description": (
                "Ask OpenAI Codex a question in a read-only sandbox (it works in cwd, can read files and run "
                "read-only commands, and cannot edit; the user's own Codex config and rules are not loaded). For a second opinion or an independent check when the user asks for Codex. "
                "One-shot and blocking. The reply ends with a session id; pass it back as session_id to "
                "continue that thread."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "What to ask. Name files to read rather than pasting them."},
                    "cwd": {"type": "string", "description": _CODEX_CWD},
                    "effort": {"type": "string", "enum": list(core.CODEX_EFFORTS),
                               "description": "Reasoning effort. Default: the user's Codex setting, else high."},
                    "model": {"type": "string", "description": "Optional Codex model id; default is the model in the user's Codex config."},
                    "session_id": {"type": "string", "description": _SESSION_DESC},
                    "timeout_sec": {"type": "integer", "description": _TIMEOUT_DESC},
                },
                "required": ["prompt", "cwd"],
            },
        },
        {
            "name": "ask_codex_write",
            "description": (
                "Ask Codex to EDIT files under cwd (workspace-write sandbox limited to cwd; network off; no "
                "extra writable folders; the user's own Codex config is not loaded). Use only "
                "when the user explicitly asked Codex to make changes; review the diff afterwards. One-shot, "
                "blocking; returns Codex's summary plus a session id."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "cwd": {"type": "string", "description": _CODEX_CWD},
                    "effort": {"type": "string", "enum": list(core.CODEX_EFFORTS)},
                    "model": {"type": "string"},
                    "session_id": {"type": "string", "description": _SESSION_DESC},
                    "timeout_sec": {"type": "integer", "description": _TIMEOUT_DESC},
                },
                "required": ["prompt", "cwd"],
            },
        },
        {
            "name": "codex_review",
            "description": (
                "Run Codex's built-in code review (read-only) on the git repo at cwd. Default: uncommitted "
                "changes. Or pass base (branch) or commit (sha), not both. An optional prompt adds a focus; "
                "Codex cannot combine a focus with the scope flags, so the exact git diff command for the "
                "scope is then written into the prompt."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": {"type": "string", "description": "Absolute path to the git repository."},
                    "base": {"type": "string", "description": "Review changes against this base branch."},
                    "commit": {"type": "string", "description": "Review the changes of this commit."},
                    "prompt": {"type": "string", "description": "Extra review instructions / focus."},
                    "effort": {"type": "string", "enum": list(core.CODEX_EFFORTS)},
                    "model": {"type": "string"},
                    "timeout_sec": {"type": "integer", "description": _TIMEOUT_DESC},
                },
                "required": ["cwd"],
            },
        },
    ],
}
WRITE_TOOLS = {"ask_claude_write", "ask_codex_write"}


# ---------------------------------------------------------------- state

class State:
    def __init__(self, side: str):
        self.side = side
        self.lock = threading.Lock()
        self.jobs: dict = {}                 # request id -> core.Job
        self.pending = 0
        self.closing = False
        self.pool = ThreadPoolExecutor(core.MAX_PARALLEL)
        self.write_locks: dict[str, threading.Lock] = {}
        self.sessions: dict[str, str] = {}   # codex thread id -> cwd it was started in

    def write_lock(self, cwd: str) -> threading.Lock:
        key = os.path.normcase(cwd)
        with self.lock:
            return self.write_locks.setdefault(key, threading.Lock())


class _WriteTurn:
    """One write at a time per folder; gives up on cancellation or deadline."""

    def __init__(self, st: State, cwd: str, job: core.Job, deadline: float):
        self.lock, self.job, self.deadline = st.write_lock(cwd), job, deadline

    def __enter__(self):
        while not self.lock.acquire(timeout=0.2):
            if self.job.cancelled.is_set() or time.monotonic() > self.deadline:
                raise core.FriendsError("gave up waiting for another write in this folder; nothing was started")

    def __exit__(self, *exc):
        self.lock.release()


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left < 1:
        raise core.FriendsError("timed out while queued; nothing was started")
    return left


def _key(id_):
    return json.dumps(id_)


def _validate_args(name: str, a: dict, side: str):
    schema = next(t for t in TOOLS[side] if t["name"] == name)["inputSchema"]
    for req in schema.get("required", []):
        if req not in a or a[req] in (None, ""):
            raise core.FriendsError(f"missing required argument {req!r}")
    for k, v in a.items():
        spec = schema["properties"].get(k)
        if spec is None:
            raise core.FriendsError(f"unknown argument {k!r}")
        want = spec.get("type")
        if want == "string" and not isinstance(v, str):
            raise core.FriendsError(f"{k} must be a string")
        if want == "integer" and (isinstance(v, bool) or not isinstance(v, int)):
            raise core.FriendsError(f"{k} must be an integer")
        if "enum" in spec and v not in spec["enum"]:
            raise core.FriendsError(f"{k} must be one of {spec['enum']}")


def call_tool(st: State, name: str, a: dict, job: core.Job, deadline: float) -> core.Result:
    write = name in WRITE_TOOLS
    cwd = core.check_cwd(a.get("cwd"), required=True, write=write)
    sid = core.check_session_id(a.get("session_id"))
    if sid:
        with st.lock:
            bound = st.sessions.get(sid)
        if bound is None:
            raise core.FriendsError(f"session {sid} was not started through this server since it launched; "
                                    "start a new thread and include the context it needs")
        if os.path.normcase(bound) != os.path.normcase(cwd):
            raise core.FriendsError(f"session {sid} belongs to another project folder; start a new thread")

    def go() -> core.Result:
        left = _remaining(deadline)
        if name in ("ask_claude", "ask_claude_write"):
            return core.run_claude(a["prompt"], cwd, write=write, model=a.get("model"), timeout=left, job=job)
        if name in ("ask_codex", "ask_codex_write"):
            return core.run_codex(a["prompt"], cwd, write=write, model=a.get("model"), effort=a.get("effort"),
                                  resume=sid, timeout=left, job=job)
        if name == "codex_review":
            return core.run_codex_review(cwd, base=a.get("base"), commit=a.get("commit"), prompt=a.get("prompt"),
                                         model=a.get("model"), effort=a.get("effort"), timeout=left, job=job)
        raise KeyError(name)

    if write:
        with _WriteTurn(st, cwd, job, deadline):
            r = go()
    else:
        r = go()
    if r.session_id:
        with st.lock:
            st.sessions.setdefault(r.session_id, cwd)
    return r


def run_tool(st: State, id_, name: str, args: dict, job: core.Job, deadline: float):
    try:
        with st.lock:
            if job.cancelled.is_set():
                return                                 # cancelled (no response, per MCP) or expired (answered)
            job.started = True
        log(f"{name} start")
        r = call_tool(st, name, args, job, deadline)
        log(f"{name} done ok={r.ok} cancelled={r.cancelled} in {r.elapsed:.0f}s")
        if not job.cancelled.is_set():
            tool_text(id_, r.as_text(), not r.ok)
    except core.FriendsError as e:
        if not job.cancelled.is_set():
            tool_text(id_, f"friends: {e}", True)
    except Exception as e:  # never let a tool crash the server
        log(traceback.format_exc())
        tool_text(id_, f"friends error: {type(e).__name__}: {e}", True)
    finally:
        if job.timer:
            job.timer.cancel()
        with st.lock:
            st.jobs.pop(_key(id_), None)
            st.pending -= 1


def expire_queued(st: State, id_, job: core.Job):
    """Answer on time even if every worker is busy; the queued call then never starts."""
    with st.lock:
        if job.started or job.cancelled.is_set():
            return
        job.cancelled.set()
    tool_text(id_, "friends: timed out while queued; nothing was started", True)


def handle_tools_call(st: State, id_, params: dict):
    name = params.get("name")
    args = params.get("arguments", {})
    if not isinstance(name, str) or name not in {t["name"] for t in TOOLS[st.side]}:
        reply(id_, error={"code": -32602, "message": f"unknown tool {name!r}"})
        return
    if not isinstance(args, dict):
        reply(id_, error={"code": -32602, "message": "arguments must be an object"})
        return
    try:
        _validate_args(name, args, st.side)
        deadline = time.monotonic() + core.check_timeout(args.get("timeout_sec"))
    except core.FriendsError as e:
        reply(id_, error={"code": -32602, "message": str(e)})
        return
    if core.nested():
        tool_text(id_, "friends: nested cross-call blocked (this process is already inside a Claude<->Codex "
                       "call). Answer with what you have.", True)
        return
    job = core.Job()
    with st.lock:
        if st.closing:
            return
        if _key(id_) in st.jobs:
            reply(id_, error={"code": -32600, "message": "duplicate request id"})
            return
        if st.pending >= core.MAX_PARALLEL + MAX_PENDING:
            reply(id_, error={"code": -32000, "message": "friends is busy: too many calls queued; try again later"})
            return
        st.jobs[_key(id_)] = job
        st.pending += 1
        job.timer = threading.Timer(deadline - time.monotonic(), expire_queued, (st, id_, job))
        job.timer.daemon = True
        job.timer.start()
    st.pool.submit(run_tool, st, id_, name, args, job, deadline)


def cancel_all(st: State):
    with st.lock:
        st.closing = True
        jobs = list(st.jobs.values())
        for j in jobs:              # phase 1: flag every job, so no freed worker starts a queued one
            j.mark()
    st.pool.shutdown(wait=False, cancel_futures=True)
    for j in jobs:                  # phase 2: stop what is running
        j.kill()


def handle(st: State, msg):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        reply(msg.get("id") if isinstance(msg, dict) else None,
              error={"code": -32600, "message": "invalid JSON-RPC 2.0 message"})
        return
    id_ = msg.get("id")
    method = msg.get("method")
    params = msg.get("params", {})
    if method is None and ("result" in msg or "error" in msg):
        return                  # a response; we never send requests, so ignore it
    if not isinstance(method, str) or not isinstance(params, (dict, type(None))):
        if "id" in msg or method is None:
            reply(id_ if isinstance(id_, (str, int)) else None,
                  error={"code": -32600, "message": "invalid request"})
        return
    params = params or {}
    if "id" not in msg:         # notification
        if method == "notifications/cancelled":
            with st.lock:
                job = st.jobs.get(_key(params.get("requestId")))
            if job:
                log(f"cancel request {params.get('requestId')!r}")
                job.cancel()
        return
    if not isinstance(id_, (str, int)) or isinstance(id_, bool):
        reply(None, error={"code": -32600, "message": "id must be a string or integer"})
        return
    if method == "initialize":
        want = params.get("protocolVersion")
        ver = want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        reply(id_, {
            "protocolVersion": ver,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": f"friends-{st.side}", "version": core.VERSION},
            "instructions": (
                f"Bridge to {'Claude Code' if st.side == 'claude' else 'OpenAI Codex'} running on the "
                "user's own sign-in. Calls are one-shot and blocking; always pass cwd."),
        })
    elif method == "ping":
        reply(id_, {})
    elif method == "tools/list":
        reply(id_, {"tools": TOOLS[st.side]})
    elif method == "tools/call":
        handle_tools_call(st, id_, params)
    elif method == "resources/list":
        reply(id_, {"resources": []})
    elif method == "prompts/list":
        reply(id_, {"prompts": []})
    else:
        reply(id_, error={"code": -32601, "message": f"method not found: {method}"})


def serve(side: str):
    log(f"serving {side} tools; claude={core.find_claude()} codex={core.find_codex()} nested={core.nested()}")
    st = State(side)
    stdin = sys.stdin.buffer
    try:
        while True:
            line = stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except Exception:
                reply(None, error={"code": -32700, "message": "parse error"})
                continue
            try:
                handle(st, msg)
            except Exception:
                log(traceback.format_exc())
                if isinstance(msg, dict) and msg.get("id") is not None:
                    reply(msg.get("id"), error={"code": -32603, "message": "internal error"})
    finally:
        # client went away: stop running calls and drop queued ones, so nothing edits files later
        cancel_all(st)
        st.pool.shutdown(wait=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serve", choices=("claude", "codex"), required=True,
                    help="which agent this server EXPOSES (claude: for Codex to call; codex: for Claude to call)")
    a = ap.parse_args()
    try:
        serve(a.serve)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
