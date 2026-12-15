import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from herdr_review.herdr import Herdr, HerdrResult
from tests.unit.fakeherdr import FakeHerdr


def completed(rc=0, out="", err=""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr=err)


class HerdrClientTest(unittest.TestCase):
    def setUp(self):
        self.lines = []
        self.client = Herdr(binary="herdr-fake", log=self.lines.append, mask_values=["s3cret"])

    def test_success_json_on_stdout(self):
        payload = {"id": "cli:tab:create", "result": {"type": "tab_created", "tab": {"tab_id": "w1:t2"}, "root_pane": {"pane_id": "w1:p5"}}}
        with mock.patch("subprocess.run", return_value=completed(0, json.dumps(payload))) as run:
            r = self.client.tab_create("w1", "/repo", "rv-hr1: orch", {"HERDR_REVIEW_RUN": "/run", "TOKEN": "s3cret"})
        self.assertTrue(r.ok)
        self.assertEqual(r.result["tab"]["tab_id"], "w1:t2")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["herdr-fake", "tab", "create"])
        self.assertIn("--no-focus", argv)
        self.assertIn("--env", argv)
        self.assertIn("TOKEN=s3cret", argv)
        self.assertTrue(any("herdr tab create" in l and "TOKEN=***" in l and "s3cret" not in l for l in self.lines))

    def test_error_json_on_stderr(self):
        err = json.dumps({"error": {"code": "agent_not_found", "message": "agent target x not found"}, "id": "cli:agent:get"})
        with mock.patch("subprocess.run", return_value=completed(1, "", err)):
            r = self.client.agent_get("x")
        self.assertFalse(r.ok)
        self.assertEqual(r.error_code, "agent_not_found")
        self.assertIn("not found", r.message)

    def test_error_json_on_stdout_is_also_understood(self):
        err = json.dumps({"error": {"code": "agent_not_ready", "message": "blocked during startup"}})
        with mock.patch("subprocess.run", return_value=completed(1, err, "")):
            r = self.client.agent_start("hr1-codex", "codex", "w1:p3", ["-m", "gpt-5.5"])
        self.assertEqual(r.error_code, "agent_not_ready")

    def test_agent_start_passes_args_after_double_dash(self):
        with mock.patch("subprocess.run", return_value=completed(0, json.dumps({"result": {"type": "agent_started"}}))) as run:
            self.client.agent_start("hr1-codex", "codex", "w1:p3", ["-m", "gpt-5.5"], timeout_ms=1000)
            argv = run.call_args.args[0]
        self.assertEqual(argv, ["herdr-fake", "agent", "start", "hr1-codex", "--kind", "codex", "--pane", "w1:p3", "--timeout", "1000", "--", "-m", "gpt-5.5"])
        with mock.patch("subprocess.run", return_value=completed(0, json.dumps({"result": {}}))) as run:
            self.client.agent_start("hr1-x", "claude", "w1:p3", [])
            self.assertNotIn("--", run.call_args.args[0])

    def test_agent_prompt_flags(self):
        with mock.patch("subprocess.run", return_value=completed(0, json.dumps({"result": {"agent": {"agent_status": "working"}}}))) as run:
            r = self.client.agent_prompt("hr1-codex", "Read /x and follow it exactly.", until="working", timeout_ms=30000)
            argv = run.call_args.args[0]
        self.assertTrue(r.ok)
        self.assertEqual(argv, ["herdr-fake", "agent", "prompt", "hr1-codex", "Read /x and follow it exactly.", "--wait", "--until", "working", "--timeout", "30000"])
        self.assertGreaterEqual(run.call_args.kwargs["timeout"], 30)

    def test_text_output_commands(self):
        with mock.patch("subprocess.run", return_value=completed(0, "line1\nline2\n")):
            self.assertEqual(self.client.agent_read("hr1-codex", "visible", 10), "line1\nline2\n")
            self.assertEqual(self.client.pane_read("w1:p3"), "line1\nline2\n")
        err = json.dumps({"error": {"code": "agent_not_found", "message": "gone"}})
        with mock.patch("subprocess.run", return_value=completed(1, "", err)):
            self.assertIsNone(self.client.agent_read("hr1-codex"))

    def test_tab_get_parses_the_tab_and_the_missing_tab(self):
        found = '{"id":"cli:tab:get","result":{"tab":{"agent_status":"working","focused":true,"label":"1","number":4,"pane_count":1,"tab_id":"w1:t4","workspace_id":"w1"},"type":"tab_info"}}'
        with mock.patch("subprocess.run", return_value=completed(0, found)) as run:
            r = self.client.tab_get("w1:t4")
        self.assertEqual(run.call_args.args[0], ["herdr-fake", "tab", "get", "w1:t4"])
        self.assertTrue(r.ok)
        self.assertEqual((r.result["tab"]["tab_id"], r.result["tab"]["label"]), ("w1:t4", "1"))
        missing = '{"error":{"code":"tab_not_found","message":"tab w9:t99 not found"},"id":"cli:tab:get"}'
        with mock.patch("subprocess.run", return_value=completed(1, "", missing)):
            r = self.client.tab_get("w9:t99")
        self.assertEqual((r.ok, r.error_code), (False, "tab_not_found"))

    def test_tab_list_and_pane_get(self):
        tabs_json = '{"id":"cli:tab:list","result":{"tabs":[{"tab_id":"w1:t2","label":"dl: demo","workspace_id":"w1"}],"type":"tab_list"}}'
        with mock.patch("subprocess.run", return_value=completed(0, tabs_json)) as run:
            r = self.client.tab_list()
        self.assertEqual(run.call_args.args[0], ["herdr-fake", "tab", "list"])
        self.assertEqual(run.call_args.kwargs.get("timeout"), 30)
        self.assertTrue(r.ok)
        self.assertEqual(r.result["tabs"][0]["label"], "dl: demo")

        pane_json = '{"id":"cli:pane:get","result":{"pane":{"pane_id":"w1:p2","tab_id":"w1:t2","terminal_id":"term_abc123"},"type":"pane_info"}}'
        with mock.patch("subprocess.run", return_value=completed(0, pane_json)) as run:
            r = self.client.pane_get("w1:p2")
        self.assertEqual(run.call_args.args[0], ["herdr-fake", "pane", "get", "w1:p2"])
        self.assertEqual(run.call_args.kwargs.get("timeout"), 30)
        self.assertTrue(r.ok)
        self.assertEqual(r.result["pane"]["terminal_id"], "term_abc123")

        missing = '{"error":{"code":"pane_not_found","message":"pane w9:p9 not found"},"id":"cli:pane:get"}'
        with mock.patch("subprocess.run", return_value=completed(1, "", missing)):
            r = self.client.pane_get("w9:p9")
        self.assertEqual((r.ok, r.error_code), (False, "pane_not_found"))

    def test_status_ok_reads_running_line(self):
        with mock.patch("subprocess.run", return_value=completed(0, "status: running\nversion: 0.9.0\n")):
            self.assertTrue(self.client.status_ok())
        with mock.patch("subprocess.run", return_value=completed(1, "", "no server")):
            self.assertFalse(self.client.status_ok())

    def test_missing_binary_and_timeout(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            r = self.client.run("status")
        self.assertEqual(r.error_code, "herdr_not_found")
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="herdr", timeout=1)):
            r = self.client.run("agent", "wait", "x")
        self.assertEqual(r.error_code, "timeout")

    def test_run_decodes_herdr_output_with_replace(self):
        with mock.patch("subprocess.run", return_value=completed(0, json.dumps({"result": {}}))) as run:
            self.client.run("status", "server")
        self.assertEqual(run.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(run.call_args.kwargs.get("errors"), "replace")

    def test_env_binary_override(self):
        with mock.patch.dict("os.environ", {"HERDR_BIN": "/opt/fake/herdr"}):
            self.assertEqual(Herdr().binary, "/opt/fake/herdr")

    def test_notification_and_misc_helpers(self):
        ok = json.dumps({"result": {"type": "ok"}})
        with mock.patch("subprocess.run", return_value=completed(0, ok)) as run:
            self.client.notification_show("t", body="b", sound="request")
            self.assertEqual(run.call_args.args[0], ["herdr-fake", "notification", "show", "t", "--body", "b", "--sound", "request"])
            self.client.tab_rename("w1:t2", "rv-hr1: codex ✓")
            self.assertEqual(run.call_args.args[0], ["herdr-fake", "tab", "rename", "w1:t2", "rv-hr1: codex ✓"])
            self.client.pane_split("w1:p1", "right", 0.35, "/repo", {"A": "1"})
            self.assertEqual(run.call_args.args[0], ["herdr-fake", "pane", "split", "--pane", "w1:p1", "--direction", "right", "--ratio", "0.35", "--cwd", "/repo", "--env", "A=1", "--no-focus"])
            self.client.agent_send_keys("hr1-codex", "down", "enter")
            self.assertEqual(run.call_args.args[0], ["herdr-fake", "agent", "send-keys", "hr1-codex", "down", "enter"])
            self.client.tab_close("w1:t2")
            self.client.pane_close("w1:p9")
            self.client.tab_focus("w1:t2")
            self.assertEqual(run.call_args.args[0], ["herdr-fake", "tab", "focus", "w1:t2"])
            self.client.agent_wait("hr1-codex", until="idle", timeout_ms=30000)
            self.assertEqual(run.call_args.args[0], ["herdr-fake", "agent", "wait", "hr1-codex", "--until", "idle", "--timeout", "30000"])


class FakeHerdrTest(unittest.TestCase):
    def test_tab_create_tab_list_pane_get_and_close(self):
        fake = FakeHerdr()
        r1 = fake.tab_create("w1", "/repo", "dl: demo", {})
        r2 = fake.tab_create("w1", "/repo", "rv: auth", {})
        self.assertTrue(r1.ok and r2.ok)
        t1, p1, tid1 = r1.result["tab"]["tab_id"], r1.result["root_pane"]["pane_id"], r1.result["root_pane"]["terminal_id"]
        t2, p2, tid2 = r2.result["tab"]["tab_id"], r2.result["root_pane"]["pane_id"], r2.result["root_pane"]["terminal_id"]
        self.assertTrue(tid1.startswith("term_fake_"))
        self.assertNotEqual(tid1, tid2)
        self.assertEqual(fake.pane_terminals[p1], tid1)
        self.assertEqual(fake.pane_tabs[p1], t1)

        split = fake.pane_split(p1, "right", 0.5, "/repo", {})
        p1_split = split.result["pane"]["pane_id"]
        self.assertEqual(fake.pane_tabs[p1_split], t1)
        self.assertIn(p1_split, fake.pane_terminals)

        listed = fake.tab_list()
        self.assertTrue(listed.ok)
        self.assertEqual(listed.result["type"], "tab_list")
        self.assertEqual(
            listed.result["tabs"],
            [
                {"tab_id": t1, "label": "dl: demo", "workspace_id": "w1"},
                {"tab_id": t2, "label": "rv: auth", "workspace_id": "w1"},
            ],
        )

        pg = fake.pane_get(p1)
        self.assertTrue(pg.ok)
        self.assertEqual(pg.result, {"type": "pane_info", "pane": {"pane_id": p1, "tab_id": t1, "terminal_id": tid1}})

        fake.tab_list_error = ("timeout", "herdr call timed out")
        err_list = fake.tab_list()
        self.assertEqual((err_list.ok, err_list.error_code, err_list.message), (False, "timeout", "herdr call timed out"))
        fake.tab_list_error = None

        fake.pane_get_errors[p1] = ("server_error", "boom")
        err_pg = fake.pane_get(p1)
        self.assertEqual((err_pg.ok, err_pg.error_code, err_pg.message), (False, "server_error", "boom"))
        fake.pane_get_errors.clear()

        self.assertTrue(fake.tab_close(t1).ok)
        self.assertEqual((fake.pane_get(p1).ok, fake.pane_get(p1).error_code), (False, "pane_not_found"))
        self.assertEqual((fake.pane_get(p1_split).ok, fake.pane_get(p1_split).error_code), (False, "pane_not_found"))
        self.assertNotIn(p1, fake.pane_tabs)
        self.assertNotIn(p1_split, fake.pane_tabs)
        self.assertTrue(fake.pane_get(p2).ok)
        self.assertEqual([t["tab_id"] for t in fake.tab_list().result["tabs"]], [t2])

        self.assertTrue(fake.pane_close(p2).ok)
        self.assertEqual((fake.pane_get(p2).ok, fake.pane_get(p2).error_code), (False, "pane_not_found"))


class FakeHerdrScriptTest(unittest.TestCase):
    FAKE_BIN = str(Path(__file__).resolve().parents[1] / "fake-herdr" / "herdr")

    def test_tab_list_pane_get_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            scenario_path = Path(tmp) / "scenario.json"
            scenario_path.write_text("{}", encoding="utf-8")
            env = {
                "FAKE_HERDR_STATE": str(state_path),
                "FAKE_HERDR_SCENARIO": str(scenario_path),
                "FAKE_HERDR_LOG": "",
            }
            with mock.patch.dict(os.environ, env):
                client = Herdr(binary=self.FAKE_BIN)
                r1 = client.tab_create("w1", "/repo", "dl: demo", {})
                r2 = client.tab_create("w1", "/repo", "rv: auth", {})
                self.assertTrue(r1.ok and r2.ok)
                t1, p1, tid1 = r1.result["tab"]["tab_id"], r1.result["root_pane"]["pane_id"], r1.result["root_pane"]["terminal_id"]
                t2, p2, tid2 = r2.result["tab"]["tab_id"], r2.result["root_pane"]["pane_id"], r2.result["root_pane"]["terminal_id"]
                self.assertTrue(tid1.startswith("term_fake_"))
                self.assertNotEqual(tid1, tid2)

                split = client.pane_split(p1, "right", 0.5, "/repo", {})
                self.assertTrue(split.ok)
                p1_split = split.result["pane"]["pane_id"]
                tid1_split = split.result["pane"]["terminal_id"]
                pg_split = client.pane_get(p1_split)
                self.assertTrue(pg_split.ok)
                self.assertEqual(pg_split.result["pane"], {"pane_id": p1_split, "tab_id": t1, "terminal_id": tid1_split})

                listed = client.tab_list()
                self.assertTrue(listed.ok)
                self.assertEqual(
                    listed.result["tabs"],
                    [
                        {"tab_id": t1, "label": "dl: demo", "workspace_id": "w1"},
                        {"tab_id": t2, "label": "rv: auth", "workspace_id": "w1"},
                    ],
                )

                pg = client.pane_get(p1)
                self.assertTrue(pg.ok)
                self.assertEqual(pg.result["pane"], {"pane_id": p1, "tab_id": t1, "terminal_id": tid1})

                # Scenario overrides for labels (in tab list) and terminals (in pane get)
                scenario_path.write_text(
                    json.dumps({"labels": {t1: "renamed-elsewhere"}, "terminals": {p1: "term_reused"}}),
                    encoding="utf-8",
                )
                listed_override = client.tab_list()
                self.assertTrue(listed_override.ok)
                labels_by_id = {t["tab_id"]: t["label"] for t in listed_override.result["tabs"]}
                self.assertEqual(labels_by_id[t1], "renamed-elsewhere")
                self.assertEqual(labels_by_id[t2], "rv: auth")

                pg_override = client.pane_get(p1)
                self.assertTrue(pg_override.ok)
                self.assertEqual(pg_override.result["pane"]["terminal_id"], "term_reused")

                # Missing pane
                missing = client.pane_get("w9:p9")
                self.assertEqual((missing.ok, missing.error_code), (False, "pane_not_found"))

                # Closing tab removes its root and split panes from terminals/pane_tabs
                self.assertTrue(client.tab_close(t1).ok)
                self.assertEqual((client.pane_get(p1).ok, client.pane_get(p1).error_code), (False, "pane_not_found"))
                self.assertEqual((client.pane_get(p1_split).ok, client.pane_get(p1_split).error_code), (False, "pane_not_found"))
                self.assertEqual([t["tab_id"] for t in client.tab_list().result["tabs"]], [t2])
                self.assertEqual(client.pane_get(p2).result["pane"]["terminal_id"], tid2)

                # Closing a pane individually removes it from pane_get
                self.assertTrue(client.pane_close(p2).ok)
                self.assertEqual((client.pane_get(p2).ok, client.pane_get(p2).error_code), (False, "pane_not_found"))


if __name__ == "__main__":
    unittest.main()
