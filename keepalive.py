#!/usr/bin/env python3
"""Keep provider sign-ins from going stale.

Claude's, Grok's and Cursor's access tokens last hours and only their own CLI
renews them, so a machine where that CLI sits unused ends up with paused
limits. This runs a quota-free command of the CLI just before (or after) the
token lapses and lets it renew its own sign-in, then has Omarchy collect that
provider again. It never reads a token into a request, writes a credential
file or signs in: a sign-in that is really over still needs a person.

The widget runs it every minute; it does nothing until something is due.
Prints {"renewed": [agent ids]}.
"""
import base64
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime

import importlib.util

_spec = importlib.util.spec_from_file_location("agent_stats_common", os.path.join(os.path.dirname(os.path.abspath(__file__)), "common.py"))
_common = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_common)

# How long before a token lapses to start asking: Claude Code renews within
# five minutes of expiry, so a request at four never shows as paused.
LEAD = 240
# Waits after attempts that left a lapsed token lapsed (offline, or the
# sign-in is over). A changed credential file starts again from the top.
BACKOFF = (60, 120, 300, 900, 1800)
TIMEOUT = 60
DISPATCHERS = "/omarchy/agent-accounts/bin"
# What each CLI is asked; none of these spends quota.
COMMANDS = {
    "claude": ["-p", "/usage", "--no-session-persistence", "--strict-mcp-config"],
    "grok": ["models"],
    "cursor-agent": ["status"],
}
HOME_ENV = {"claude": "CLAUDE_CONFIG_DIR", "grok": "GROK_HOME"}
# Statuses Omarchy records that a renewed token clears.
PAUSED = ("limits paused", "sign-in expired")


def xdg(name, fallback):
    return os.environ.get(name) or os.path.expanduser(fallback)


def usage_record(agent_id):
    return _common.load_json(os.path.join(xdg("XDG_STATE_HOME", "~/.local/state"), "omarchy", "agents", "usage", agent_id + ".json"))


def paused(agent_id):
    return str(usage_record(agent_id).get("usageStatusText") or "").lower() in PAUSED


def iso_seconds(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def jwt_expiry(token):
    try:
        part = token.split(".")[1]
        return _common.stamp_seconds(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("exp"))
    except (AttributeError, IndexError, ValueError):
        return 0.0


def account_homes(provider, default):
    """The default home, then wherever each Omarchy account's login is now."""
    registry = _common.load_json(os.path.join(xdg("XDG_STATE_HOME", "~/.local/state"), "omarchy", "agents", "accounts", provider + ".json"))
    homes = [default]
    for account in registry.get("accounts") if isinstance(registry.get("accounts"), list) else []:
        where = isinstance(account, dict) and (account.get("login") or account.get("home"))
        if isinstance(where, str) and where:
            homes.append(os.path.expanduser(where))
    return list({os.path.realpath(h): h for h in homes}.values())


def claude_sign_in(home):
    """(path, when the access token lapses, whether it can still be renewed)."""
    path = os.path.join(home, ".credentials.json")
    oauth = _common.load_json(path).get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return path, 0.0, False
    refresh_until = _common.stamp_seconds(oauth.get("refreshTokenExpiresAt"))
    renewable = bool(oauth.get("refreshToken")) and (not refresh_until or refresh_until > time.time())
    return path, _common.stamp_seconds(oauth.get("expiresAt")), renewable


def grok_sign_in(home):
    path = os.path.join(home, "auth.json")
    for entry in _common.load_json(path).values():
        if isinstance(entry, dict) and entry.get("key") and entry.get("refresh_token"):
            return path, iso_seconds(entry.get("expires_at")), True
    return path, 0.0, False


def targets():
    """One dict per sign-in to watch. expiry is 0 when only Omarchy's record
    can say it lapsed (Cursor, with its sign-in in the keyring)."""
    out = []
    default_claude = os.path.expanduser("~/.claude")
    default_grok = os.path.expanduser("~/.grok")
    for command, default, read in (("claude", default_claude, claude_sign_in), ("grok", default_grok, grok_sign_in)):
        for home in account_homes(command, default):
            path, expiry, renewable = read(home)
            if expiry and renewable:
                out.append({"key": command + ":" + home, "command": command, "ids": [command], "home": home,
                            "default": default, "path": path, "expiry": expiry, "read": read})
    path = os.path.join(xdg("XDG_CONFIG_HOME", "~/.config"), "cursor", "auth.json")
    data = _common.load_json(path)
    if data:
        expiry = jwt_expiry(data.get("accessToken")) if data.get("accessToken") else 0.0
        out.append({"key": "cursor", "command": "cursor-agent", "ids": ["cursor", "grokbot"], "home": "",
                    "default": "", "path": path, "expiry": expiry, "read": None, "file": bool(data.get("accessToken"))})
    return out


def lapsing(target, now):
    if target["expiry"]:
        return target["expiry"] - now <= LEAD
    return any(paused(agent_id) for agent_id in target["ids"])


def find_cli(name):
    """The real CLI, not Omarchy's dispatcher: that picks the active account's
    home, and this renews one home at a time."""
    path = os.pathsep.join(d for d in os.environ.get("PATH", os.defpath).split(os.pathsep) if not d.rstrip("/").endswith(DISPATCHERS))
    return shutil.which(name, path=path)


def environment(target):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE", "ANTHROPIC_")) and k not in ("GROK_HOME", "XAI_API_KEY")}
    # The default home is left unnamed: naming it moves Claude's profile file.
    if target["home"] and os.path.realpath(target["home"]) != os.path.realpath(target["default"]):
        env[HOME_ENV[target["command"]]] = target["home"]
    # Nothing here may open a browser to sign in. A Cursor sign-in kept in the
    # keyring needs the desktop; one kept in the file must stay away from it.
    env["BROWSER"] = "true"
    if target["command"] != "cursor-agent" or target.get("file"):
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
    return env


def run_cli(target, cli, cwd):
    try:
        proc = subprocess.Popen([cli, *COMMANDS[target["command"]]], env=environment(target), cwd=cwd,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError:
        return False
    try:
        return proc.wait(timeout=TIMEOUT) == 0
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        return False


def renew(target, cli, cwd):
    """Run the CLI; True when the sign-in now lasts beyond the lead time."""
    lock = None
    accounts = os.path.join(xdg("XDG_STATE_HOME", "~/.local/state"), "omarchy", "agents", "accounts")
    try:
        # Held shared, as Omarchy's collectors do: no account switch moves the
        # login out from under the CLI.
        if target["command"] in HOME_ENV and os.path.isdir(accounts):
            lock = open(os.path.join(accounts, ".%s.lock" % target["command"]), "a")
            fcntl.flock(lock, fcntl.LOCK_SH)
        ok = run_cli(target, cli, cwd)
    finally:
        if lock:
            lock.close()
    if target["read"] is None:
        # No expiry to look at: the collector run that follows tells.
        return ok
    expiry = target["read"](target["home"])[1]
    return expiry > target["expiry"] and expiry - time.time() > LEAD


def stamp(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def due(entry, mtime, now):
    return entry.get("mtime") != mtime or now >= _common.stamp_seconds(entry.get("retryAt"))


def collect(ids):
    updater = shutil.which("omarchy-agent-usage-update")
    if updater and ids:
        try:
            subprocess.run([updater, *ids], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=150)
        except (OSError, subprocess.TimeoutExpired):
            pass


def keep(state_path):
    state = _common.load_json(state_path)
    cwd = os.path.dirname(state_path)
    renewed, stale = [], []
    for target in targets():
        now = time.time()
        entry = state.get(target["key"])
        entry = entry if isinstance(entry, dict) else {}
        mtime = stamp(target["path"])
        if not lapsing(target, now):
            # Signed in, yet Omarchy still says paused (someone else renewed
            # it, or the machine just woke): collect again, now and then.
            behind = [i for i in target["ids"] if target["expiry"] and paused(i)]
            if behind and due(entry, mtime, now):
                stale += behind
                state[target["key"]] = {"mtime": mtime, "retryAt": now + BACKOFF[-2]}
            elif not behind:
                state.pop(target["key"], None)
            continue
        if not due(entry, mtime, now):
            continue
        cli = find_cli(target["command"])
        if not cli:
            continue
        if renew(target, cli, cwd):
            renewed += target["ids"]
            # Cursor's expiry may be unknown: don't ask again straight away.
            state[target["key"]] = {"mtime": stamp(target["path"]), "retryAt": now + (0 if target["read"] else BACKOFF[-1])}
        else:
            # Not counted before the token has lapsed: a CLI that only renews
            # once it has gets asked again as soon as it does.
            early = target["expiry"] and target["expiry"] > time.time()
            failures = 0 if early else int(_common.money(entry.get("failures")) or 0) + 1
            wait = BACKOFF[0] if early else BACKOFF[min(failures, len(BACKOFF)) - 1]
            state[target["key"]] = {"mtime": stamp(target["path"]), "failures": failures, "retryAt": now + wait}
    _common.save_json(state_path, state)
    collect(sorted(set(renewed + stale)))
    return sorted(set(renewed))


def main():
    path = os.path.join(_common.state_dir(), "keepalive.json")
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        # One at a time: each bar has its own timer, and two CLIs renewing the
        # same sign-in could cancel each other's new token.
        with open(path + ".lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            json.dump({"renewed": keep(path)}, sys.stdout)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
