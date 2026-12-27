import io
import json
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from herdr_review import RUNNER_PATH, sensor

PAYLOAD = {"agent_state": "tool_use", "tool_confirmation_pending": True, "task_count": 2, "pending_input_count": 1,
           "subagents": [{"status": "running"}, {"status": "done"}],
           "context_window": {"context_window_size": 1000000, "used_percentage": 5},
           "email": "someone@example.com", "plan_tier": "Pro", "quota": {"gemini-5h": {"remaining_fraction": 0.1}}}
IDLE = {"agent_state": "idle", "confirm": False, "tasks": 0, "pending_input": 0, "subagents": 0, "context_window": 0}


class SensorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "agy" / "hr-rv.state.json"

    def run_sensor(self, payload, *extra, **kw):
        out = io.StringIO()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        code = sensor.main([str(self.state), *extra], stdin=io.StringIO(text), stdout=out, **kw)
        return code, out.getvalue()

    def stored(self) -> dict:
        return json.loads(self.state.read_text())

    def test_only_the_state_fields_are_stored(self):
        self.assertEqual(self.run_sensor(PAYLOAD), (0, ""))
        data = self.stored()
        self.assertEqual(
            set(data),
            {
                "agent_state", "confirm", "tasks", "pending_input", "subagents",
                "context_window", "at", "seq", "last_work_seq",
            },
        )
        self.assertEqual(data["last_work_seq"], data["seq"])
        self.assertEqual(
            {k: data[k] for k in IDLE},
            {"agent_state": "tool_use", "confirm": True, "tasks": 2, "pending_input": 1, "subagents": 1,
             "context_window": 1000000},
        )
        raw = self.state.read_text()
        for excluded in ("used_percentage", "someone@example.com", "plan_tier", "quota"):
            self.assertNotIn(excluded, raw)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)

    def test_absent_and_odd_fields_count_as_nothing(self):
        self.run_sensor({"agent_state": 5, "tool_confirmation_pending": "yes", "task_count": "3",
                         "pending_input_count": -1, "subagents": {"status": "running"}})
        data = self.stored()
        self.assertEqual([data[k] for k in IDLE], [None, False, 0, 0, 0, 0])

        for bad_cw in ({"context_window_size": -5}, {"context_window_size": True}, "bad"):
            with self.subTest(context_window=bad_cw):
                self.state.unlink(missing_ok=True)
                self.run_sensor({"agent_state": "idle", "context_window": bad_cw})
                self.assertEqual(self.stored()["context_window"], 0)

    def test_input_that_is_not_a_json_object_changes_nothing(self):
        self.run_sensor(PAYLOAD)
        before = self.state.read_text()
        for junk in ("", "not json", "[1, 2]", '"s"'):
            self.assertEqual(self.run_sensor(junk)[0], 0)
        self.assertEqual(self.state.read_text(), before)

    def test_an_older_run_never_overwrites_a_newer_state(self):
        sensor.write_state(self.state, IDLE, seq=200)
        sensor.write_state(self.state, {**IDLE, "agent_state": "working"}, seq=100)
        data = self.stored()
        self.assertEqual(data["agent_state"], "idle")
        self.assertEqual(data["seq"], 200)
        self.assertEqual(data["last_work_seq"], 100)

    def test_last_work_seq_is_recorded_carried_and_preserved_out_of_order(self):
        # Startup and idle writes do not record last_work_seq.
        sensor.write_state(self.state, {**IDLE, "agent_state": "initializing"}, seq=10)
        self.assertNotIn("last_work_seq", self.stored())
        sensor.write_state(self.state, {**IDLE, "context_window": 1000000}, seq=20)
        self.assertNotIn("last_work_seq", self.stored())

        # Active work records last_work_seq and subsequent idle carries it forward.
        sensor.write_state(self.state, {**IDLE, "agent_state": "thinking", "context_window": 1000000}, seq=30)
        self.assertEqual(self.stored()["last_work_seq"], 30)
        sensor.write_state(self.state, {**IDLE, "context_window": 1000000}, seq=40)
        data = self.stored()
        self.assertEqual((data["agent_state"], data["seq"], data["last_work_seq"]), ("idle", 40, 30))

        # Out-of-order late working snapshot updates last_work_seq without reverting newer idle state.
        sensor.write_state(self.state, {**IDLE, "context_window": 1000000}, seq=60)
        sensor.write_state(self.state, {**IDLE, "agent_state": "streaming", "context_window": 1000000}, seq=50)
        data = self.stored()
        self.assertEqual((data["agent_state"], data["seq"], data["last_work_seq"]), ("idle", 60, 50))

        # An even older working snapshot never lowers last_work_seq.
        sensor.write_state(self.state, {**IDLE, "agent_state": "working", "context_window": 1000000}, seq=35)
        self.assertEqual(self.stored()["last_work_seq"], 50)

        # Legacy working file without last_work_seq still carries its seq forward on the next idle write.
        self.state.write_text(json.dumps({**IDLE, "agent_state": "working", "seq": 70}))
        sensor.write_state(self.state, {**IDLE, "context_window": 1000000}, seq=80)
        data = self.stored()
        self.assertEqual((data["agent_state"], data["seq"], data["last_work_seq"]), ("idle", 80, 70))

    def test_the_chained_status_line_gets_the_payload_and_only_its_first_line_shows(self):
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "cat")[1], json.dumps(PAYLOAD) + "\n")
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "cat >/dev/null; echo; echo first; echo second")[1], "first\n")

    def test_a_chain_that_hangs_or_fails_prints_nothing_and_the_state_is_written(self):
        start = time.monotonic()
        # `; true` keeps sleep a child of the shell, holding the pipe after the shell is gone
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "sleep 30; true", chain_timeout=0.2), (0, ""))
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "echo x; exit 3"), (0, ""))
        self.assertEqual(self.run_sensor(PAYLOAD, "--chain", "printf '\\377\\n'")[0], 0)
        self.assertTrue(self.stored()["confirm"])

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "orders runs by the kernel's start time")
    def test_a_run_slow_to_start_does_not_overwrite_a_later_one(self):
        # agy starts a run, then another 50 ms later; the first reaches its code last: the second's state stands.
        slow = subprocess.Popen(["sh", "-c", f'sleep 0.4; exec "{RUNNER_PATH}" sensor "{self.state}"'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        time.sleep(0.05)
        subprocess.run([str(RUNNER_PATH), "sensor", str(self.state)], input=b'{"agent_state": "idle"}', check=True)
        slow.communicate(b'{"agent_state": "working"}', timeout=30)
        self.assertEqual(self.stored()["agent_state"], "idle")

    def test_bytes_that_are_not_utf8_on_stdin_still_write_the_state(self):
        # the locale's encoding, strict, would lose the whole payload over one byte
        payload = json.dumps(PAYLOAD).encode("utf-8").replace(b"Pro", b"Pr\xff")
        stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
        self.assertEqual(sensor.main([str(self.state)], stdin=stdin, stdout=io.StringIO()), 0)
        self.assertTrue(self.state.is_file())
        self.assertEqual(self.stored()["tasks"], 2)

    def test_a_non_ascii_chained_line_reaches_an_ascii_stdout(self):
        out = io.BytesIO()
        stdout = io.TextIOWrapper(out, encoding="ascii")          # a locale that cannot encode the line
        code = sensor.main([str(self.state), "--chain", "cat >/dev/null; printf 'caf\\303\\251 \\342\\234\\223\\n'"],
                           stdin=io.StringIO(json.dumps(PAYLOAD)), stdout=stdout)
        self.assertEqual((code, out.getvalue().decode("utf-8")), (0, "café ✓\n"))

    def test_a_removed_run_directory_is_not_made_again(self):
        self.state = Path(self.tmp.name) / "gone-run" / "agy" / "x.state.json"
        self.assertEqual(self.run_sensor(PAYLOAD)[0], 0)
        self.assertFalse(self.state.parent.parent.exists())


if __name__ == "__main__":
    unittest.main()
