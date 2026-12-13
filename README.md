# Reset Saver

One Python script for free Claude Code and Codex resets. It checks the signed-in CLIs and exits. No daemon or Python packages.

* **One hour or less before a reset expires** → try it at any usage level, including 0%.
* **Earlier, or no expiry** → wait until a covered allowance reaches 100% used.
* **Several eligible resets** → try the earliest expiry first, at most one per provider per check.

A normal usage refresh cannot trigger the expiry rule. Reset Saver never buys resets or enables extra usage.

## Preview

Use Python 3.9 or later on macOS or Linux. Sign in through each CLI with your subscription.

```sh
git clone https://github.com/aryabyte21/reset-saver.git
cd reset-saver
python3 reset_saver.py
```

The default command only reads usage. Add `--provider codex` or `--provider claude` to check one account.

## What each CLI can do

**Codex** exposes [banked resets through its app server](https://learn.chatgpt.com/docs/app-server#8-earned-rate-limit-resets-chatgpt). The script targets a credit by ID and reuses its request key after a lost reply.
If Codex reports only a count, it can choose a credit at a verified full limit.
[OpenAI can decline](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex) when usage is too low. A decline leaves the credit available for a later check.

**Claude Code** can [hide reset details](https://github.com/anthropics/claude-code/issues/100882). When that happens, the script cannot know the expiry.
In active mode it sends one local alert when an allowance fills and reset details are unavailable. Check [Settings → Usage](https://claude.ai/settings/usage) for the free reset.

Automatic Claude redemption requires a visible, usable grant, `tmux` and a matching English `/limit-reset` confirmation in Claude Code.
This command is [experimental and account-dependent](https://github.com/anthropics/claude-code/issues/108851). The script uses a private terminal and never accepts workspace trust prompts.
If the CLI cannot confirm the reset, check [Anthropic's instructions](https://support.claude.com/en/articles/17007452-what-is-a-limit-reset). There is no browser fallback.

## Enable background checks

**Using a reset is irreversible.** Add `--apply` only when you want to spend eligible free resets. A check can redeem immediately.

### macOS

Run these commands from a permanent checkout. Allow Script Editor notifications for Claude alerts.

```sh
mkdir -p "$HOME/Library/LaunchAgents"
agent="$HOME/Library/LaunchAgents/io.github.aryabyte21.reset-saver.plist"
python3 reset_saver.py --launchd --apply > "$agent"
plutil -lint "$agent" && launchctl bootstrap "gui/$(id -u)" "$agent"
```

`--launchd` only prints the configuration. Loading it starts checks at login and every five minutes.
A provider with no visible usable reset and no full allowance gets checked about every 15 minutes.
The CLIs can use memory briefly during a check. Nothing stays running between checks.

To stop and remove the schedule, run

```sh
agent="$HOME/Library/LaunchAgents/io.github.aryabyte21.reset-saver.plist"
launchctl bootout "gui/$(id -u)" "$agent" && rm "$agent"
```

### Linux

Use a desktop session with `notify-send`. Run the following command every five minutes with your user scheduler.
Use absolute paths and make the CLIs available on its `PATH`.

```sh
python3 /path/to/reset_saver.py --timer --apply
```

## Reliability and privacy

Run one copy with your intended CLI accounts. Sleep, network outages and expired sign-ins can delay checks past a deadline.
The CLIs handle authentication. The script saves attempt identifiers, usage flags, alert text and check times under `~/.local/state/reset-saver` or `$XDG_STATE_HOME/reset-saver`.
Check usage before clearing this state. It prevents duplicate attempts when usage data lags.

Run `python3 -m unittest -v` for offline tests. The terminal test needs `tmux`. The tests use fake providers and notifications.
