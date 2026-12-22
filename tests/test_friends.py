"""Regression tests. No model calls, no network, no changes outside temp folders."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
LIB = Path(__file__).resolve().parents[1] / "plugins" / "friends" / "lib"
sys.path.insert(0, str(LIB))
import bridge_mcp as bridge  # noqa: E402
import core  # noqa: E402
import friends  # noqa: E402

SID = "01a299dd-c082-7423-829b-93d09e8b16a8"


def py(code):
    return [sys.executable, "-c", code]


class Temp(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()


class Discovery(Temp):
    def test_patterns_are_absolute_and_per_platform(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ProgramFiles", None)
            for plat in ("linux", "darwin"):
                for p in core.codex_search_locations(plat):
                    self.assertNotIn("WindowsApps", p)
                    if os.name != "nt":
                        self.assertTrue(p.startswith("/"), p)
            os.environ["ProgramFiles"] = "relative"
            self.assertFalse([p for p in core.codex_search_locations("win32") if p.startswith("relative")])

    def test_project_executables_never_probed(self):
        exe = self.tmp / ("codex.exe" if os.name == "nt" else "codex")
        exe.write_text("x")
        exe.chmod(0o755)
        old = os.getcwd()
        os.chdir(self.tmp)
        try:
            with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", "", str(self.tmp)])}), \
                 mock.patch.object(core, "codex_search_locations", lambda: [str(exe)]), \
                 mock.patch.object(core, "_codex_paths_from_config", lambda: [str(exe)]), \
                 mock.patch.object(core, "_codex_version", side_effect=AssertionError("probed")):
                os.environ.pop("FRIENDS_CODEX", None)
                self.assertIsNone(core.find_codex())
        finally:
            os.chdir(old)

    def test_project_subfolder_on_path_skipped(self):
        ext = ".exe" if os.name == "nt" else ""
        proj, good = self.tmp / "proj", self.tmp / "good"
        for d in (proj / "node_modules" / ".bin", good):
            d.mkdir(parents=True)
            for n in ("codex", "claude"):
                (d / (n + ext)).write_text("x")
                (d / (n + ext)).chmod(0o755)
        old = os.getcwd()
        os.chdir(proj)
        try:
            path = os.pathsep.join([str(proj / "node_modules" / ".bin"), str(good)])
            with mock.patch.dict(os.environ, {"PATH": path}):
                os.environ.pop("FRIENDS_CODEX", None)
                os.environ.pop("FRIENDS_CLAUDE", None)
                self.assertEqual(core.find_codex(), str(good / ("codex" + ext)))
                self.assertEqual(core.find_claude(), str(good / ("claude" + ext)))
        finally:
            os.chdir(old)

    @unittest.skipUnless(os.name == "nt", "Windows wrappers")
    def test_cmd_override_resolves_to_native(self):
        w = self.tmp / "codex.cmd"
        w.write_text("x")
        with mock.patch.dict(os.environ, {"FRIENDS_CODEX": str(w)}):
            self.assertIsNone(core.find_codex())
            exe = self.tmp / "node_modules" / "@openai" / "codex" / "vendor" / "codex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("x")
            self.assertEqual(core.find_codex(), str(exe))

    def test_other_drive_root_refused(self):
        with mock.patch.object(core, "HOME", self.tmp / "elsewhere"), self.assertRaises(core.FriendsError):
            core.check_cwd(self.tmp.anchor, required=True)

    def test_home_and_parents_refused(self):
        for p in (core.HOME, core.HOME.parent, Path(core.HOME.anchor)):
            with self.assertRaises(core.FriendsError):
                core.check_cwd(str(p), required=True)
        self.assertEqual(core.check_cwd(str(core.HOME), required=True, write=False), str(core.HOME.resolve()))

    def test_bad_session_ids(self):
        for s in ("--last", "abc", SID.replace("-", ""), "{" + SID + "}"):
            with self.assertRaises(core.FriendsError):
                core.check_session_id(s)


class Running(Temp):
    def test_timeout_covers_child_that_never_reads_stdin(self):
        t = time.monotonic()
        rc, _, err, _, note = core._run(py("import time; time.sleep(60)"), "x" * 5_000_000, str(self.tmp), 2, None)
        self.assertLess(time.monotonic() - t, 15)
        self.assertEqual((rc, note), (None, "timeout"))
        self.assertIn("timed out", err)

    def test_kill_reaches_grandchildren(self):
        late = self.tmp / "late.txt"
        child = f"import time; time.sleep(4); open({str(late)!r}, 'w').close()"
        code = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(60)"
        self.assertEqual(core._run(py(code), None, str(self.tmp), 2, None)[4], "timeout")
        time.sleep(4)
        self.assertFalse(late.exists())

    def test_output_is_capped(self):
        with mock.patch.object(core, "MAX_OUTPUT", 1000):
            out = core._run(py("print('a' * 100000)"), None, str(self.tmp), 30, None)[1].text()
        self.assertLess(len(out), 1100)
        self.assertIn("discarded", out)

    def test_cap_counts_bytes(self):
        ev = core._CodexEvents()
        with mock.patch.object(core, "MAX_OUTPUT", 100):
            ev.feed(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "\u65e5" * 100}}).encode() + b"\n")
        self.assertLess(len(ev.last.encode()), 130)

    def codex(self, events, rc=0, final=""):
        code = (f"import sys\nfor e in {[json.dumps(e) for e in events]!r}: print(e)\n"
                f"open({str(self.tmp / 'o')!r}, 'w').write({final!r})\nsys.exit({rc})")
        return core._codex_exec(py(code), "p", str(self.tmp), 30, str(self.tmp / "o"), None)

    START = {"type": "thread.started", "thread_id": SID}
    MSG = {"type": "item.completed", "item": {"type": "agent_message", "text": "hi session id: " + "0" * 8}}
    DONE = {"type": "turn.completed"}

    def test_recovered_error_is_success(self):
        r = self.codex([self.START, {"type": "error", "message": "Reconnecting 1/5"}, self.MSG, self.DONE])
        self.assertTrue(r.ok)
        self.assertEqual(r.session_id, SID)

    def test_failures(self):
        self.assertFalse(self.codex([]).ok)
        self.assertFalse(self.codex([self.START, self.MSG]).ok)
        r = self.codex([self.START, {"type": "turn.failed", "error": {"message": "quota"}}])
        self.assertFalse(r.ok)
        self.assertIn("quota", r.as_text())

    def test_final_events_survive_long_output(self):
        ev = core._CodexEvents()
        ev.feed(json.dumps(self.START).encode() + b"\n")
        for _ in range(50):
            ev.feed(json.dumps({"type": "x", "pad": "y" * 200_000}).encode() + b"\n")
        ev.feed(json.dumps(self.MSG).encode()[:20])
        ev.feed(json.dumps(self.MSG).encode()[20:] + b"\n" + json.dumps(self.DONE).encode())
        ev.close()
        self.assertEqual((ev.session_id, ev.outcome), (SID, "turn.completed"))
        self.assertTrue(ev.last.startswith("hi"))

    def test_effort_default_comes_from_config(self):
        def flags(cfg, effort=None):
            with mock.patch.object(core, "codex_user_defaults", lambda: cfg):
                return " ".join(core._codex_flags(write=True, model=None, effort=effort, cwd="C", outfile="o"))
        self.assertIn('effort="low"', flags({"effort": "low"}))
        self.assertIn('effort="high"', flags({}))
        self.assertIn('effort="medium"', flags({"effort": "low"}, "medium"))


class Bridge(Temp):
    def setUp(self):
        super().setUp()
        self.sent = []
        for m in (mock.patch.object(bridge, "send", self.sent.append), mock.patch.object(bridge, "log"),
                  mock.patch.dict(os.environ)):
            m.start()
            self.addCleanup(m.stop)
        os.environ.pop(core.NEST_ENV, None)
        self.st = bridge.State("codex")

    def call(self, id_, name="ask_codex", **a):
        bridge.handle(self.st, {"jsonrpc": "2.0", "id": id_, "method": "tools/call",
                                "params": {"name": name, "arguments": {"prompt": "x", "cwd": str(self.tmp), **a}}})

    def test_disconnect_starts_no_queued_job(self):
        for tool in ("ask_codex", "ask_codex_write"):
            st = self.st = bridge.State("codex")
            started = []

            def fake(prompt, cwd, *, job, **kw):
                if job.cancelled.is_set():
                    return core.Result(False, "", cancelled=True)
                started.append(1)
                job.stop = threading.Event()
                job.stop.wait(20)
                return core.Result(False, "", cancelled=True)

            def slow_kill(job):
                if hasattr(job, "stop"):
                    job.stop.set()
                    time.sleep(0.3)          # time for a freed worker to grab the next job

            with mock.patch.object(core, "run_codex", fake), mock.patch.object(core.Job, "kill", slow_kill):
                for i in range(20):
                    self.call(i, tool)
                time.sleep(0.7)
                before = len(started)
                self.assertEqual(before, 4 if tool == "ask_codex" else 1)
                bridge.cancel_all(st)
                st.pool.shutdown(wait=True)
            self.assertEqual(len(started), before)
        self.assertEqual(self.sent, [])

    def test_busy_after_limit(self):
        gate = threading.Event()
        with mock.patch.object(core, "run_codex", lambda *a, **k: gate.wait(20) and core.Result(True, "ok")):
            for i in range(21):
                self.call(i)
            self.assertEqual([m["error"]["code"] for m in self.sent if "error" in m], [-32000])
            gate.set()
            self.st.pool.shutdown(wait=True)

    def test_queued_call_expires_on_time(self):
        gate, ran = threading.Event(), []

        def fake(*a, **k):
            ran.append(1)
            gate.wait(20)
            return core.Result(True, "ok")
        with mock.patch.object(core, "run_codex", fake):
            for i in range(4):
                self.call(i)
            with mock.patch.object(core, "check_timeout", lambda t: 1):
                self.call(9)
            time.sleep(1.5)
            self.assertEqual([m["id"] for m in self.sent], [9])
            self.assertIn("timed out while queued", self.sent[0]["result"]["content"][0]["text"])
            gate.set()
            self.st.pool.shutdown(wait=True)
        self.assertEqual((len(ran), len(self.sent), self.st.pending), (4, 5, 0))

    def test_session_must_be_known_and_same_folder(self):
        other = self.tmp / "other"
        other.mkdir()
        with mock.patch.object(core, "run_codex", lambda *a, **k: core.Result(True, "ok", session_id=SID)) :
            for id_, a in ((1, {"session_id": SID}), (2, {}), (3, {"session_id": SID}),
                           (4, {"session_id": SID, "cwd": str(other)})):
                self.call(id_, **a)
                while self.st.jobs:
                    time.sleep(0.01)
        got = {m["id"]: m["result"]["isError"] for m in self.sent}
        self.assertEqual(got, {1: True, 2: False, 3: False, 4: True})

    def test_bad_envelopes_always_answered(self):
        for m in ([], {"jsonrpc": "2.0", "id": 4}, {"id": 1, "method": "ping"},
                  {"jsonrpc": "2.0", "id": 5, "method": "ping", "params": [1]}):
            self.sent.clear()
            bridge.handle(self.st, m)
            self.assertEqual(self.sent[0]["error"]["code"], -32600, m)
        self.sent.clear()
        bridge.handle(self.st, {"jsonrpc": "2.0", "id": 4, "result": {}})
        self.assertEqual(self.sent, [])

    def test_descriptions_do_not_claim_codex_read_confinement(self):
        for t in bridge.TOOLS["codex"][:2]:
            self.assertIn("Reads are NOT limited", t["inputSchema"]["properties"]["cwd"]["description"])


class Setup(Temp):
    CFG = 'model = "m"\r\n[mcp_servers.other.env]\r\nSERVICE_TOKEN = "SECRET123"\r\n'

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "codex"
        self.home.mkdir()
        self.cfg = self.home / "config.toml"
        self.cfg.write_bytes(self.CFG.encode())
        (self.home / "AGENTS.md").write_text("PRIVATE-NOTE")
        for m in (mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}),
                  mock.patch.object(core, "find_codex", lambda: "codex"),
                  mock.patch.object(core, "find_claude", lambda: "claude")):
            m.start()
            self.addCleanup(m.stop)
        os.environ.pop(core.NEST_ENV, None)

    def run_cmd(self, *a):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = friends.main(list(a))
        return rc, out.getvalue()

    def snapshot(self):
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*")
                if p.is_file() and ".bak-friends-" not in p.name}

    def test_preview_never_shows_user_content(self):
        before = self.snapshot()
        for _ in range(2):                                    # first install, then replacing an edited block
            _, out = self.run_cmd("setup-codex", "--dry-run")
            self.assertIn("[mcp_servers.friends_claude]", out)
            self.assertNotIn("SECRET", out)
            self.assertNotIn("PRIVATE", out)
            if before is not None:
                self.assertEqual(self.snapshot(), before)
                before = None
                self.run_cmd("setup-codex")
                s = self.cfg.read_bytes().decode().replace(friends.END, 'X = "SECRET456"\n' + friends.END)
                self.cfg.write_bytes(s.encode())

    def test_install_remove_cycle(self):
        before = self.snapshot()
        for _ in range(2):
            self.assertEqual(self.run_cmd("setup-codex")[0], 0)
            self.assertTrue(self.cfg.read_bytes().startswith(self.CFG.encode()))      # CRLF kept
            self.assertIn("friends_claude", tomllib.loads(self.cfg.read_text())["mcp_servers"])
            self.assertIn("nothing was changed", self.run_cmd("setup-codex")[1])
            cache = friends.stable() / "__pycache__"
            cache.mkdir()
            (cache / "core.cpython-313.pyc").write_bytes(b"x")
            self.assertEqual(self.run_cmd("remove-codex")[0], 0)
            self.assertFalse(friends.stable().exists())
        self.assertEqual({k: v.strip() for k, v in self.snapshot().items()},
                         {k: v.strip() for k, v in before.items()})

    def test_foreign_files_survive_and_reinstall_works(self):
        self.run_cmd("setup-codex")
        (friends.stable() / "notes.txt").write_text("mine")
        self.run_cmd("remove-codex")
        self.assertTrue((friends.stable() / "notes.txt").exists())
        self.assertEqual(self.run_cmd("setup-codex")[0], 0)

    def test_foreign_folder_refused(self):
        friends.stable().mkdir()
        friends.manifest_path().write_text("{}")
        with self.assertRaises(SystemExit):
            self.run_cmd("setup-codex")

    def test_non_bmp_path_gives_valid_toml(self):
        p = "C:\\x\U0001f600\\y"
        self.assertEqual(tomllib.loads("a = " + friends._toml_str(p))["a"], p)

    def test_failure_rolls_everything_back(self):
        before, real = self.snapshot(), friends._atomic_write

        def flaky(p, data):
            if p.name == "AGENTS.md" and b"friends" in bytes(data):
                raise OSError("disk full")
            real(p, data)
        with mock.patch.object(friends, "_atomic_write", flaky), self.assertRaises(OSError):
            self.run_cmd("setup-codex")
        self.assertEqual(self.snapshot(), before)

    def test_symlinked_config_stays_a_link(self):
        target = self.tmp / "dotfiles.toml"
        self.cfg.replace(target)
        try:
            self.cfg.symlink_to(target)
        except OSError:
            self.skipTest("symlinks not permitted here")
        self.run_cmd("setup-codex")
        self.assertTrue(self.cfg.is_symlink())
        self.assertIn("friends_claude", target.read_text())

    def test_nested_guard_covers_every_command(self):
        with mock.patch.dict(os.environ, {core.NEST_ENV: "1"}):
            for a in (["doctor", "--live"], ["setup-codex"], ["remove-codex"], ["review"]):
                with self.assertRaises(SystemExit):
                    self.run_cmd(*a)

    def test_review_focus_dash_reads_stdin(self):
        seen = {}
        with mock.patch.object(core, "run_codex_review", lambda cwd, **k: seen.update(k) or core.Result(True, "ok")), \
             mock.patch.object(sys, "stdin", io.StringIO("security")):
            self.run_cmd("review", "-", "-C", str(self.tmp))
        self.assertEqual(seen["prompt"], "security")


if __name__ == "__main__":
    unittest.main()
