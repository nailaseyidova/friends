"""friends core: run Claude Code and Codex CLI headlessly from Python.

No third-party dependencies. Both CLIs run on the user's existing sign-ins
(no API keys). Prompts are passed on stdin so they never show up in the
process list.

Isolation of the child agent (what the README promises, enforced here):
  Codex : --ignore-user-config --ignore-rules (no user MCP servers, writable
          roots, network grants or rules), explicit --sandbox, approval
          policy "never", and for write mode no network and no extra roots.
          On Windows the user's windows.sandbox choice is carried over.
          The sandbox limits WRITES to cwd; Codex can still READ other files
          the user can read.
  Claude: --restricted --safe-mode --strict-mcp-config (no hooks, MCP
          servers, plugins, CLAUDE.md or settings files; file tools confined
          to the working directory) plus an explicit --tools list.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):  # checked before anything that needs 3.11
    sys.stderr.write(f"friends needs Python 3.11 or newer; this is {sys.version.split()[0]} "
                     f"({sys.executable}). Set FRIENDS_PYTHON to a newer interpreter.\n")
    raise SystemExit(2)

import glob
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"

MAX_OUTPUT = 2_000_000          # bytes kept per stream; the rest is discarded while reading
DEFAULT_TIMEOUT = 540           # seconds per call; below the 600 s client timeout
MAX_TIMEOUT = 1800
MAX_PARALLEL = 4                # concurrent child CLIs per MCP server
NEST_ENV = "FRIENDS_NESTED"     # set on children; blocks Claude->Codex->Claude loops

CLAUDE_READ_TOOLS = "Read,Glob,Grep"
CLAUDE_WRITE_TOOLS = "Read,Glob,Grep,Edit,Write,MultiEdit,NotebookEdit"
CODEX_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
IS_WIN = os.name == "nt"


class FriendsError(ValueError):
    """Bad input from a caller; reported back as a tool error, never run."""


@dataclass
class Result:
    ok: bool
    text: str
    stderr: str = ""
    elapsed: float = 0.0
    session_id: str | None = None
    cmd: list[str] = field(default_factory=list)
    cancelled: bool = False

    def as_text(self) -> str:
        out = self.text.strip() or "(empty response)"
        if self.session_id:
            out += f"\n\n[codex session id: {self.session_id}]"
        if self.cancelled:
            return "CANCELLED before completion.\n" + out
        if not self.ok:
            err = self.stderr.strip()
            out = f"ERROR (non-zero exit or timeout)\n{out}"
            if err:
                out += f"\n--- stderr (last 1500 chars) ---\n{err[-1500:]}"
        return out


class Job:
    """Lets a caller (the MCP bridge) cancel a running or not-yet-started call.

    mark() only sets the flag; kill() stops the process. The bridge marks every
    job before killing any, so a freed worker can never start a queued job."""

    def __init__(self):
        self.cancelled = threading.Event()
        self.started = False                   # guarded by the bridge's state lock
        self.timer: threading.Timer | None = None
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def attach(self, proc: subprocess.Popen) -> bool:
        with self._lock:
            self.proc = proc
            return not self.cancelled.is_set()

    def mark(self):
        with self._lock:
            self.cancelled.set()

    def kill(self):
        with self._lock:
            p = self.proc
        if p is not None:
            kill_tree(p)

    def cancel(self):
        self.mark()
        self.kill()


# ---------------------------------------------------------------- input validation

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-\[\]]{0,80}$")
_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/\-]{0,200}$")
_BATCH_UNSAFE = set('%"^&|<>!\r\n')


def check_session_id(s: str | None) -> str | None:
    if s is None or s == "":
        return None
    s = str(s).strip().lower()
    try:
        canon = str(uuid.UUID(s))
    except ValueError:
        raise FriendsError("session_id must be a Codex session UUID from an earlier reply")
    if canon != s or not _UUID_RE.match(s):
        raise FriendsError("session_id must be a canonical UUID (8-4-4-4-12 hex)")
    return s


def check_model(m: str | None) -> str | None:
    if not m:
        return None
    if not _MODEL_RE.match(m):
        raise FriendsError(f"model {m!r} has characters that are not allowed")
    return m


def check_ref(r: str | None, what: str) -> str | None:
    if not r:
        return None
    if not _REF_RE.match(r) or ".." in r:
        raise FriendsError(f"{what} {r!r} is not a plain branch name or commit sha")
    return r


def check_effort(e: str | None) -> str | None:
    if e and e not in CODEX_EFFORTS:
        raise FriendsError(f"effort must be one of {CODEX_EFFORTS}")
    return e


def check_cwd(cwd: str | None, *, required: bool, write: bool = True) -> str:
    """Absolute, existing directory, resolved once (no double-relative -C).
    A call that may edit files is never given the home folder, its parents or a drive root."""
    if not cwd:
        if required:
            raise FriendsError("cwd is required: pass the absolute path of the project directory")
        cwd = os.getcwd()
    p = Path(os.path.expanduser(str(cwd)))
    if required and not p.is_absolute():
        raise FriendsError(f"cwd must be an absolute path, got {cwd!r}")
    try:
        p = p.resolve(strict=True)
    except OSError:
        raise FriendsError(f"cwd does not exist: {cwd!r}")
    if not p.is_dir():
        raise FriendsError(f"cwd is not a directory: {cwd!r}")
    if write and (p == Path(p.anchor) or HOME.resolve().is_relative_to(p)):
        raise FriendsError(f"refusing to let the other agent edit files in {str(p)!r}; "
                           "pass the project folder itself")
    return str(p)


def check_timeout(t) -> int:
    try:
        t = int(t or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        raise FriendsError("timeout_sec must be an integer")
    return max(10, min(t, MAX_TIMEOUT))


# ---------------------------------------------------------------- locating CLIs

def codex_home() -> Path:
    return Path(os.path.expanduser(os.environ.get("CODEX_HOME") or str(HOME / ".codex")))


def _is_exe(p: Path) -> bool:
    return p.is_file() and (IS_WIN or os.access(p, os.X_OK))


def trusted_which(name: str) -> str | None:
    """Like shutil.which, but skips relative/empty PATH entries and anything inside the
    current project, subfolders such as node_modules/.bin and symlinks into it included
    (a repository could ship its own codex). Native .exe is preferred over wrappers."""
    exts = [".exe", ".com", ".cmd", ".bat"] if IS_WIN else [""]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = d.strip().strip('"')
        if not d or not os.path.isabs(d):
            continue
        for ext in exts:
            c = Path(d) / (name + ext)
            if _is_exe(c) and _outside_project(str(c)):
                return str(c)
    return None


def _override(var: str) -> tuple[bool, str | None]:
    """(set?, path-or-None). An override that is set but wrong is NOT silently ignored."""
    v = os.environ.get(var)
    if not v:
        return False, None
    p = Path(os.path.expanduser(v))
    return True, (str(p.resolve()) if p.is_absolute() and _is_exe(p) else None)


def find_claude() -> str | None:
    is_set, p = _override("FRIENDS_CLAUDE")
    if is_set:
        return p
    w = trusted_which("claude")
    if w:
        return w
    for c in (HOME / ".local/bin/claude.exe", HOME / ".local/bin/claude", HOME / ".claude/local/claude"):
        if _is_exe(c):
            return str(c)
    return None


def _native_codex_for_wrapper(wrapper: str) -> str | None:
    """npm installs codex.cmd on Windows; use the native codex.exe it wraps."""
    d = Path(wrapper).parent
    for name in ("codex.exe", "codex-x86_64-pc-windows-msvc.exe", "codex-aarch64-pc-windows-msvc.exe"):
        hits = sorted(d.glob(f"node_modules/@openai/codex*/**/{name}"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        if hits:
            return str(hits[0])
    return None


def codex_search_locations(platform: str | None = None) -> list[str]:
    """Absolute glob patterns for this operating system only."""
    platform = platform or sys.platform
    h = str(HOME)
    if platform == "win32":
        pats = []
        for var, rest in (("LOCALAPPDATA", ("OpenAI", "Codex", "bin", "*", "codex.exe")),
                          ("ProgramFiles", ("WindowsApps", "OpenAI.Codex_*", "app", "resources", "codex.exe"))):
            base = os.environ.get(var)
            if base and os.path.isabs(base):
                pats.append(os.path.join(glob.escape(base), *rest))
        return pats
    common = ["/usr/local/bin/codex", "/usr/bin/codex", f"{h}/.local/bin/codex",
              f"{h}/.npm-global/bin/codex", f"{h}/.volta/bin/codex"]
    if platform == "darwin":
        return ["/Applications/Codex.app/Contents/Resources/codex",
                f"{h}/Applications/Codex.app/Contents/Resources/codex",
                f"{h}/Library/Application Support/Codex/bin/*/codex",
                "/opt/homebrew/bin/codex", *common]
    return common


def _outside_project(c: str) -> bool:
    """Never auto-discover (or even probe) an executable that sits in the current project.
    When started from the home folder (or above it) there is no project to exclude."""
    try:
        here = Path.cwd().resolve()
        if HOME.resolve().is_relative_to(here):
            return os.path.isabs(c)
        return (os.path.isabs(c) and not Path(c).resolve().is_relative_to(here)
                and not Path(os.path.abspath(c)).is_relative_to(here))
    except OSError:
        return False


def find_codex() -> str | None:
    def native(w: str | None) -> str | None:  # a bare .cmd wrapper is unusable: see _batch_safe
        if w and IS_WIN and w.lower().endswith((".cmd", ".bat")):
            return _native_codex_for_wrapper(w)
        return w

    is_set, p = _override("FRIENDS_CODEX")
    if is_set:
        return native(p)
    w = native(trusted_which("codex"))
    if w and _outside_project(w):
        return w
    cands: list[str] = []
    for pat in codex_search_locations():
        if not os.path.isabs(pat):
            continue
        try:
            cands += glob.glob(pat)
        except OSError:
            pass
    cands += _codex_paths_from_config()
    uniq = {os.path.normcase(os.path.abspath(c)): c for c in cands
            if _outside_project(c) and _is_exe(Path(c))}
    if not uniq:
        return None
    if len(uniq) == 1:
        return next(iter(uniq.values()))
    return max(uniq.values(), key=lambda c: (_codex_version(c), os.path.getmtime(c)))


_VERSION_CACHE: dict[str, tuple] = {}


def _codex_version(exe: str) -> tuple:
    """(0, 179, 0) from 'codex-cli 0.179.0-alpha.5.1'; () if it cannot be read."""
    if exe not in _VERSION_CACHE:
        v: tuple = ()
        try:
            cp = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", cp.stdout or "")
            if m:
                v = tuple(int(x) for x in m.groups())
        except Exception:
            pass
        _VERSION_CACHE[exe] = v
    return _VERSION_CACHE[exe]


def _codex_paths_from_config() -> list[str]:
    """The Codex desktop app records its bundled CLI as CODEX_CLI_PATH in config.toml
    (the WindowsApps folder itself cannot be listed). Only files named codex(.exe) count."""
    try:
        data = tomllib.loads((codex_home() / "config.toml").read_text(encoding="utf-8"))
    except Exception:
        return []
    out = []
    for srv in (data.get("mcp_servers") or {}).values():
        p = ((srv or {}).get("env") or {}).get("CODEX_CLI_PATH") if isinstance(srv, dict) else None
        if isinstance(p, str) and os.path.isabs(p) and Path(p).name.lower() in ("codex", "codex.exe") \
                and _is_exe(Path(p)):
            out.append(p)
    return out


def codex_user_defaults() -> dict:
    """model / effort from the user's Codex config. The config file itself is
    NOT loaded by child runs (--ignore-user-config), so these are passed as flags."""
    try:
        data = tomllib.loads((codex_home() / "config.toml").read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    if isinstance(data.get("model"), str) and _MODEL_RE.match(data["model"]):
        out["model"] = data["model"]
    if data.get("model_reasoning_effort") in CODEX_EFFORTS:
        out["effort"] = data["model_reasoning_effort"]
    win = data.get("windows")
    if isinstance(win, dict) and win.get("sandbox") in ("elevated", "unelevated"):
        out["windows_sandbox"] = win["sandbox"]
    return out


# ---------------------------------------------------------------- running

def kill_tree(p: subprocess.Popen):
    try:
        if IS_WIN:
            if p.poll() is None:
                tk = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
                subprocess.run([tk, "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=30)
        else:
            os.killpg(p.pid, signal.SIGKILL)   # the group can outlive its leader
    except Exception:
        pass
    try:
        p.kill()
    except Exception:
        pass


def _cap_text(b: bytes) -> str:
    t = b[:MAX_OUTPUT].decode("utf-8", "ignore" if len(b) > MAX_OUTPUT else "replace")
    return t + ("\n[... output truncated]" if len(b) > MAX_OUTPUT else "")


class _Capped:
    """Keeps at most `cap` bytes of a stream and counts the rest."""

    def __init__(self, cap: int):
        self.cap, self.kept, self.dropped, self.parts = cap, 0, 0, []

    def feed(self, chunk: bytes):
        take = chunk[: self.cap - self.kept]
        if take:
            self.parts.append(take)
            self.kept += len(take)
        self.dropped += len(chunk) - len(take)

    def close(self):
        pass

    def text(self) -> str:
        t = b"".join(self.parts).decode("utf-8", "replace")
        return t + (f"\n[... {self.dropped} more bytes discarded]" if self.dropped else "")


class _CodexEvents:
    """Parses `codex exec --json` while it streams, keeping only what is needed, so a
    long run cannot push the final events out of a capped buffer."""

    MAX_LINE = 4 * MAX_OUTPUT

    def __init__(self):
        self.buf = b""
        self.skipping = False
        self.session_id: str | None = None
        self.last = ""
        self.outcome: str | None = None        # last of turn.completed / turn.failed
        self.errors: list[str] = []            # includes recoverable ones (reconnects)

    def feed(self, chunk: bytes):
        *lines, rest = (self.buf + chunk).split(b"\n")
        for i, line in enumerate(lines):
            if i == 0 and self.skipping:
                self.skipping = False
                continue
            self._line(line)
        if len(rest) > self.MAX_LINE:
            self.skipping, rest = True, b""
        self.buf = rest

    def close(self):
        if self.buf and not self.skipping:
            self._line(self.buf)
        self.buf = b""

    def _line(self, raw: bytes):
        try:
            ev = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        t = ev.get("type")
        if t == "thread.started" and self.session_id is None:
            tid = str(ev.get("thread_id") or "").lower()
            if _UUID_RE.match(tid):
                self.session_id = tid
        elif t == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                self.last = _cap_text(item["text"].encode("utf-8", "replace"))
        elif t in ("turn.completed", "turn.failed"):
            self.outcome = t
        if t in ("error", "turn.failed"):
            e = ev.get("error")
            msg = ev.get("message") or (e.get("message") if isinstance(e, dict) else None) or json.dumps(ev)
            self.errors = (self.errors + [str(msg)[:500]])[-10:]


def _drain(stream, sink):
    try:
        while chunk := stream.read1(65536):
            sink.feed(chunk)
    except (OSError, ValueError):
        pass
    sink.close()
    stream.close()


def _feed_stdin(p: subprocess.Popen, prompt: str | None):
    try:
        if prompt is not None:
            p.stdin.write(prompt.encode("utf-8"))
    except (OSError, ValueError):
        pass
    try:
        p.stdin.close()
    except (OSError, ValueError):
        pass


def _batch_safe(cmd: list[str]):
    if IS_WIN and cmd[0].lower().endswith((".cmd", ".bat")):
        bad = [a for a in cmd[1:] if _BATCH_UNSAFE & set(a)]
        if bad:
            raise FriendsError(f"refusing to pass {bad[0]!r} through a .cmd wrapper; "
                               "set FRIENDS_CODEX/FRIENDS_CLAUDE to the native .exe")


def _run(cmd: list[str], prompt: str | None, cwd: str, timeout: float, job: Job | None, out_sink=None):
    """-> (returncode or None, stdout sink, stderr text, elapsed, note).

    The deadline covers everything, including sending the prompt: stdin is fed
    from its own thread, so a child that never reads cannot block us."""
    _batch_safe(cmd)
    out = out_sink or _Capped(MAX_OUTPUT)
    err = _Capped(200_000)
    env = os.environ.copy()
    env[NEST_ENV] = "1"
    kw: dict = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True})
    t0 = time.monotonic()
    if job and job.cancelled.is_set():
        return None, out, "", 0.0, "cancelled"
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, cwd=cwd, env=env, **kw)
    except OSError as e:
        return None, out, f"could not start {cmd[0]}: {e}", 0.0, "error"
    note = ""
    readers = [threading.Thread(target=_drain, args=(p.stdout, out), daemon=True),
               threading.Thread(target=_drain, args=(p.stderr, err), daemon=True)]
    try:
        if job and not job.attach(p):
            kill_tree(p)
        for t in readers:
            t.start()
        threading.Thread(target=_feed_stdin, args=(p, prompt), daemon=True).start()
        try:
            p.wait(timeout=max(0.1, timeout - (time.monotonic() - t0)))
        except subprocess.TimeoutExpired:
            note = "timeout"
            kill_tree(p)
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        for t in readers:
            t.join(timeout=10)
        if any(t.is_alive() for t in readers):
            kill_tree(p)                       # a leftover descendant still holds the pipes
    except BaseException:                      # Ctrl-C and friends: never leave an agent running
        kill_tree(p)
        raise
    etext = err.text()
    if job and job.cancelled.is_set():
        note = "cancelled"
    if note == "timeout":
        etext = f"timed out after {timeout:.0f}s\n{etext}"
    return (p.returncode if not note else None), out, etext, time.monotonic() - t0, note


CLAUDE_FAMILIES = ("fable", "opus", "sonnet", "haiku")


def normalize_claude_model(name: str | None) -> str | None:
    """'Opus 1M' -> 'opus[1m]'. Full ids such as claude-opus-4-1 pass through unchanged."""
    if not name:
        return None
    s = name.strip()
    low = s.lower()
    if re.fullmatch(r"claude-[a-z]+-\d[\w-]*(\[1m\])?", low):
        return low
    for fam in CLAUDE_FAMILIES:
        if fam in low:
            return fam + ("[1m]" if "1m" in low.replace(" ", "") else "")
    return check_model(s)


def run_claude(prompt: str, cwd: str, *, write: bool = False, model: str | None = None,
               system: str | None = None, timeout: float = DEFAULT_TIMEOUT,
               job: Job | None = None) -> Result:
    """Headless `claude -p` in restricted + safe mode.

    read  : Read/Glob/Grep only, never prompts.
    write : adds Edit/Write; edits auto-accepted but confined to cwd. Never shell or web.
    No hooks, MCP servers, plugins, CLAUDE.md or settings files are loaded in either mode.
    """
    exe = find_claude()
    if not exe:
        return Result(False, "", "claude CLI not found (install Claude Code, or set FRIENDS_CLAUDE "
                      "to the full path of the claude executable)")
    cmd = [exe, "-p", "--output-format", "text", "--restricted", "--safe-mode", "--strict-mcp-config",
           "--permission-mode", "acceptEdits" if write else "dontAsk",
           "--tools", CLAUDE_WRITE_TOOLS if write else CLAUDE_READ_TOOLS]
    model = normalize_claude_model(model)
    if model:
        cmd += ["--model", model]
    if system:
        cmd += ["--append-system-prompt", system]
    rc, out, err, dt, note = _run(cmd, prompt, cwd, timeout, job)
    return Result(rc == 0, out.text(), err, dt, cmd=cmd, cancelled=(note == "cancelled"))


def _codex_flags(*, write: bool, model: str | None, effort: str | None, cwd: str, outfile: str) -> list[str]:
    """Options that go BEFORE the exec subcommand (resume/review), so they also apply on resume."""
    d = codex_user_defaults()
    model = check_model(model) or d.get("model")
    effort = check_effort(effort) or d.get("effort") or "high"
    flags = ["--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
             "-s", "workspace-write" if write else "read-only",
             "-C", cwd, "-o", outfile,
             "-c", 'approval_policy="never"']
    if write:
        flags += ["-c", "sandbox_workspace_write.network_access=false",
                  "-c", "sandbox_workspace_write.writable_roots=[]",
                  "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                  "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
    if IS_WIN:
        # Codex needs a Windows sandbox implementation chosen; it normally lives in the
        # (ignored) user config, so carry the user's choice over, defaulting to unelevated.
        flags += ["-c", f'windows.sandbox="{d.get("windows_sandbox", "unelevated")}"']
    if model:
        flags += ["-m", model]
    if effort:
        flags += ["-c", f'model_reasoning_effort="{effort}"']
    return flags


def _read_capped(path: str) -> str:
    try:
        with open(path, "rb") as f:
            b = f.read(MAX_OUTPUT + 1)
    except OSError:
        return ""
    return _cap_text(b)


def _codex_exec(cmd: list[str], prompt: str | None, cwd: str, timeout: float,
                outfile: str, job: Job | None) -> Result:
    ev = _CodexEvents()
    rc, _, err, dt, note = _run(cmd, prompt, cwd, timeout, job, ev)
    text = _read_capped(outfile)
    if not text.strip():
        text = ev.last
    # Codex emits "error" events for connection retries it recovers from; only the
    # turn's final outcome decides success.
    ok = rc == 0 and ev.outcome == "turn.completed" and bool(text.strip())
    if not ok:
        if rc == 0 and ev.outcome is None:
            ev.errors.append("codex exited without reporting a completed turn")
        err = "\n".join([err.strip(), *ev.errors]).strip()
    return Result(ok, text, err, dt, ev.session_id, cmd, cancelled=(note == "cancelled"))


def _tempfile(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".txt")
    os.close(fd)
    return path


def run_codex(prompt: str, cwd: str, *, write: bool = False, model: str | None = None,
              effort: str | None = None, resume: str | None = None,
              timeout: float = DEFAULT_TIMEOUT, job: Job | None = None) -> Result:
    """Headless `codex exec` (or `codex exec ... resume <id>`), sandboxed to cwd."""
    exe = find_codex()
    if not exe:
        return Result(False, "", "codex CLI not found (install Codex and run `codex login`, or set "
                      "FRIENDS_CODEX to the full path of the codex executable)")
    resume = check_session_id(resume)
    check_model(model), check_effort(effort)              # validate before allocating anything
    outfile = _tempfile("friends-codex-")
    try:
        cmd = [exe, "exec", *_codex_flags(write=write, model=model, effort=effort, cwd=cwd, outfile=outfile)]
        if resume:
            cmd += ["resume", resume]
        cmd += ["-"]  # prompt on stdin
        return _codex_exec(cmd, prompt, cwd, timeout, outfile, job)
    finally:
        if os.path.exists(outfile):
            os.unlink(outfile)


def run_codex_review(cwd: str, *, base: str | None = None, commit: str | None = None,
                     prompt: str | None = None, model: str | None = None,
                     effort: str | None = None, timeout: float = DEFAULT_TIMEOUT,
                     job: Job | None = None) -> Result:
    """Codex's built-in `exec review` against the git repo at cwd (read-only sandbox)."""
    exe = find_codex()
    if not exe:
        return Result(False, "", "codex CLI not found (install Codex and run `codex login`, or set FRIENDS_CODEX)")
    base, commit = check_ref(base, "base"), check_ref(commit, "commit")
    if base and commit:
        raise FriendsError("pass either base or commit, not both")
    check_model(model), check_effort(effort)
    outfile = _tempfile("friends-review-")
    try:
        cmd = [exe, "exec", *_codex_flags(write=False, model=model, effort=effort, cwd=cwd, outfile=outfile), "review"]
        if prompt:
            # Codex cannot combine --uncommitted/--base/--commit with a custom prompt, so the
            # exact git command for the scope goes into the prompt instead of a vague description.
            if base:
                scope = f"the changes on this branch relative to `{base}` (get them with `git diff {base}...HEAD`)"
            elif commit:
                scope = f"the changes introduced by commit `{commit}` (get them with `git show {commit}`)"
            else:
                scope = ("the uncommitted changes (get them with `git diff HEAD`, or `git diff --cached` plus "
                         "`git diff` if there is no commit yet; also list untracked files with "
                         "`git ls-files --others --exclude-standard` and read their full contents)")
            prompt = f"Review {scope} in this repository. Review only that diff.\n\nFocus: {prompt}"
            cmd += ["-"]
        elif base:
            cmd += ["--base", base]
        elif commit:
            cmd += ["--commit", commit]
        else:
            cmd += ["--uncommitted"]
        return _codex_exec(cmd, prompt, cwd, timeout, outfile, job)
    finally:
        if os.path.exists(outfile):
            os.unlink(outfile)


def nested() -> bool:
    return bool(os.environ.get(NEST_ENV))


def python_exe() -> str:
    return sys.executable
