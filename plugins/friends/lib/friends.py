"""friends: Claude Code and OpenAI Codex as two agents that check each other.

  friends codex  "prompt"            ask Codex (read-only)        -w = may edit files   --resume <id>
  friends claude "prompt"            ask Claude (read-only)       -w = may edit files
  friends review [--base B|--commit SHA] [focus]   Codex code review of the repo in cwd
  friends debate "question"          both answer, critique each other, Claude sums up
  friends setup-codex [--dry-run]    let Codex call Claude too (edits CODEX_HOME/config.toml and AGENTS.md)
  friends remove-codex               undo setup-codex
  friends doctor [--live]            check the setup; --live also runs a tiny call through each side

Use "-" (the default) to read the prompt from stdin, which keeps it off the command line.
-C DIR sets the working directory (default: cwd).
The Claude Code side (Claude -> Codex) is installed by the plugin itself; nothing to run for it.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402  (exits with a clear message on Python < 3.11)

import argparse  # noqa: E402
import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import tomllib  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from pathlib import Path  # noqa: E402

# Windows consoles default to a legacy code page; model output has curly quotes and dashes.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = core.HERE
# The plugin cache path changes on every plugin update, so the Codex side runs
# from a stable copy that friends owns (tracked by a manifest) instead. It lives
# inside the Codex home, so separate Codex profiles never share or remove it.
PRODUCT = "friends-claude-codex-bridge"
SERVER = "friends_claude"
BEGIN, END = "# >>> friends >>>", "# <<< friends <<<"
MD_BEGIN, MD_END = "<!-- >>> friends >>> -->", "<!-- <<< friends <<< -->"
RUNTIME = ("core.py", "bridge_mcp.py", "friends.py", "AGENTS-section.md")
TOOL_NAMES = {"claude": {"ask_claude", "ask_claude_write"},
              "codex": {"ask_codex", "ask_codex_write", "codex_review"}}


def codex_cfg() -> Path:
    return core.codex_home() / "config.toml"


def stable() -> Path:
    return core.codex_home().resolve() / "friends-runtime"


def manifest_path() -> Path:
    return stable() / "friends-manifest.json"


def codex_agents() -> Path:
    return core.codex_home() / "AGENTS.md"


def _read_prompt(p: str | None) -> str:
    if p is None or p == "-":
        return sys.stdin.read()
    return p


def _print(r: core.Result, label: str):
    print(f"\n=== {label} ({r.elapsed:.0f}s{'' if r.ok else ', FAILED'}) ===\n")
    print(r.as_text(), flush=True)


def _guard():
    if core.nested():
        print("friends: nested cross-call blocked (already inside a Claude<->Codex call).", file=sys.stderr)
        raise SystemExit(3)


# ---------------------------------------------------------------- ask / review

def cmd_codex(a):
    r = core.run_codex(_read_prompt(a.prompt), core.check_cwd(a.cwd, required=False, write=a.write), write=a.write,
                       model=a.model, effort=a.effort, resume=a.resume, timeout=core.check_timeout(a.timeout))
    print(r.as_text())
    return 0 if r.ok else 1


def cmd_claude(a):
    r = core.run_claude(_read_prompt(a.prompt), core.check_cwd(a.cwd, required=False, write=a.write), write=a.write,
                        model=a.model, timeout=core.check_timeout(a.timeout))
    print(r.as_text())
    return 0 if r.ok else 1


def cmd_review(a):
    r = core.run_codex_review(core.check_cwd(a.cwd, required=False, write=False), base=a.base, commit=a.commit,
                              prompt=(_read_prompt(a.prompt) if a.prompt else None), model=a.model, effort=a.effort,
                              timeout=core.check_timeout(a.timeout))
    print(r.as_text())
    return 0 if r.ok else 1


# ---------------------------------------------------------------- debate

CRITIQUE = """You are reviewing another AI assistant's answer to the same question you just answered.

QUESTION:
{q}

YOUR EARLIER ANSWER:
{mine}

OTHER ASSISTANT'S ANSWER:
{theirs}

Do three things, briefly and concretely:
1. Points where the other answer is wrong, unsupported, or missed something (cite file paths or facts you can verify in cwd).
2. Points where the other answer is right and you were wrong or incomplete. Be honest.
3. Your FINAL position on the question, revised if warranted.
Do not restate either answer in full."""

SYNTH = """Two AI assistants (Claude and Codex) answered a question independently, then critiqued each other.
Write a short, decisive synthesis for the user: what both agree on, what remains disputed and why,
and the recommended answer. Flag anything that must be verified by a human. Plain prose, no headers.

QUESTION:
{q}

CLAUDE ANSWER:
{ca}

CODEX ANSWER:
{xa}

CLAUDE'S CRITIQUE OF CODEX:
{cc}

CODEX'S CRITIQUE OF CLAUDE:
{xc}"""


def _save_debate(path: str, q: str, parts: list[tuple[str, core.Result]], complete: bool):
    body = [f"# friends debate{'' if complete else ' (INCOMPLETE: a step failed)'}\n\n**Question**\n\n{q}\n"]
    for label, r in parts:
        body.append(f"## {label}{'' if r.ok else ' (FAILED)'}\n\n{r.text if r.ok else r.as_text()}\n")
    Path(path).write_text("\n".join(body), encoding="utf-8")
    print(f"\n[friends] transcript saved to {path}", file=sys.stderr)


def cmd_debate(a):
    q = _read_prompt(a.prompt)
    cwd = core.check_cwd(a.cwd, required=False, write=False)
    timeout = core.check_timeout(a.timeout)
    parts: list[tuple[str, core.Result]] = []

    def finish(ok: bool) -> int:
        if a.out:
            _save_debate(a.out, q, parts, ok)
        if not ok:
            print("\n[friends] a step failed; the debate is incomplete.", file=sys.stderr)
        return 0 if ok else 1

    print(f"[friends] round 1: both answering independently (cwd={cwd}) ...", file=sys.stderr, flush=True)
    with ThreadPoolExecutor(2) as ex:
        fc = ex.submit(core.run_claude, q, cwd, model=a.claude_model, timeout=timeout)
        fx = ex.submit(core.run_codex, q, cwd, model=a.codex_model, effort=a.effort, timeout=timeout)
        rc, rx = fc.result(), fx.result()
    parts += [("Claude, round 1", rc), ("Codex, round 1", rx)]
    _print(rc, "Claude, round 1")
    _print(rx, "Codex, round 1")
    if not (rc.ok and rx.ok):
        return finish(False)
    print("\n[friends] round 2: each critiques the other ...", file=sys.stderr, flush=True)
    with ThreadPoolExecutor(2) as ex:
        fc = ex.submit(core.run_claude, CRITIQUE.format(q=q, mine=rc.text, theirs=rx.text), cwd,
                       model=a.claude_model, timeout=timeout)
        fx = ex.submit(core.run_codex, CRITIQUE.format(q=q, mine=rx.text, theirs=rc.text), cwd,
                       model=a.codex_model, effort=a.effort, resume=rx.session_id, timeout=timeout)
        cc, xc = fc.result(), fx.result()
    parts += [("Claude critiques Codex", cc), ("Codex critiques Claude", xc)]
    _print(cc, "Claude critiques Codex")
    _print(xc, "Codex critiques Claude")
    if not (cc.ok and xc.ok):
        return finish(False)
    if a.no_synth:
        return finish(True)
    print("\n[friends] round 3: synthesis ...", file=sys.stderr, flush=True)
    s = core.run_claude(SYNTH.format(q=q, ca=rc.text, xa=rx.text, cc=cc.text, xc=xc.text), cwd,
                        model=a.claude_model, timeout=timeout)
    parts.append(("Synthesis", s))
    _print(s, "Synthesis")
    return finish(s.ok)


# ---------------------------------------------------------------- file helpers

def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _backup(p: Path) -> Path | None:
    if not p.exists():
        return None
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    b = p.with_name(f"{p.name}.bak-friends-{stamp}")
    n = 1
    while b.exists():
        b = p.with_name(f"{p.name}.bak-friends-{stamp}-{n}")
        n += 1
    shutil.copy2(p, b)
    return b


def _read(p: Path) -> str:
    """Exact text (line endings preserved); '' if the file does not exist."""
    return p.read_bytes().decode("utf-8") if p.exists() else ""


def _atomic_write(p: Path, data: str | bytes):
    """Write via a private temp file and os.replace. A symlink (dotfiles setups) is
    kept: the file it points to is replaced, not the link."""
    p = Path(os.path.realpath(p))
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".friends-tmp", dir=p.parent)   # mode 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
        if p.exists():
            shutil.copymode(p, tmp)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _check_markers(text: str, begin: str, end: str, where: Path):
    nb, ne = text.count(begin), text.count(end)
    if nb != ne or nb > 1 or (nb == 1 and text.index(begin) > text.index(end)):
        raise SystemExit(f"ERROR: {where} has broken or duplicated friends markers ({begin!r} / {end!r}). "
                         "Fix them by hand, then rerun.")


def _splice(text: str, begin: str, end: str, block: str | None) -> str:
    """Replace (or remove when block is None) the single marked region; append if absent."""
    pat = re.compile(re.escape(begin) + r".*?" + re.escape(end) + r"\r?\n?", re.S)
    if pat.search(text):
        return pat.sub(lambda m: block or "", text, count=1)
    if block is None:
        return text
    sep = "" if (not text or text.endswith("\n\n")) else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + block


def _describe(p: Path, begin: str, old: str, new: str, block: str):
    """Preview for the dry run. Shows ONLY text friends adds, never the user's own
    lines: config.toml can hold tokens, and this output lands in a chat."""
    if old == new:
        print("  already up to date")
        return
    print(f"  would {'replace the existing friends block' if begin in old else 'append this block'};"
          " everything else in the file stays as it is:\n")
    print("\n".join("    + " + l for l in block.strip().splitlines()))


# ---------------------------------------------------------------- Codex side (Codex -> Claude)

def codex_block() -> str:
    # env_vars: Codex starts MCP servers with a minimal environment, so pass these through
    return f"""{BEGIN}
# Added by the friends plugin (setup-codex). Lets Codex call Claude Code. Remove with remove-codex.
[mcp_servers.{SERVER}]
command = {_toml_str(core.python_exe())}
args = ["-B", {_toml_str(str(stable() / "bridge_mcp.py"))}, "--serve", "claude"]
env_vars = ["FRIENDS_CLAUDE", "FRIENDS_NESTED"]
startup_timeout_sec = 60
tool_timeout_sec = 600

[mcp_servers.{SERVER}.tools.ask_claude]
approval_mode = "approve"

[mcp_servers.{SERVER}.tools.ask_claude_write]
approval_mode = "prompt"
{END}
"""


def agents_block() -> str:
    md = (HERE / "AGENTS-section.md").read_text(encoding="utf-8")
    md = md.replace("{FRIENDS}", str(stable() / "friends.py")).replace("{PYTHON}", core.python_exe())
    return f"{MD_BEGIN}\n{md.strip()}\n{MD_END}\n"


def _parse_toml(text: str, what: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"ERROR: {what} is not valid TOML ({e}). Nothing was changed.")


def _plan_codex_config() -> tuple[str, str]:
    p = codex_cfg()
    old = _read(p)
    data = _parse_toml(old, str(p))
    _check_markers(old, BEGIN, END, p)
    if SERVER in (data.get("mcp_servers") or {}) and BEGIN not in old:
        raise SystemExit(f"ERROR: {p} already defines an MCP server named {SERVER!r} that friends did not add. "
                         "Nothing was changed.")
    new = _splice(old, BEGIN, END, codex_block())
    srv = (_parse_toml(new, f"the edited {p}").get("mcp_servers") or {}).get(SERVER) or {}
    if srv.get("command") != core.python_exe():
        raise SystemExit("ERROR: could not verify the new config block. Nothing was changed.")
    return old, new


def _plan_agents() -> tuple[str, str]:
    p = codex_agents()
    old = _read(p)
    _check_markers(old, MD_BEGIN, MD_END, p)
    return old, _splice(old, MD_BEGIN, MD_END, agents_block())


def _manifest() -> dict | None:
    """The manifest, only if friends really wrote it."""
    try:
        m = json.loads(manifest_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(m, dict) and m.get("product") == PRODUCT and isinstance(m.get("files"), dict):
        return m
    return None


def _plan_runtime() -> list[tuple[Path, bytes]]:
    """Files to write (only those that differ). Refuses folders or edits that are not ours."""
    d, m = stable(), _manifest()
    if d.exists() and m is None and any(d.iterdir()):
        raise SystemExit(f"ERROR: {d} exists but was not created by friends; move it away first. "
                         "Nothing was changed.")
    want = {n: (HERE / n).read_bytes() for n in RUNTIME}
    for n in RUNTIME:
        f = d / n
        if f.exists() and _sha(f) != m["files"].get(n) and f.read_bytes() != want[n]:
            raise SystemExit(f"ERROR: {f} was modified since friends installed it; move it away first. "
                             "Nothing was changed.")
    man = json.dumps({"product": PRODUCT, "version": core.VERSION,
                      "files": {n: hashlib.sha256(b).hexdigest() for n, b in want.items()}}, indent=2).encode()
    plan = [(d / n, b) for n, b in want.items()] + [(manifest_path(), man)]
    return [(p, b) for p, b in plan if not p.exists() or p.read_bytes() != b]


def _apply(changes: list[tuple[Path, bytes]], backup: set[Path]):
    """Write every file or none: on any failure the ones already written are restored."""
    done: list[tuple[Path, bytes | None]] = []
    try:
        for p, data in changes:
            before = p.read_bytes() if p.exists() else None
            if p in backup and before is not None:
                print(f"  backup: {_backup(p)}")
            _atomic_write(p, data)
            done.append((p, before))
            print(f"  updated {p}")
    except BaseException:
        for p, before in reversed(done):
            if before is None:
                p.unlink(missing_ok=True)
            else:
                _atomic_write(p, before)
        print("ERROR: a step failed; every file was put back as it was.", file=sys.stderr)
        raise


def cmd_setup_codex(a):
    dry = a.dry_run
    print(f"friends {core.VERSION} setup-codex{' (dry run)' if dry else ''}")
    print(f"  python     : {core.python_exe()}")
    print(f"  claude     : {core.find_claude()}")
    print(f"  codex      : {core.find_codex()}")
    print(f"  CODEX_HOME : {core.codex_home()}")
    if not core.find_claude() or not core.find_codex():
        print("ERROR: both CLIs must be installed and signed in first.")
        return 1
    # plan everything first; abort before touching anything if any part is unsafe
    cfg_old, cfg_new = _plan_codex_config()
    ag_old, ag_new = _plan_agents()
    runtime = _plan_runtime()

    if dry:
        print(f"\n[1/3] bridge files in {stable()}")
        print("  would write " + ", ".join(p.name for p, _ in runtime) if runtime else "  already up to date")
        print(f"\n[2/3] {codex_cfg()}")
        _describe(codex_cfg(), BEGIN, cfg_old, cfg_new, codex_block())
        print(f"\n[3/3] {codex_agents()}")
        _describe(codex_agents(), MD_BEGIN, ag_old, ag_new, agents_block())
        print("\nDry run only; nothing was changed.")
        return 0

    changes = list(runtime)
    if cfg_old != cfg_new:
        changes.append((codex_cfg(), cfg_new.encode("utf-8")))
    if ag_old != ag_new:
        changes.append((codex_agents(), ag_new.encode("utf-8")))
    if not changes:
        print("\nAlready up to date; nothing was changed.")
        return 0
    _apply(changes, {codex_cfg(), codex_agents()})
    print("\nDone. Restart Codex so it picks up the change.")
    print("Rerun setup-codex after each plugin update (doctor reports when the copy is stale).")
    return 0


def cmd_remove_codex(a):
    print("friends remove-codex")
    changes = []
    for p, b, e in ((codex_cfg(), BEGIN, END), (codex_agents(), MD_BEGIN, MD_END)):
        text = _read(p)
        if b in text or e in text:
            _check_markers(text, b, e, p)
            new = _splice(text, b, e, None)
            if p == codex_cfg():
                _parse_toml(new, f"{p} without the friends block")
            changes.append((p, new.encode("utf-8")))
    _apply(changes, {p for p, _ in changes})
    m = _manifest()
    if m is None:
        if stable().exists():
            print(f"  {stable()} has no friends manifest; left untouched")
        return 0
    kept = []
    for name in RUNTIME:
        f = stable() / name
        if f.exists():
            if _sha(f) == m["files"].get(name):
                f.unlink()
            else:
                kept.append(f.name)
    cache = stable() / "__pycache__"
    if cache.is_dir():                         # bytecode Python generated from our own modules
        for f in cache.iterdir():
            if f.name.split(".")[0] in ("core", "bridge_mcp", "friends") and f.suffix == ".pyc":
                f.unlink()
        try:
            cache.rmdir()
        except OSError:
            pass
    left = [p.name for p in stable().iterdir() if p != manifest_path()]
    if left:                                   # keep the manifest, so a later setup still knows the folder
        print(f"  {stable()} kept, because it holds files that friends did not install or that were edited: "
              + ", ".join(sorted(left)))
    else:
        manifest_path().unlink()
        stable().rmdir()
        print(f"  removed {stable()}")
    return 0


# ---------------------------------------------------------------- doctor

def configured_python() -> tuple[str, str | None]:
    """The interpreter the plugin's .mcp.json will launch: $FRIENDS_PYTHON or python3."""
    want = os.environ.get("FRIENDS_PYTHON") or "python3"
    if os.path.isabs(want):
        return want, (want if Path(want).is_file() else None)
    return want, core.trusted_which(want)


def _handshake(cmd: list[str]) -> tuple[set[str], str]:
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "doctor", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    try:
        cp = subprocess.run(cmd, input="".join(json.dumps(m) + "\n" for m in msgs),
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
        lines = [json.loads(l) for l in cp.stdout.splitlines() if l.strip()]
        names = {t["name"] for l in lines if l.get("id") == 2 for t in l["result"]["tools"]}
        return names, ", ".join(sorted(names)) or cp.stderr.strip()[-300:]
    except Exception as e:
        return set(), f"{type(e).__name__}: {e}"


def cmd_doctor(a):
    ok = True

    def check(label, cond, detail="", required=True):
        nonlocal ok
        if required:
            ok &= bool(cond)
        tag = "ok" if cond else ("XX" if required else "--")
        print(f"  [{tag}] {label}" + (f"  {detail}" if detail else ""))

    print(f"friends {core.VERSION} doctor")
    want, exe = configured_python()
    pyver = ""
    if exe:
        try:
            cp = subprocess.run([exe, "-c", "import sys;print(sys.version.split()[0]);"
                                 "raise SystemExit(0 if sys.version_info>=(3,11) else 1)"],
                                capture_output=True, text=True, timeout=30)
            pyver, py_ok = cp.stdout.strip(), cp.returncode == 0 and cp.stdout.strip() != ""
        except Exception as e:
            py_ok, pyver = False, str(e)
    else:
        py_ok = False
    check(f"plugin interpreter ({'FRIENDS_PYTHON' if os.environ.get('FRIENDS_PYTHON') else 'python3'}) is Python 3.11+",
          py_ok, f"{exe or want} {pyver}" if exe else
          f"{want!r} not found on PATH; set FRIENDS_PYTHON to the full path of python 3.11+ and restart Claude Code")
    is_set, _ = core._override("FRIENDS_CLAUDE")
    c = core.find_claude()
    check("claude CLI", c, c or ("FRIENDS_CLAUDE is set but is not an absolute path to an executable" if is_set
                                 else "install Claude Code, or set FRIENDS_CLAUDE"))
    is_set, _ = core._override("FRIENDS_CODEX")
    x = core.find_codex()
    check("codex CLI", x, x or ("FRIENDS_CODEX is set but is not the absolute path of a native codex executable" if is_set else
                                "install Codex and run `codex login`, or set FRIENDS_CODEX. Searched PATH and: "
                                + "; ".join(core.codex_search_locations())))
    # optional reverse direction: check what is really installed, not just a marker
    text = _read(codex_cfg())
    try:
        installed = (tomllib.loads(text).get("mcp_servers") or {}).get(SERVER)
    except tomllib.TOMLDecodeError as e:
        installed = None
        check("Codex config is valid TOML", False, f"{codex_cfg()}: {e}")
    check("optional: Codex can call Claude (setup-codex)", installed, str(codex_cfg()), required=False)
    if installed:
        stale = [n for n in RUNTIME
                 if not (stable() / n).exists() or _sha(stable() / n) != _sha(HERE / n)]
        check("Codex-side copy matches this plugin version", not stale,
              "current" if not stale else f"stale ({', '.join(stale)}); rerun setup-codex")
    if a.live:
        print("\nlive checks (tiny prompts, a few seconds each):")
        cwd = str(HERE)
        r = core.run_codex("Reply with exactly the word PONG.", cwd, effort="low", timeout=180)
        check("codex exec round trip", r.ok and "PONG" in r.text.upper(),
              f"{r.elapsed:.0f}s {r.text.strip()[:60]!r}" + ("" if r.ok else f" {r.stderr.strip()[-300:]!r}"))
        check("codex session id from CLI", r.session_id, r.session_id or "missing: resume would not work")
        if r.session_id:
            r2 = core.run_codex("Now reply with exactly the word PING.", cwd, effort="low", resume=r.session_id, timeout=180)
            check("codex resume", r2.ok and "PING" in r2.text.upper(), f"{r2.elapsed:.0f}s {r2.text.strip()[:60]!r}")
        r = core.run_claude("Reply with exactly the word PONG.", cwd, timeout=180)
        check("claude -p round trip (restricted read mode)", r.ok and "PONG" in r.text.upper(),
              f"{r.elapsed:.0f}s {r.text.strip()[:60]!r}" + ("" if r.ok else f" {r.stderr.strip()[-300:]!r}"))
        if exe:
            for side in ("codex", "claude"):
                names, detail = _handshake([exe, "-B", str(HERE / "bridge_mcp.py"), "--serve", side])
                check(f"MCP bridge --serve {side} via the plugin interpreter", names == TOOL_NAMES[side], detail)
        if installed:
            names, detail = _handshake([str(installed.get("command")), *map(str, installed.get("args") or [])])
            check("the Codex-side server as installed", names == TOOL_NAMES["claude"], detail)
    print("\nall good" if ok else "\nsomething is off; see XX lines above")
    return 0 if ok else 1


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(prog="friends", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, codex=False):
        p.add_argument("-C", "--cwd", default=os.getcwd(), help="working directory for the agent")
        p.add_argument("--timeout", type=int, default=core.DEFAULT_TIMEOUT)
        if codex:
            p.add_argument("--effort", choices=core.CODEX_EFFORTS, help="default: your Codex setting, else high")

    p = sub.add_parser("codex", help="ask Codex"); common(p, codex=True)
    p.add_argument("prompt", nargs="?", default="-"); p.add_argument("-w", "--write", action="store_true")
    p.add_argument("-m", "--model"); p.add_argument("--resume", metavar="SESSION_ID"); p.set_defaults(fn=cmd_codex)

    p = sub.add_parser("claude", help="ask Claude"); common(p)
    p.add_argument("prompt", nargs="?", default="-"); p.add_argument("-w", "--write", action="store_true")
    p.add_argument("-m", "--model"); p.set_defaults(fn=cmd_claude)

    p = sub.add_parser("review", help="Codex code review of the git repo in cwd"); common(p, codex=True)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--base"); g.add_argument("--commit")
    p.add_argument("prompt", nargs="?", help="optional review focus; - reads it from stdin"); p.add_argument("-m", "--model")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("debate", help="both answer, critique each other, Claude synthesises"); common(p, codex=True)
    p.add_argument("prompt", nargs="?", default="-"); p.add_argument("--claude-model"); p.add_argument("--codex-model")
    p.add_argument("--no-synth", action="store_true"); p.add_argument("-o", "--out", help="save markdown transcript here")
    p.set_defaults(fn=cmd_debate)

    p = sub.add_parser("setup-codex", help="let Codex call Claude too")
    p.add_argument("--dry-run", action="store_true", help="show the exact changes, change nothing")
    p.set_defaults(fn=cmd_setup_codex)
    sub.add_parser("remove-codex", help="undo setup-codex").set_defaults(fn=cmd_remove_codex)
    p = sub.add_parser("doctor", help="check the setup"); p.add_argument("--live", action="store_true"); p.set_defaults(fn=cmd_doctor)

    a = ap.parse_args(argv)
    _guard()                                   # every command, doctor and setup included
    try:
        return a.fn(a)
    except core.FriendsError as e:
        print(f"friends: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
