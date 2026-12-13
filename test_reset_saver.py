import unittest
from datetime import datetime, timezone

import reset_saver as saver

NOW = 2_000_000_000
SOON = NOW + 120
LATER = NOW + 86400


def credit(key="first", expiry=SOON, **fields):
    return (
        dict(
            id=key,
            expiresAt=expiry,
            status="available",
            resetType="codexRateLimits",
        )
        | fields
    )


def report(used, *rows, secondary=None):
    main = {
        "limitId": "codex",
        "primary": {"usedPercent": used, "resetsAt": LATER},
        "secondary": secondary,
    }
    return {
        "rateLimits": main,
        "rateLimitsByLimitId": {"codex": main},
        "rateLimitResetCredits": {"availableCount": len(rows), "credits": list(rows)},
    }


class CodexTests(unittest.TestCase):
    def pick(self, data):
        return saver.codex_plan(data, NOW).due(NOW)

    def test_last_hour_ignores_usage(self):
        for used in [0, 1, 20, 21, 99, 100, None]:
            self.assertEqual(self.pick(report(used, credit())).key, "first")

    def test_main_windows_only(self):
        data = report(99, credit(expiry=LATER))
        data["rateLimitsByLimitId"]["image"] = {"primary": {"usedPercent": 100}}
        data["rateLimits"]["primary"]["resetsAt"] = SOON
        self.assertIsNone(self.pick(data))
        data["rateLimits"]["secondary"] = {"usedPercent": 100, "resetsAt": LATER}
        self.assertEqual(self.pick(data).key, "first")
        data["rateLimits"]["secondary"]["resetsAt"] = NOW
        self.assertIsNone(self.pick(data))

    def test_earliest_eligible_credit_wins(self):
        data = report(
            100,
            credit("permanent", None),
            credit("late", LATER),
            credit("expired", NOW),
            credit("busy", NOW + 10, status="redeeming"),
            credit("other", NOW + 30, resetType="unknown"),
            credit("early", SOON),
        )
        self.assertEqual(self.pick(data).key, "early")

    def test_missing_details_never_spend(self):
        for credits in [
            None,
            {},
            {"availableCount": 2, "credits": None},
            {"availableCount": 0, "credits": [credit()]},
            {"availableCount": 1, "credits": [credit("")]},
        ]:
            data = report(100)
            data["rateLimitResetCredits"] = credits
            self.assertIsNone(self.pick(data))

    def test_one_window_and_no_deadline(self):
        self.assertIsNone(self.pick(report(99, credit(expiry=None))))
        self.assertEqual(self.pick(report(100, credit(expiry=None))).key, "first")

    def test_deadline_boundary(self):
        data = report(65, credit(expiry=NOW + 3600))
        plan = saver.codex_plan(data, NOW)
        self.assertIsNone(plan.due(NOW - 1))
        self.assertEqual(plan.due(NOW).key, "first")
        self.assertIsNone(plan.due(NOW + 3600))


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def claude_data(used=75, expires=SOON, clears=None, **updates):
    grant = {
        "id": "grant-1",
        "resets_left": 1,
        "ends_at": iso(expires),
        "clears": ["seven_day"] if clears is None else clears,
        "usable_now": True,
        "paused": False,
    } | updates
    return {
        "five_hour": {"utilization": 0, "resets_at": None},
        "seven_day": {"utilization": used, "resets_at": iso(LATER)},
        "cedar_ember": {"eligible": True, "grants": [grant]},
    }


class ClaudeTests(unittest.TestCase):
    def test_covered_windows_and_deadlines(self):
        cases = [
            (claude_data(0, NOW + 3600), "weekly"),
            (claude_data(99, NOW + 3601), None),
            (claude_data(100, LATER), "weekly"),
            (claude_data(100, LATER, ["five_hour"]), None),
            (claude_data(100, LATER, ["five_hour", "seven_day"]), "full"),
            (claude_data(100, NOW), None),
            (claude_data(100, resets_left=0), None),
            (claude_data(100, clears=["unrecognized"]), None),
        ]
        for data, expected in cases:
            with self.subTest(expected=expected):
                offer = saver.claude_plan(data, NOW).due(NOW)
                self.assertEqual(offer.kind if offer else None, expected)

    def test_unavailable_grant_is_not_an_action(self):
        for change in [{"paused": True}, {"usable_now": False}]:
            plan = saver.claude_plan(claude_data(**change), NOW)
            self.assertIsNone(plan.due(NOW))
            self.assertTrue(plan.note)

    def test_hidden_credit_is_not_an_expiring_credit(self):
        data = claude_data()
        data["cedar_ember"] = None
        data["seven_day"]["resets_at"] = iso(SOON)
        plan = saver.claude_plan(data, NOW)
        self.assertIsNone(plan.due(NOW))
        self.assertTrue(plan.note)

    def test_expired_usage_snapshot_cannot_trigger(self):
        data = claude_data(100, LATER)
        data["seven_day"]["resets_at"] = iso(NOW - 1)
        self.assertIsNone(saver.claude_plan(data, NOW).due(NOW))


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.offer = saver.Offer("test", "weekly", SOON)
        deadline = datetime.fromtimestamp(SOON).strftime("%b %-d, %-I:%M%p").lower()
        self.dialog = f"""Claude Code v2.1.336
❯ /limit-reset weekly
Use a weekly reset?
Refills your weekly, Opus and Sonnet limits now · your weekly reset day stays May 4, 1:02am
1 weekly reset left · use by {deadline}
❯ Yes, use my weekly reset
  No, keep it
Enter to confirm · Esc to cancel"""

    def test_only_matching_confirmation(self):
        self.assertTrue(saver.matches_dialog(self.dialog, self.offer))
        for other in [
            "❯ Yes, I trust this folder",
            self.dialog.replace("weekly", "full"),
            self.dialog.replace("❯ Yes", "Yes"),
            self.dialog.replace("1 weekly", "0 weekly"),
            self.dialog.replace("weekly, Opus and Sonnet limits", "5-hour limit"),
            self.dialog + "\nBuy a reset",
            self.dialog.replace("Refills", "Buys"),
        ]:
            self.assertFalse(saver.matches_dialog(other, self.offer), other)

    def test_different_deadline(self):
        changed = saver.Offer("test", "weekly", LATER)
        self.assertFalse(saver.matches_dialog(self.dialog, changed))

    def test_wrapped_fable(self):
        offer = saver.Offer("test", "fable", SOON)
        dialog = (
            self.dialog.replace("weekly reset?", "Fable reset?")
            .replace(
                "weekly, Opus and Sonnet limits now",
                "Fable limit now · returns what Fable used to your weekly limit",
            )
            .replace("May 4, 1", "May 4,\n  1")
            .replace("weekly reset left", "Fable reset left")
            .replace("my weekly", "my Fable")
            .replace("/limit-reset weekly", "/limit-reset fable")
        )
        self.assertTrue(saver.matches_dialog(dialog, offer))


class ExhaustionTests(unittest.TestCase):
    def test_overage_is_exhausted(self):
        for used in (100.1, 104):
            self.assertIsNotNone(saver.claude_plan(claude_data(used, LATER), NOW).due(NOW))
            self.assertIsNotNone(saver.codex_plan(report(used, credit(expiry=LATER)), NOW).due(NOW))
        for invalid in (True, -2, "100", float("nan"), float("inf")):
            self.assertIsNone(saver.claude_plan(claude_data(invalid, LATER), NOW).due(NOW))

    def test_fable_can_restore_five_hours_and_spent_weekly_usage(self):
        for session, week, model, due in [
            (100, 42, 0, True),
            (0, 100, 0, False),
            (0, 100, 16, True),
            (0, 100, None, False),
            (0, 55, 100, True),
            (95, 99, 99, False),
        ]:
            with self.subTest(session=session, week=week, model=model):
                data = claude_data(
                    week,
                    LATER,
                    ["five_hour", "seven_day_overage_included"],
                    gives_back_weekly=True,
                    label="Fable reset",
                )
                data["five_hour"]["utilization"] = session
                data["model_scoped"] = [{"display_name": "Fable", "utilization": model}]
                self.assertEqual(bool(saver.claude_plan(data, NOW).due(NOW)), due)
