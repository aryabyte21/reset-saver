#!/usr/bin/env python3
"""Check for expiring free resets. Only --apply can redeem one."""

import argparse
import fcntl
import json
import math
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

INTERVAL = 5 * 60
IDLE_INTERVAL = 3 * INTERVAL
LEAD = 60 * 60
TIMEOUT = 30
STATE = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state") / "reset-saver"
READ = "account/rateLimits/read"
CONSUME = "account/rateLimitResetCredit/consume"
SCOPES = {
    "codex": ("primary", "secondary"),
    "full": ("five_hour", "seven_day"),
    "weekly": ("seven_day",),
    "5-hour": ("five_hour",),
    "fable": ("fable", "five_hour"),
}


@dataclass(frozen=True)
class Offer:
    key: str
    kind: str
    expiry: Optional[float]
    credit_id: Optional[str] = None

    def expiring(self, now):
        return self.expiry is not None and now < self.expiry <= now + LEAD

    def exhausted(self, usage):
        covered = SCOPES[self.kind]
        if self.kind == "fable" and (usage.get("fable") or 0) > 0:
            covered += ("seven_day",)
        return {k for k in covered if usage.get(k) == 100}

    def due(self, usage, now):
        if self.expiry is not None and self.expiry <= now:
            return False
        return self.expiring(now) or bool(self.exhausted(usage))

    @property
    def token(self):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"reset-saver:{self.kind}:{self.key}"))


@dataclass
class Plan:
    usage: dict
    offers: list
    note: str = ""

    def due(self, now):
        ordered = sorted(self.offers, key=lambda o: o.expiry or float("inf"))
        return next((o for o in ordered if o.due(self.usage, now)), None)


def percent(value, refresh, now):
    if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
        return None
    if refresh is not None and refresh <= now:
        return 0
    return min(value, 100)


def codex_plan(data, now):
    buckets = data.get("rateLimitsByLimitId") or {}
    main = buckets.get("codex") or data.get("rateLimits") or {}
    if main.get("limitId") != "codex":
        raise ValueError("No main Codex allowance. Check codex login status.")

    usage = {}
    for name in SCOPES["codex"]:
        window = main.get(name)
        if window:
            usage[name] = percent(window.get("usedPercent"), window.get("resetsAt"), now)

    summary = data.get("rateLimitResetCredits") or {}
    count = summary.get("availableCount")
    offers = []
    if type(count) is int and count > 0:
        for row in summary.get("credits") or []:
            key = row.get("id")
            expiry = row.get("expiresAt")
            if row.get("status") != "available" or row.get("resetType") != "codexRateLimits":
                continue
            if not isinstance(key, str) or not key.strip():
                continue
            if expiry is None or (type(expiry) is int and expiry > now):
                offers.append(Offer(key, "codex", expiry, key))
        if summary.get("credits") is None and data.get("accountId"):
            for name, used in usage.items():
                refresh = main[name].get("resetsAt")
                if used == 100 and type(refresh) is int:
                    offers.append(Offer(f"{data['accountId']}:{name}:{refresh}", "codex", None))
                    break
    note = (
        ""
        if count == len(offers) and (not count or summary.get("credits"))
        else "reset details incomplete"
    )
    return Plan(usage, offers, note)


@contextmanager
def codex_server():
    with subprocess.Popen(
        ["codex", "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as proc:
        writer, reader = proc.stdin, proc.stdout
        assert writer is not None and reader is not None
        seq = 0

        def call(method, params=None):
            nonlocal seq
            seq += 1
            message = {"id": seq, "method": method}
            if params is not None:
                message["params"] = params
            writer.write(json.dumps(message) + "\n")
            writer.flush()
            for line in reader:
                reply = json.loads(line)
                if reply.get("id") == seq and "method" not in reply:
                    if "error" in reply:
                        raise RuntimeError(f"{method} failed. Check Codex login and version.")
                    return reply["result"]
            raise RuntimeError("Codex closed before replying.")

        try:
            call("initialize", {"clientInfo": {"name": "reset-saver", "version": "1.0"}})
            writer.write('{"method":"initialized","params":{}}\n')
            yield call
        finally:
            writer.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


def redeem_codex(call, offer):
    params = {"idempotencyKey": offer.token}
    if offer.credit_id:
        params["creditId"] = offer.credit_id
    result = call(CONSUME, params)
    outcome = result["outcome"]
    if outcome in ("reset", "alreadyRedeemed"):
        call(READ)
    elif outcome not in ("noCredit", "nothingToReset"):
        raise RuntimeError("Unknown reset outcome. Check Codex Usage.")
    return outcome


CLAUDE = ["claude", "--safe-mode", "--strict-mcp-config", "--tools", ""]
CLAUDE_HIDDEN = "Claude Code did not show reset deadlines. Check Settings > Usage."
CLAUDE_MANUAL = "Claude Code could not confirm a reset. Check Settings > Usage before trying again."


def read_claude():
    request = {
        "type": "control_request",
        "request_id": "limits",
        "request": {"subtype": "get_usage", "skip_behaviors": True},
    }
    proc = subprocess.run(
        CLAUDE
        + [
            "--print",
            "--no-session-persistence",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
        ],
        input=json.dumps(request) + "\n",
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=True,
    )
    for line in proc.stdout.splitlines():
        msg = json.loads(line)
        reply = msg.get("response") or {}
        if msg["type"] == "control_response" and reply.get("request_id") == "limits":
            data = reply.get("response") or {}
            if data.get("rate_limits_available") and data.get("rate_limits"):
                return data["rate_limits"]
    raise RuntimeError("Plan limits unavailable. Check claude auth status.")


def timestamp(value):
    if value is None:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Missing time zone.")
    return dt.timestamp()


def claude_kind(grant):
    windows = set(grant.get("clears") or [])
    if grant.get("gives_back_weekly"):
        return "fable" if "fable" in grant.get("label", "").lower() else None
    if "seven_day" in windows:
        return "full" if "five_hour" in windows else "weekly"
    if windows == {"five_hour"}:
        return "5-hour"
    return None


def claude_plan(data, now):
    usage = {}
    meters = {name: data.get(name) for name in SCOPES["full"]}
    for model in data.get("model_scoped") or []:
        if model.get("display_name") == "Fable":
            meters["fable"] = model
    for name, meter in meters.items():
        if meter:
            usage[name] = percent(meter.get("utilization"), timestamp(meter.get("resets_at")), now)

    program = data.get("cedar_ember") or {}
    if not isinstance(program.get("grants"), list):
        return Plan(usage, [], CLAUDE_HIDDEN)

    offers = []
    note = ""
    for grant in program["grants"]:
        left = grant.get("resets_left")
        expiry = timestamp(grant.get("ends_at"))
        if not left or left < 1 or (expiry is not None and expiry <= now):
            continue

        kind = claude_kind(grant)
        if not kind:
            note = CLAUDE_MANUAL
            continue

        offer = Offer(f"{grant.get('id')}:{left}", kind, expiry)
        if (
            program.get("eligible") is True
            and grant.get("id")
            and not grant.get("paused")
            and grant.get("usable_now") is True
        ):
            offers.append(offer)
        elif offer.due(usage, now):
            note = CLAUDE_MANUAL
    return Plan(usage, offers, note)


EFFECTS = {
    "5-hour": "5-hour limit",
    "weekly": "weekly, Opus and Sonnet limits",
    "full": "5-hour, weekly, Opus and Sonnet limits",
    "fable": "Fable limit",
}
DATE = r"[A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2}[ap]m"


def matches_dialog(screen, offer):
    kind = "Fable" if offer.kind == "fable" else offer.kind
    count = "five-hour" if kind == "5-hour" else kind
    text = " ".join(screen.split())
    if "Claude Code v" not in text or f"❯ /limit-reset {offer.kind} " not in text:
        return False

    effect = f"Refills your {EFFECTS[offer.kind]} now"
    if kind == "Fable":
        effect += " · returns what Fable used to your weekly limit"

    expiry = ""
    if offer.expiry is not None:
        deadline = datetime.fromtimestamp(offer.expiry).strftime("%b %-d, %-I:%M%p")
        expiry = " · use by " + re.escape(deadline)

    return bool(
        re.search(
            rf"Use a {kind} reset\? "
            rf"(?:You still have \d+% of your [\w -]+ left . use your {kind} reset anyway\? )?"
            rf"{effect} · your weekly reset day stays {DATE} "
            rf"[1-9]\d* {count} resets? left{expiry} "
            rf"❯ Yes, use my {kind} reset No, keep it Enter to confirm · Esc to cancel$",
            text,
            re.IGNORECASE,
        )
    )


def redeem_claude(offer):
    with tempfile.TemporaryDirectory() as folder:
        cmd = ["tmux", "-S", folder + "/ui", "-f", "/dev/null"]

        def tmux(*args):
            return subprocess.check_output(
                cmd + list(args), text=True, stderr=subprocess.DEVNULL, timeout=4
            ).strip()

        try:
            tmux(
                "new-session",
                "-d",
                "-x",
                "180",
                "-y",
                "40",
                *CLAUDE,
                "--",
                f"/limit-reset {offer.kind}",
            )
            sent = False
            previous = ""
            until = time.monotonic() + TIMEOUT
            while time.monotonic() < until:
                screen = tmux("capture-pane", "-p", "-J")
                if sent and re.search(
                    r"(Limits reset|Weekly limits reset|5-hour limit reset|Fable reset used · what Fable used is back in your weekly limit) · your weekly reset day stays ",
                    screen,
                ):
                    return "reset"
                if not sent and screen == previous and matches_dialog(screen, offer):
                    if offer.expiry and offer.expiry <= time.time():
                        break
                    tmux("send-keys", "Enter")
                    sent = True
                previous = screen
                time.sleep(0.6)
            raise RuntimeError(CLAUDE_MANUAL)
        finally:
            subprocess.run(
                cmd + ["kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )


def notify(message):
    if sys.platform == "darwin":
        command = [
            "osascript",
            "-e",
            'on run argv\ndisplay notification (item 1 of argv) with title "Reset Saver"\nend run',
            message,
        ]
    else:
        command = ["notify-send", "Reset Saver", message]
    subprocess.run(command, check=True, timeout=5, stdout=subprocess.DEVNULL)


def save(path, state):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(path)


def alert_once(message):
    path = STATE / "alert.json"
    previous = json.loads(path.read_text()) if path.exists() else ""
    if previous != message:
        if message:
            notify(message)
        save(path, message)


def process(name, plan, redeem=None):
    now = time.time()
    offer = plan.due(now)
    meters = ", ".join(f"{k} {v}%" for k, v in plan.usage.items() if v is not None) or "usage unknown"
    dates = [o.expiry for o in plan.offers if o.expiry]
    deadline = datetime.fromtimestamp(min(dates)).astimezone().isoformat() if dates else "none reported"
    count = "unknown" if plan.note and not plan.offers else str(len(plan.offers))
    print(f"{name} | {meters} | usable resets {count} | first expiry {deadline}")
    if plan.note:
        print(plan.note)
    if redeem is None:
        print(f"Preview: would try {offer.kind}" if offer else "Preview: wait")
        return

    path = STATE / f"{name}.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    blocked = [k for k in state.get("full", []) if plan.usage.get(k) in (100, None)]
    if blocked != state.get("full", []):
        state["full"] = blocked
        save(path, state)
    if not offer:
        if name == "claude":
            if plan.note == CLAUDE_HIDDEN:
                return "Limit reached. " + plan.note if 100 in plan.usage.values() else ""
            return plan.note
        return

    same = offer.token == state.get("attempt")
    retry = same and offer.credit_id and state.get("pending")
    full = offer.exhausted(plan.usage)
    if not retry and (same or (full.issubset(blocked) and not offer.expiring(now))):
        print("Already attempted. Check Usage before trying another reset.")
        return

    # Only a specific Codex credit can be retried safely after a lost reply.
    receipt = {"attempt": offer.token, "full": sorted(full.union(blocked)), "pending": True}
    save(path, receipt)
    outcome = redeem(offer)
    if outcome in ("nothingToReset", "noCredit"):
        save(path, state if not retry else {})
    else:
        save(path, receipt | {"pending": False})
    print(f"{name} | {outcome}")
    return ""


def run_check(name, args):
    idle = STATE / (name + ".idle")
    if args.apply and args.timer and idle.exists():
        age = time.time() - idle.stat().st_mtime
        if 0 <= age < IDLE_INTERVAL - INTERVAL / 2:
            return None

    if name == "codex":
        with codex_server() as call:
            plan = codex_plan(call(READ), time.time())
            note = process(name, plan, (lambda o: redeem_codex(call, o)) if args.apply else None)
    else:
        plan = claude_plan(read_claude(), time.time())
        note = process(name, plan, redeem_claude if args.apply else None)

    if args.apply:
        if not plan.offers and 100 not in plan.usage.values():
            idle.touch()
        else:
            idle.unlink(missing_ok=True)
    return note


def launch_agent(args):
    dirs = [
        str(Path(p).absolute().parent)
        for cli in ("claude", "codex", "tmux", "node")
        if (p := shutil.which(cli))
    ]
    command = [sys.executable, str(Path(__file__).resolve()), "--provider", args.provider, "--timer"]
    if args.apply:
        command.append("--apply")
    return plistlib.dumps(
        {
            "Label": "io.github.aryabyte21.reset-saver",
            "ProgramArguments": command,
            "StartCalendarInterval": [{"Minute": m} for m in range(0, 60, INTERVAL // 60)],
            "RunAtLoad": True,
            "ProcessType": "Background",
            "WorkingDirectory": str(Path(__file__).resolve().parent),
            "EnvironmentVariables": {
                "PATH": ":".join(dict.fromkeys(dirs + [os.defpath])),
                "LANG": "en_US.UTF-8",
            },
        }
    )


def timed_out(*_):
    raise TimeoutError("CLI timed out.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--apply", action="store_true", help="allow free reset redemption and Claude notifications"
    )
    parser.add_argument("--provider", choices=("codex", "claude", "both"), default="both")
    parser.add_argument(
        "--timer", action="store_true", help="skip redundant idle checks between scheduled runs"
    )
    parser.add_argument(
        "--launchd", action="store_true", help="print a macOS launch agent without running it"
    )
    args = parser.parse_args()
    if args.launchd:
        sys.stdout.buffer.write(launch_agent(args))
        return 0

    if args.apply:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = (STATE / "lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another check is running.")
            return 0

    signal.signal(signal.SIGALRM, timed_out)
    result = 0
    for name in ("codex", "claude") if args.provider == "both" else [args.provider]:
        try:
            signal.alarm(TIMEOUT * 2 + 5)
            note = run_check(name, args)
        except (
            OSError,
            subprocess.SubprocessError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ) as err:
            result = 1
            print(
                f"{name} | {type(err).__name__}. Check login, CLI version and Usage.", file=sys.stderr
            )
            note = CLAUDE_MANUAL
        finally:
            signal.alarm(0)
        if args.apply and name == "claude" and note is not None:
            try:
                alert_once(note)
            except (OSError, ValueError, subprocess.SubprocessError):
                result = 1
                print("Claude notification failed. Check Settings > Usage.", file=sys.stderr)
    return result


if __name__ == "__main__":
    sys.exit(main())
