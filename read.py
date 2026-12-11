#!/usr/bin/env python3
# Reads the usage records omarchy-agent-usage-update writes and prints a small,
# validated JSON summary for the bar: one entry per agent that has limits or
# a prepaid balance. Every field is optional and bounded, so a change in the
# record format degrades to "no meters" rather than an error.
#
# Prepaid balances (OpenRouter, DeepSeek, Fireworks) only carry an all-time
# "spent" total, so spend today and this month come from snapshots of that
# total kept in $XDG_STATE_HOME/omarchy-agent-stats/spend.json: no network,
# no keys. A snapshot taken mid-day or mid-month is marked with its time.
#
# The network checks (live OpenRouter, Claude extra usage, Gemini API) run in
# remote.py on their own timers and leave their results in cache files; this
# script only reads those, so it never waits on the network. --openrouter-live,
# --claude-extra and --gemini-projects=ID,ID say which caches to show, and the
# --*-age=S options how old a result may get before it's marked stale.
import importlib.util
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

_spec = importlib.util.spec_from_file_location("agent_stats_common", os.path.join(os.path.dirname(os.path.abspath(__file__)), "common.py"))
_common = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_common)
text, money = _common.text, _common.money
load_spend, save_spend = _common.load_json, _common.save_json

MAX_AGENTS = 16
MAX_LIMITS = 4

# Phrases Omarchy (and our live checks) use when a provider's sign-in or key
# is missing, lapsed or refused — shown as a disconnected mark on the badge.
AUTH_STATUS = ("sign-in expired", "waiting for auth", "limits paused")
AUTH_HINTS = (
  "sign-in", "sign in", "refused", "expired", "lapsed", "waiting for auth",
  "gcloud auth", "not signed", "no openrouter key", "no key found",
  "auth login", "gcloud not", "not installed", "http 401", "http 403",
)


def read_auth(record=None, *, status="", help_text="", error=""):
  """A compact auth failure for the bar, or None when sign-in looks fine."""
  if record is not None:
    status = text(record.get("usageStatusText"), 80)
    help_text = text(record.get("authHelpText"), 160)
  else:
    status, help_text, error = text(status, 80), text(help_text, 160), text(error, 80)
  blob = " ".join(part for part in (status, help_text, error) if part).lower()
  if not blob:
    return None
  if status.lower() in AUTH_STATUS or any(hint in blob for hint in AUTH_HINTS):
    label = status or ("Disconnected" if error else "Auth required")
    return {"ok": False, "status": text(label, 40), "help": text(help_text or error, 120)}
  return None


def read_balance(record):
    raw = record.get("balance")
    if not isinstance(raw, dict):
        return None
    remaining, funded, spent = money(raw.get("remaining")), money(raw.get("funded")), money(raw.get("spent"))
    if remaining is None or spent is None:
        return None
    currency = text(raw.get("currency") or "USD", 3).upper()
    return {"remaining": remaining, "funded": funded, "spent": spent,
            "currency": currency if currency.isalpha() else "USD"}


def read_reset_credits(record):
    raw = record.get("resetCredits")
    if record.get("limitsStale") is True or not isinstance(raw, dict):
        return None
    count = raw.get("available")
    if type(count) is not int or not 0 < count <= 10000:
        return None
    return {"available": count, "nextExpiresAt": text(raw.get("nextExpiresAt"), 40)}


def track_spend(entry, spent, now):
    """Update one agent's snapshots in place; returns (today, month,
    todaySince, monthSince), the *Since being "" for a full period."""
    today, month = now.date().isoformat(), now.strftime("%Y-%m")
    stamp = now.isoformat(timespec="minutes")
    last, last_date = money(entry.get("last")), str(entry.get("lastDate") or "")
    # Spent going down means another account or key: start over.
    if last is not None and spent < last - 0.005:
        entry.clear()
        last, last_date = None, ""
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    if entry.get("day") != today:
        # Carried over from yesterday's last reading, the day is whole;
        # after a longer gap the old reading would hold several days.
        if last is not None and last_date == yesterday:
            entry.update(day=today, dayStart=last, daySince="")
        else:
            entry.update(day=today, dayStart=spent, daySince=stamp)
    if entry.get("month") != month:
        first = date(now.year, now.month, 1)
        prev_month = (first - timedelta(days=1)).strftime("%Y-%m")
        if last is not None and last_date[:7] == prev_month and last_date == yesterday:
            entry.update(month=month, monthStart=last, monthSince="")
        else:
            entry.update(month=month, monthStart=spent, monthSince=stamp)
    entry.update(last=spent, lastDate=today)
    day_start = money(entry.get("dayStart"))
    month_start = money(entry.get("monthStart"))
    return (round(max(0.0, spent - (day_start if day_start is not None else spent)), 4),
            round(max(0.0, spent - (month_start if month_start is not None else spent)), 4),
            text(entry.get("daySince"), 32), text(entry.get("monthSince"), 32))


def age_arg(name, default, floor):
    """A --NAME=SECONDS option from the widget's update frequency."""
    for arg in sys.argv[1:]:
        if arg.startswith("--" + name + "="):
            try:
                return max(floor, min(3600, int(arg.split("=", 1)[1])))
            except ValueError:
                break
    return default


def window_over(limit, now):
    try:
        reset = datetime.fromisoformat(limit["resetsAt"].replace("Z", "+00:00"))
        return reset.timestamp() <= now
    except (ValueError, TypeError, OverflowError, OSError):
        return False


def update_claude_auth(agent, extra, now):
    """Use a newer live result for the same credential as connection evidence."""
    local_at = agent["limitsAt"]
    attempted_at = _common.stamp_seconds(extra.get("attemptedAt"))
    success_at = _common.stamp_seconds(extra.get("fetchedAt") or extra.get("limitsAt"))
    failure = read_auth(error=extra.get("error") or "")
    if failure and 0 < attempted_at <= now and attempted_at >= max(local_at, success_at):
        agent["auth"] = failure
    elif extra.get("ok") and not extra.get("stale") and 0 <= now - success_at <= 900 and success_at >= local_at:
        agent.pop("auth", None)


def fresher_claude_limits(agent, extra, single_account):
    """Use the limits from the extra usage check when they are newer than
    Omarchy's. With several accounts the record may describe another one."""
    at = _common.stamp_seconds(extra.get("limitsAt"))
    now = time.time()
    if not single_account or not isinstance(extra.get("limits"), list):
        return
    if not 0 <= now - at <= 900 or at <= agent.get("limitsAt", 0):
        return
    limits = []
    for item in extra["limits"][:MAX_LIMITS]:
        percent = money(item.get("percent")) if isinstance(item, dict) else None
        if percent is None:
            continue
        limit = {"label": text(item.get("label")), "percent": min(100.0, percent),
                 "resetsAt": text(item.get("resetsAt"), 40)}
        if not window_over(limit, now):
            limits.append(limit)
    if limits:
        agent.update(limits=limits, stale=bool(extra.get("stale")), limitsAt=at, checkedAt=round(at))
        if agent["stale"]:
            agent["staleNote"] = text(extra.get("error") or "Not up to date", 80)
        else:
            agent.pop("staleNote", None)


def cached(name, age):
    """A remote.py result from its cache file: None when there is nothing to
    check with (no key or sign-in) or no check has run yet ({"pending": True}
    then). A good answer older than three checks is marked stale."""
    data = load_spend(os.path.join(_common.state_dir(), name))
    if not data:
        return {"ok": False, "pending": True}
    if data.get("missing"):
        return None
    fetched = _common.stamp_seconds(data.get("fetchedAt") or data.get("checkedAt"))
    if data.get("ok") and not 0 <= time.time() - fetched <= max(3 * age, 900):
        data["stale"] = True
        data["error"] = data.get("error") or "Last successful check is out of date"
    return data


def main():
    live_openrouter = "--openrouter-live" in sys.argv[1:]
    want_claude_extra = "--claude-extra" in sys.argv[1:]
    gemini_projects = []
    for arg in sys.argv[1:]:
        if arg.startswith("--gemini-projects="):
            gemini_projects = sorted({p for p in arg.split("=", 1)[1].split(",")
                                      if 6 <= len(p) <= 30 and p.replace("-", "").isalnum() and p[0].isalpha() and p == p.lower()})[:8]
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    spend_path = os.path.join(state, "omarchy-agent-stats", "spend.json")
    spend = load_spend(spend_path)
    spend_changed = False
    now = datetime.now().astimezone()
    usage_dir = os.path.join(state, "omarchy", "agents", "usage")
    openrouter_record = None
    agents = []
    today = {}  # id -> (name, tokens) for every agent with tokens today, limits or not
    try:
        names = sorted(n for n in os.listdir(usage_dir) if n.endswith(".json"))
    except OSError:
        names = []
    for name in names:
        agent_id = name[:-5]
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", agent_id):
            continue
        record = load_spend(os.path.join(usage_dir, name))
        if not record or record.get("id", agent_id) != agent_id:
            continue
        agent_name = text(record.get("name") or agent_id, 32)
        updated = text(record.get("updatedAt"), 48)
        try:
            record_day = datetime.fromisoformat(updated).astimezone().date() if updated else now.date()
            tokens = int(record.get("todayTotalTokens") or 0)
        except (TypeError, ValueError, OverflowError, OSError):
            tokens = 0
            record_day = None
        if record_day == now.date() and 0 < tokens < 10**13:
            today[agent_id] = (agent_name, tokens)
        raw = record.get("limits")
        if not isinstance(raw, list):
            raw = []
        stale = record.get("limitsStale") is True
        limits = []
        for item in raw[:MAX_LIMITS]:
            if not isinstance(item, dict):
                continue
            percent = money(item.get("percent"))
            if percent is None:
                continue
            limit = {"label": text(item.get("label")), "percent": min(100.0, percent * 100),
                     "resetsAt": text(item.get("resetsAt"), 40)}
            if window_over(limit, now.timestamp()):
                # Quota period ended: clear the meter so the exhausted mark on
                # the logo drops immediately, and mark stale so Omarchy re-probes.
                stale = True
                if agent_id == "claude":
                    continue
                limit["percent"] = 0.0
            elif agent_id == "claude" and record.get("limitsStale") is True and percent == 0 and not limit["resetsAt"]:
                # The collector uses a zero without a reset for elapsed windows.
                continue
            limits.append(limit)
        balance = read_balance(record)
        credits = read_reset_credits(record)
        auth = read_auth(record)
        # Keep disconnected providers eligible for the next automatic check.
        if not limits and not balance and not credits and not auth and not (agent_id == "claude" and (raw or record.get("usageStatusText"))):
            continue
        entry = {
            "id": agent_id,
            "name": agent_name,
            "stale": stale,
            "limits": limits,
        }
        if credits:
            entry["resetCredits"] = credits
        if auth:
            entry["auth"] = auth
        # When Omarchy last asked the provider, so the widget's own refreshes
        # count Omarchy's checks instead of piling on top of them.
        checked = _common.stamp_seconds(record.get("limitsFetchedAt"))
        if checked > now.timestamp() + 60:
            checked = 0
        if checked:
            entry["checkedAt"] = round(checked)
        if agent_id == "claude":
            entry["limitsAt"] = checked
            entry["singleAccount"] = not record.get("accounts")
            if stale or not limits:
                entry["stale"] = True
                note = text(record.get("usageStatusText") or "Not up to date", 40)
                if checked:
                    note += ": limits as of " + time.strftime("%a %H:%M", time.localtime(checked))
                entry["staleNote"] = note
        if agent_id == "openrouter" and live_openrouter:
            openrouter_record = (agent_id, agent_name, record.get("limitsStale") is True, limits, balance, auth)
            continue
        if balance:
            snap = spend.get(agent_id)
            if not isinstance(snap, dict):
                snap = spend[agent_id] = {}
            before = dict(snap)
            today_spend, month_spend, day_since, month_since = track_spend(snap, balance["spent"], now)
            spend_changed = spend_changed or snap != before
            balance.update(today=today_spend, month=month_spend, todaySince=day_since, monthSince=month_since)
            entry["prepaid"] = balance
        agents.append(entry)

    if live_openrouter:
        live = cached("openrouter-live.json", age_arg("openrouter-age", 55, 30))
        oid, oname, ostale, olimits, obalance, oauth = openrouter_record or (
          "openrouter", "OpenRouter", False, [], None, None)
        if live and live.get("ok"):
            prepaid = {"remaining": live.get("remaining"), "funded": live.get("funded"), "spent": live.get("spent"),
                       "currency": "USD", "today": live.get("today"), "week": live.get("week"),
                       "month": live.get("month"), "todaySince": "", "monthSince": "", "live": True,
                       "scope": text(live.get("scope") or "", 8), "keyCount": live.get("keyCount"),
                       "spendSource": text(live.get("spendSource") or "", 12)}
            tokens = live.get("tokens")
            if isinstance(tokens, dict) and tokens.get("date") == datetime.now(timezone.utc).date().isoformat():
                prepaid["tokens"] = tokens
                # With a management key Omarchy counts OpenRouter's tokens from
                # completed days only, so today reads 0 there; the live
                # analytics have today's (a UTC day).
                live_today = int(money(tokens.get("today")) or 0)
                if live_today > today.get(oid, ("", 0))[1]:
                    today[oid] = (oname, live_today)
                stats = live.get("spendStats")
                if isinstance(stats, dict) and stats.get("date") == tokens["date"]:
                    prepaid["spendStats"] = stats
            top_models = live.get("topModels")
            if isinstance(top_models, dict):
                prepaid["topModels"] = {
                    period: [row for row in rows[:5] if isinstance(row, dict)
                             and isinstance(row.get("model"), str) and len(row["model"]) <= 160
                             and type(row.get("tokens")) is int and 0 <= row["tokens"] < 10**13]
                    for period, rows in top_models.items()
                    if period in ("today", "month") and isinstance(rows, list)
                }
            if prepaid["remaining"] is None and obalance:
                prepaid.update(remaining=obalance["remaining"], funded=obalance["funded"], spent=obalance["spent"])
            if live.get("scope") == "account":
                olimits = []  # one key's cap says little next to the whole account's spend
            elif not olimits and money(live.get("limit")) and money(live.get("limitRemaining")) is not None:
                used = (money(live["limit"]) - money(live["limitRemaining"])) / money(live["limit"])
                reset = text(live.get("limitReset"), 12)
                olimits = [{"label": (reset.capitalize() + " key limit") if reset else "Key limit",
                            "percent": round(max(0.0, min(1.0, used)) * 100, 1), "resetsAt": ""}]
            entry = {"id": oid, "name": oname, "stale": bool(live.get("stale")), "limits": olimits,
                     "prepaid": prepaid, "liveError": text(live.get("error") or "", 80)}
            live_auth = read_auth(error=live.get("error") or "")
            if not live_auth and live.get("stale"):
                live_auth = oauth
            if live_auth:
                entry["auth"] = live_auth
            agents.append(entry)
        else:
            # No key for the live check, or it has never answered: use Omarchy's numbers.
            live_error = ("no OpenRouter key found" if live is None
                          else "checking…" if live.get("pending") else text(live.get("error") or "", 80))
            live_auth = read_auth(error=live_error) or oauth
            entry = {"id": oid, "name": oname, "stale": ostale, "limits": olimits, "liveError": live_error}
            if live_auth:
                entry["auth"] = live_auth
            if obalance:
                snap = spend.get(oid)
                if not isinstance(snap, dict):
                    snap = spend[oid] = {}
                before = dict(snap)
                t, m, ds, ms = track_spend(snap, obalance["spent"], now)
                spend_changed = spend_changed or snap != before
                obalance.update(today=t, month=m, todaySince=ds, monthSince=ms)
                entry["prepaid"] = obalance
            if olimits or obalance or live_auth:
                agents.append(entry)

    if want_claude_extra:
        extra = cached("claude-extra.json", age_arg("claude-age", 300, 300))
        if extra and extra.get("pending"):
            extra = None
        if extra:
            identity = _common.credential_id(_common.claude_oauth().get("accessToken"))
            if (identity or extra.get("credentialId")) and extra.get("credentialId") != identity:
                extra = None
        for agent in agents:
            if agent["id"] != "claude":
                continue
            if not agent.get("singleAccount"):
                agent["extra"] = {"error": "Extra usage is unavailable with managed Claude accounts"}
                continue
            if extra is not None:
                update_claude_auth(agent, extra, now.timestamp())
                if extra.get("ok"):
                    fresher_claude_limits(agent, extra, agent.get("singleAccount"))
                if extra.get("ok") and extra.get("used") is not None:
                    agent["extra"] = {k: extra.get(k) for k in ("enabled", "used", "limit", "currency", "reached", "stale")}
                    if extra.get("error"):
                        agent["extra"]["error"] = text(extra["error"], 80)
                elif not extra.get("ok") or extra.get("error"):
                    agent["extra"] = {"error": text(extra.get("error") or "unavailable", 80)}

    if gemini_projects:
        g = cached("gemini.json", age_arg("gemini-age", 300, 60)) or {"ok": False, "error": "gcloud not set up"}
        # A cache for other projects, or from before midnight, isn't today's.
        if g.get("ok") and (g.get("projects") != gemini_projects or g.get("day") != now.date().isoformat()):
            g = {"ok": False, "pending": True}
        if g.get("pending"):
            g["error"] = "checking…"
        entry = {"id": "gemini-api", "name": "Gemini API", "stale": bool(g.get("stale")), "limits": []}
        if g.get("ok"):
            entry["gemini"] = {k: g.get(k) for k in ("requests", "errors", "models", "perProject")}
            raw_models = g.get("models")
            models = {}
            if isinstance(raw_models, dict):
                for model, counts in list(raw_models.items())[:100]:
                    if isinstance(counts, dict):
                        model_counts = {}
                        for direction in ("in", "out"):
                            count = counts.get(direction)
                            model_counts[direction] = count if type(count) is int and 0 <= count < 10**13 else 0
                        models[text(model, 64)] = model_counts
            entry["gemini"]["models"] = models
            entry["gemini"]["tokens"] = sum(c["in"] + c["out"] for c in models.values())
            if 0 < entry["gemini"]["tokens"] < 10**13:
                today["gemini-api"] = ("Gemini API", int(entry["gemini"]["tokens"]))
        if g.get("error"):
            entry["liveError"] = text(g["error"], 80)
        gemini_auth = read_auth(error=g.get("error") or "")
        if gemini_auth and not g.get("pending"):
            entry["auth"] = gemini_auth
        agents.append(entry)

    for agent in agents:
        agent.pop("limitsAt", None)
        agent.pop("singleAccount", None)

    if spend_changed:
        save_spend(spend_path, spend)

    # Providers in alphabetical order by name, everywhere they're listed.
    agents.sort(key=lambda agent: (agent["name"].lower(), agent["id"]))
    by_agent = sorted(((aid, name, tokens) for aid, (name, tokens) in today.items()), key=lambda item: item[1].lower())
    json.dump({
        "agents": agents[:MAX_AGENTS],
        "todayTokens": sum(t for _, _, t in by_agent),
        "todayByAgent": [{"id": i, "name": n, "tokens": t} for i, n, t in by_agent[:MAX_AGENTS]],
    }, sys.stdout)


if __name__ == "__main__":
    main()
