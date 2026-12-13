import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_reset_saver import claude_data, credit, report

SCRIPT = Path(__file__).with_name("reset_saver.py").resolve()
CODEX = r"""
import json, sys
from pathlib import Path
for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    with open("calls", "a") as log:
        print(line.strip(), file=log)
    if method == "initialized":
        continue
    assert method in ("initialize", "account/rateLimits/read", "account/rateLimitResetCredit/consume")
    result = {}
    if method.endswith("/read"):
        result = json.loads(Path("codex.json").read_text())
    if method.endswith("/consume"):
        outcome = Path("outcome").read_text()
        if outcome == "disconnect":
            sys.exit(2)
        result = {"outcome": outcome}
    print(json.dumps({"method": "notice", "params": {}}))
    print(json.dumps({"id": req["id"], "result": result}), flush=True)
"""
CLAUDE = r"""
import json, sys, time
from datetime import datetime
from pathlib import Path
data = json.loads(Path("usage").read_text())
if "--print" in sys.argv:
    req = json.loads(sys.stdin.read())
    assert req["request"] == {"subtype":"get_usage","skip_behaviors":True}
    result = {"rate_limits_available": True, "rate_limits": data}
    print(json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": req["request_id"], "response": result,
    }}))
else:
    assert sys.argv[-1] == "/limit-reset weekly"
    dt = datetime.fromisoformat(data["cedar_ember"]["grants"][0]["ends_at"])
    print("Claude Code v2.1.336")
    print("❯ /limit-reset weekly")
    print("Use a weekly reset?")
    print("Refills your weekly, Opus and Sonnet limits now · your weekly reset day stays Jun 1, 2:23pm")
    print("1 weekly reset left · use by",dt.astimezone().strftime("%b %-d, %-I:%M%p").lower())
    print("❯ Yes, use my weekly reset")
    print("  No, keep it")
    print("Enter to confirm · Esc to cancel", flush=True)
    input()
    with open("confirmed", "a") as f:
        print("weekly",file=f)
    print("Weekly limits reset · your weekly reset day stays Jun 1, 2:23pm · no weekly resets left", flush=True)
    time.sleep(10)
"""


class CLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {
            "PATH": str(self.root),
            "HOME": str(self.root),
            "LANG": "en_US.UTF-8",
            "SHELL": "/bin/sh",
        }
        self.fake("codex", CODEX)
        self.fake("claude", CLAUDE)
        for cli in ("notify-send", "osascript"):
            self.fake(cli, 'import sys\nwith open("alerts","a") as f: print(sys.argv[-1], file=f)')
        self.now = int(time.time())
        self.credit = credit("abc", self.now + 3500)
        self.write("outcome", "reset")
        self.write("codex.json", report(0, self.credit))
        self.write("usage", claude_data(0, self.now + 3500))

    def write(self, name, data):
        (self.root / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def fake(self, name, code):
        self.write(name, f"#!{sys.executable}\n" + code)
        (self.root / name).chmod(0o700)

    def invoke(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            check=False,
            env=self.env,
            cwd=self.root,
            timeout=12,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]

    def consumes(self):
        return [c["params"] for c in self.calls() if c["method"].endswith("/consume")]

    def test_default_is_read_only_even_when_both_due(self):
        stdout = self.invoke()
        self.assertEqual(stdout.count("would try"), 2)
        self.assertEqual(self.consumes(), [])
        self.assertFalse((self.root / ".local").exists())
        self.assertFalse((self.root / "alerts").exists())

    def test_redemption_targets_one_credit_then_refreshes(self):
        self.invoke("--apply", "--provider", "codex")
        self.invoke("--apply", "--provider", "codex")
        self.assertEqual(len(self.consumes()), 1)
        self.assertEqual(self.consumes()[0]["creditId"], "abc")
        self.assertTrue(self.consumes()[0]["idempotencyKey"])
        self.assertEqual(
            [c["method"] for c in self.calls()[:5]],
            [
                "initialize",
                "initialized",
                "account/rateLimits/read",
                "account/rateLimitResetCredit/consume",
                "account/rateLimits/read",
            ],
        )

    def test_decline_does_not_consume_or_try_a_second_grant(self):
        self.write("outcome", "nothingToReset")
        self.write("codex.json", report(2, credit("later", self.now + 3550), self.credit))
        self.assertIn("nothingToReset", self.invoke("--apply", "--provider", "codex"))
        self.assertEqual(len(self.consumes()), 1)

    def test_lost_reply_cannot_spend_another_on_stale_full_usage(self):
        self.write("codex.json", report(100, self.credit))
        self.write("outcome", "disconnect")
        self.invoke("--apply", "--provider", "codex", expected=1)
        self.write("outcome", "reset")
        fresh = credit("keep", self.now + 86400)
        self.write("codex.json", report(100, fresh))
        self.invoke("--apply", "--provider", "codex")
        self.assertEqual(len(self.consumes()), 1)
        self.write("codex.json", report(0, fresh))
        self.invoke("--apply", "--provider", "codex")
        self.write("codex.json", report(100, fresh))
        self.invoke("--apply", "--provider", "codex")
        self.assertEqual(len(self.consumes()), 2)

    def test_hidden_deadline_alerts_only_at_exhaustion(self):
        for percent in [10, 100, 100, 10, 100, 10]:
            data = claude_data(percent)
            data["cedar_ember"] = None
            self.write("usage", data)
            self.invoke("--apply", "--provider", "claude")
        alerts = (self.root / "alerts").read_text().splitlines()
        self.assertEqual(len(alerts), 2)
        self.assertTrue(all("Limit reached" in alert for alert in alerts))
        self.assertFalse((self.root / "confirmed").exists())

    def test_private_terminal_with_a_fake_claude(self):
        tmux = shutil.which("tmux")
        if not tmux:
            self.skipTest("requires tmux")
        os.symlink(tmux, self.root / "tmux")
        first = self.invoke("--apply", "--provider", "claude")
        self.assertIn("claude | reset", first)
        self.invoke("--apply", "--provider", "claude")
        self.assertEqual((self.root / "confirmed").read_text(), "weekly\n")
        self.assertFalse((self.root / "alerts").exists())

    def test_schedule_generation_cannot_run_a_check(self):
        for flags in [[], ["--apply"]]:
            plist = plistlib.loads(self.invoke("--launchd", *flags).encode())
            self.assertEqual("--apply" in plist["ProgramArguments"], bool(flags))
            self.assertEqual(len(plist["StartCalendarInterval"]), 12)
            self.assertNotIn("HOME", plist["EnvironmentVariables"])
        self.assertFalse((self.root / "calls").exists())

    def test_idle_checks_skip_clis_but_manual_preview_stays_fresh(self):
        self.write("codex.json", report(5))
        self.invoke("--apply", "--timer", "--provider", "codex")
        self.invoke("--apply", "--timer", "--provider", "codex")
        self.assertEqual(len(self.calls()), 3)
        self.invoke("--provider", "codex")
        self.assertEqual(len(self.calls()), 6)

    def test_count_only_at_exhaustion_uses_an_earned_reset(self):
        data = report(100)
        data["rateLimitResetCredits"] = {"availableCount": 1, "credits": None}
        data["accountId"] = "fixture"
        self.write("codex.json", data)
        self.invoke("--provider", "codex", "--apply")
        self.assertEqual(len(self.consumes()), 1)
        self.assertNotIn("creditId", self.consumes()[0])
        self.assertTrue(self.consumes()[0]["idempotencyKey"])

    def test_missing_notifier_is_reported_without_a_traceback(self):
        for cli in ("notify-send", "osascript"):
            (self.root / cli).unlink()
        self.write("usage", {"cedar_ember": None, "seven_day": {"utilization": 100}})
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--apply", "--provider", "claude"],
            check=False,
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("notification", result.stderr)

    def test_one_cli_failure_does_not_skip_the_other(self):
        self.fake("codex", "raise SystemExit(1)")
        self.write("usage", {"cedar_ember": None, "seven_day": {"utilization": 100}})
        self.invoke("--apply", expected=1)
        self.assertTrue((self.root / "alerts").exists())

    def test_lock_excludes_an_overlapping_run(self):
        import fcntl

        state = self.root / ".local" / "state" / "reset-saver"
        state.mkdir(parents=True)
        with (state / "lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("Another check", self.invoke("--apply"))
        self.assertFalse((self.root / "calls").exists())

    def test_disconnected_codex_retries_only_the_same_id_and_key(self):
        self.write("outcome", "disconnect")
        self.invoke("--apply", "--provider", "codex", expected=1)
        self.write("outcome", "alreadyRedeemed")
        self.invoke("--apply", "--provider", "codex")
        self.invoke("--apply", "--provider", "codex")
        attempts = self.consumes()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])

    def test_unreadable_window_does_not_rearm_a_full_limit(self):
        self.write("codex.json", report(100, self.credit))
        self.invoke("--apply", "--provider", "codex")
        later = credit("second", self.now + 12000)
        self.write("codex.json", report(None, later))
        self.invoke("--apply", "--provider", "codex")
        self.write("codex.json", report(100, later))
        self.invoke("--apply", "--provider", "codex")
        self.assertEqual(len(self.consumes()), 1)

    def test_blocked_claude_grant_waits_for_a_trigger_before_alerting(self):
        self.write("usage", claude_data(25, self.now + 8900, usable_now=False))
        self.invoke("--apply", "--provider", "claude")
        self.assertFalse((self.root / "alerts").exists())
        self.write("usage", claude_data(25, self.now + 3300, usable_now=False))
        self.invoke("--apply", "--provider", "claude")
        self.assertTrue((self.root / "alerts").exists())

    def test_parallel_limits_do_not_block_independent_resets(self):
        from unittest.mock import patch

        import reset_saver as saver

        with patch.object(saver, "STATE", self.root), patch("builtins.print"):
            used = {"seven_day": 100, "five_hour": 100}
            first = saver.Offer("week", "weekly", None)
            second = saver.Offer("session", "5-hour", None)
            attempts = []

            def try_reset(offer):
                attempts.append(offer.kind)
                return "reset"

            saver.process("claude", saver.Plan(used, [first]), try_reset)
            saver.process("claude", saver.Plan(used, [second]), try_reset)
            self.assertEqual(attempts, ["weekly", "5-hour"])
