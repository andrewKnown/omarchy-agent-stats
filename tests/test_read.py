"""read.py: Omarchy's records and the cached network results into bar data."""
import json
import os
import time
import unittest
from datetime import datetime, timedelta

from helpers import Sandbox, load, no_network, run_read

read = load("read")


class TrackSpend(unittest.TestCase):
    """Spend today and this month from snapshots of an all-time total."""

    def test_first_sight_is_partial(self):
        e = {}
        self.assertEqual(read.track_spend(e, 10.0, datetime(2026, 11, 29, 9)),
                         (0.0, 0.0, "2026-11-29T09:00", "2026-11-29T09:00"))

    def test_same_day_accumulates(self):
        e = {}
        read.track_spend(e, 10.0, datetime(2026, 11, 29, 9))
        self.assertEqual(read.track_spend(e, 11.5, datetime(2026, 11, 29, 22))[:2], (1.5, 1.5))

    def test_next_day_carries_over_whole(self):
        e = {}
        read.track_spend(e, 10.0, datetime(2026, 11, 29, 9))
        read.track_spend(e, 11.5, datetime(2026, 11, 29, 22))
        self.assertEqual(read.track_spend(e, 12.0, datetime(2026, 11, 30, 8)), (0.5, 2.0, "", "2026-11-29T09:00"))

    def test_new_month_carries_over(self):
        e = {}
        read.track_spend(e, 10.0, datetime(2026, 11, 30, 9))
        self.assertEqual(read.track_spend(e, 13.0, datetime(2026, 12, 1, 8)), (3.0, 3.0, "", ""))

    def test_gap_of_days_restarts_today(self):
        e = {}
        read.track_spend(e, 10.0, datetime(2026, 12, 1, 9))
        today, month, since, _ = read.track_spend(e, 14.0, datetime(2026, 12, 5, 8))
        self.assertEqual((today, month, since), (0.0, 4.0, "2026-12-05T08:00"))

    def test_spent_going_down_starts_over(self):
        e = {}
        read.track_spend(e, 10.0, datetime(2026, 12, 1, 9))
        self.assertEqual(read.track_spend(e, 1.0, datetime(2026, 12, 1, 10))[:2], (0.0, 0.0))


class Records(unittest.TestCase):
    def test_limits_become_percent_and_order(self):
        with Sandbox() as box:
            box.write_record("codex", {"limits": [{"label": "5h", "percent": 0.28}]})
            box.write_record("claude", {"limits": [{"label": "Session", "percent": 0.6}, {"label": "Weekly", "percent": 1.4}]})
            box.write_record("kimi", {"limits": []})
            out = run_read()
        self.assertEqual([a["id"] for a in out["agents"]], ["claude", "codex"])
        self.assertEqual([l["percent"] for l in out["agents"][0]["limits"]], [60.0, 100.0])

    def test_old_daily_totals_and_invalid_records_cannot_pollute_summary(self):
        with Sandbox() as box:
            yesterday = (datetime.now().astimezone() - timedelta(days=1)).isoformat()
            box.write_record("codex", {"updatedAt": yesterday, "todayTotalTokens": 400})
            box.write_record("claude", {"todayTotalTokens": float("inf")})
            box.write_record("muse", {"id": "codex", "todayTotalTokens": 300})
            box.write_record("grok", {"todayTotalTokens": 10, "limits": [
                {"percent": True}, {"percent": float("nan")}, {"percent": 0.25}]})
            out = run_read()
        self.assertEqual(out["todayTokens"], 10)
        self.assertEqual([l["percent"] for l in out["agents"][0]["limits"]], [25])

    def test_oversized_record_is_ignored_even_if_prefix_is_valid(self):
        with Sandbox() as box:
            box.write_record("codex", {"todayTotalTokens": 20})
            with open(os.path.join(box.usage, "codex.json"), "a") as fh:
                fh.write(" " * 2_000_000)
            self.assertEqual(run_read()["todayTokens"], 0)

    def test_reset_credits_keep_agent_visible_without_limits(self):
        credits = {"available": 2, "nextExpiresAt": "2026-12-12T20:45:51+00:00"}
        with Sandbox() as box:
            box.write_record("new-provider", {"resetCredits": dict(credits, privateDetail="omitted")})
            agent = run_read()["agents"][0]
        self.assertEqual(agent["resetCredits"], credits)
        self.assertEqual(agent["limits"], [])

    def test_stale_and_invalid_reset_counts_are_ignored(self):
        with Sandbox() as box:
            box.write_record("codex", {"limitsStale": True, "resetCredits": {"available": 2}})
            box.write_record("claude", {"resetCredits": {"available": True}})
            self.assertEqual(run_read()["agents"], [])

    def test_alphabetical_by_name(self):
        with Sandbox() as box:
            for agent_id, name in (("openrouter", "OpenRouter"), ("claude", "Claude Code"), ("agy", "Antigravity"),
                                   ("grokbot", "Grok Bot"), ("grok", "Grok"), ("codex", "Codex")):
                box.write_record(agent_id, {"name": name, "limits": [{"label": "W", "percent": 0.1}],
                                            "todayTotalTokens": 5})
            out = run_read()
        self.assertEqual([a["name"] for a in out["agents"]],
                         ["Antigravity", "Claude Code", "Codex", "Grok", "Grok Bot", "OpenRouter"])
        self.assertEqual([t["name"] for t in out["todayByAgent"]],
                         ["Antigravity", "Claude Code", "Codex", "Grok", "Grok Bot", "OpenRouter"])

    def test_reports_when_omarchy_last_checked(self):
        with Sandbox() as box:
            box.write_record("codex", {"limits": [{"label": "5h", "percent": 0.2}], "limitsFetchedAt": 1795680000000})
            self.assertEqual(run_read()["agents"][0]["checkedAt"], 1795680000)

    def test_broken_records_are_skipped(self):
        with Sandbox() as box:
            with open(box.usage + "/bad.json", "w") as fh:
                fh.write("{not json")
            box.write_record("claude", {"limits": "nonsense"})
            self.assertEqual(run_read()["agents"], [])

    def test_prepaid_balance_and_tokens(self):
        with Sandbox() as box:
            box.write_record("openrouter", {"limits": [], "todayTotalTokens": 1200,
                                            "balance": {"remaining": 3.2, "funded": 50, "spent": 46.8, "currency": "USD"}})
            out = run_read()
        agent = out["agents"][0]
        self.assertEqual(agent["prepaid"]["remaining"], 3.2)
        self.assertEqual(out["todayTokens"], 1200)


class Caches(unittest.TestCase):
    """read.py shows what remote.py left behind, and never goes online."""

    def test_reads_caches_with_network_blocked(self):
        with Sandbox() as box:
            box.write_record("claude", {"limits": [{"label": "Weekly", "percent": 1.0}]})
            box.write_cache("claude-extra.json", {"ok": True, "enabled": True, "used": 27.26, "limit": 60.0,
                                                  "currency": "USD", "checkedAt": time.time()})
            box.write_cache("gemini.json", {"ok": True, "projects": ["proj-abcdef"], "day": datetime.now().date().isoformat(),
                                            "requests": 5, "errors": 0, "models": {"m": {"in": 10, "out": 20}},
                                            "perProject": [], "checkedAt": time.time()})
            with no_network():
                out = run_read("--claude-extra", "--gemini-projects=proj-abcdef")
        by_id = {a["id"]: a for a in out["agents"]}
        self.assertEqual(by_id["claude"]["extra"]["used"], 27.26)
        self.assertEqual(by_id["gemini-api"]["gemini"]["tokens"], 30)

    def test_sigma_counts_openrouter_live_and_gemini(self):
        from datetime import timezone
        with Sandbox() as box:
            box.write_record("claude", {"limits": [{"label": "W", "percent": 0.1}], "todayTotalTokens": 1000})
            box.write_record("openrouter", {"name": "OpenRouter", "limits": [], "todayTotalTokens": 0,
                                            "balance": {"remaining": 3, "funded": 5, "spent": 2}})
            box.write_cache("openrouter-live.json", {"ok": True, "remaining": 3, "funded": 5, "spent": 2, "today": 0.1,
                                                     "scope": "account", "checkedAt": time.time(),
                                                     "tokens": {"date": datetime.now(timezone.utc).date().isoformat(), "today": 500}})
            box.write_cache("gemini.json", {"ok": True, "projects": ["proj-abcdef"], "day": datetime.now().date().isoformat(),
                                            "requests": 1, "errors": 0, "models": {"m": {"in": 200, "out": 50}},
                                            "perProject": [], "checkedAt": time.time()})
            out = run_read("--openrouter-live", "--gemini-projects=proj-abcdef")
        self.assertEqual(out["todayTokens"], 1750)
        self.assertEqual(next(a for a in out["agents"] if a["id"] == "openrouter")["prepaid"]["today"], 0.1)
        self.assertEqual([(t["id"], t["tokens"]) for t in out["todayByAgent"]],
                         [("claude", 1000), ("gemini-api", 250), ("openrouter", 500)])

    def test_old_result_is_stale(self):
        with Sandbox() as box:
            box.write_record("claude", {"limits": [{"label": "Weekly", "percent": 1.0}]})
            box.write_cache("claude-extra.json", {"ok": True, "enabled": True, "used": 1, "limit": 60,
                                                  "currency": "USD", "checkedAt": time.time() - 7200})
            out = run_read("--claude-extra")
        self.assertTrue(out["agents"][0]["extra"]["stale"])

    def test_yesterdays_gemini_is_not_shown(self):
        with Sandbox() as box:
            box.write_cache("gemini.json", {"ok": True, "projects": ["proj-abcdef"], "day": "2000-01-01",
                                            "requests": 5, "models": {}, "checkedAt": time.time()})
            out = run_read("--gemini-projects=proj-abcdef")
        gemini = out["agents"][0]
        self.assertNotIn("gemini", gemini)
        self.assertEqual(gemini["liveError"], "checking…")

    def test_openrouter_without_key_falls_back_to_omarchy(self):
        with Sandbox() as box:
            box.write_record("openrouter", {"limits": [], "balance": {"remaining": 3.2, "funded": 50, "spent": 46.8}})
            box.write_cache("openrouter-live.json", {"ok": False, "missing": True, "checkedAt": time.time()})
            out = run_read("--openrouter-live")
        self.assertEqual(out["agents"][0]["liveError"], "no OpenRouter key found")
        self.assertEqual(out["agents"][0]["prepaid"]["remaining"], 3.2)
        self.assertEqual(out["agents"][0]["auth"]["ok"], False)

    def test_limits_paused_is_auth_broken(self):
        with Sandbox() as box:
            box.write_record("grok", {
                "limits": [{"label": "Weekly", "percent": 1.0, "resetsAt": "2099-01-01T00:00:00+00:00"}],
                "usageStatusText": "Limits paused",
                "authHelpText": "Grok's access token has lapsed — start Grok to refresh it.",
            })
            agent = run_read()["agents"][0]
        self.assertEqual(agent["auth"], {
            "ok": False, "status": "Limits paused",
            "help": "Grok's access token has lapsed — start Grok to refresh it.",
        })

    def test_disconnected_provider_without_meters_stays_in_snapshot(self):
        with Sandbox() as box:
            box.write_record("codex", {"usageStatusText": "Waiting for auth"})
            agent = run_read()["agents"][0]
        self.assertEqual(agent["limits"], [])
        self.assertEqual(agent["auth"]["status"], "Waiting for auth")

    def test_successful_live_openrouter_clears_old_local_auth_warning(self):
        with Sandbox() as box:
            box.write_record("openrouter", {"usageStatusText": "Waiting for auth"})
            box.write_cache("openrouter-live.json", {"ok": True, "fetchedAt": time.time(), "remaining": 8})
            agent = run_read("--openrouter-live")["agents"][0]
        self.assertNotIn("auth", agent)
        self.assertEqual(agent["prepaid"]["remaining"], 8)

    def test_openrouter_auth_failure_is_visible_before_first_success(self):
        with Sandbox() as box:
            box.write_cache("openrouter-live.json", {"ok": False, "error": "key: refused"})
            agent = run_read("--openrouter-live")["agents"][0]
        self.assertEqual(agent["auth"]["help"], "key: refused")

    def test_healthy_provider_has_no_auth_field(self):
        with Sandbox() as box:
            box.write_record("codex", {"limits": [{"label": "5h", "percent": 0.2}]})
            self.assertNotIn("auth", run_read()["agents"][0])

    def test_gemini_gcloud_auth_error_is_auth_broken(self):
        with Sandbox() as box:
            box.write_cache("gemini.json", {
                "ok": False, "error": "Google sign-in expired: run gcloud auth login",
                "checkedAt": time.time(),
            })
            agent = run_read("--gemini-projects=proj-abcdef")["agents"][0]
        self.assertEqual(agent["id"], "gemini-api")
        self.assertEqual(agent["auth"]["ok"], False)
        self.assertIn("gcloud auth login", agent["auth"]["help"])

    def test_gemini_rate_limit_is_not_auth(self):
        with Sandbox() as box:
            box.write_cache("gemini.json", {
                "ok": True, "stale": True, "error": "proj-abcdef: HTTP 429",
                "projects": ["proj-abcdef"], "day": datetime.now().date().isoformat(),
                "requests": 1, "errors": 0, "models": {}, "perProject": [],
                "checkedAt": time.time(),
            })
            agent = run_read("--gemini-projects=proj-abcdef")["agents"][0]
        self.assertIn("gemini", agent)
        self.assertNotIn("auth", agent)


class ClaudeLimits(unittest.TestCase):
    STALE = {"limitsStale": True, "usageStatusText": "Sign-in expired",
             "limits": [{"label": "Session (5-hour)", "percent": 0.0, "resetsAt": ""},
                        {"label": "Weekly (7-day)", "percent": 0.18, "resetsAt": "2099-01-01T00:00:00+00:00"}]}

    def run_with(self, cache=None, **record):
        with Sandbox() as box:
            box.write_record("claude", {**self.STALE, "limitsFetchedAt": (time.time() - 43200) * 1000, **record})
            if cache is not None:
                box.write_cache("claude-extra.json", {"ok": True, "used": 1, "limit": 60, "enabled": True,
                                                      "checkedAt": time.time(), **cache})
            return run_read("--claude-extra")["agents"][0]

    def live(self, age=30):
        return {"limitsAt": time.time() - age, "limits": [
            {"label": "Session (5-hour)", "percent": 50.0, "resetsAt": "2099-01-01T00:00:00+00:00"},
            {"label": "Weekly (7-day)", "percent": 27.0, "resetsAt": "2099-01-01T00:00:00+00:00"}]}

    def test_a_guessed_zero_is_not_shown(self):
        agent = self.run_with()
        self.assertEqual([x["label"] for x in agent["limits"]], ["Weekly (7-day)"])
        self.assertIn("Sign-in expired: limits as of", agent["staleNote"])

    def test_stays_listed_when_every_window_is_unknown(self):
        agent = self.run_with(limits=[{"label": "Session (5-hour)", "percent": 0.0, "resetsAt": ""}])
        self.assertEqual((agent["id"], agent["limits"]), ("claude", []))

    def test_newer_check_replaces_stale_limits(self):
        agent = self.run_with(self.live())
        self.assertEqual([x["percent"] for x in agent["limits"]], [50.0, 27.0])
        self.assertFalse(agent["stale"])
        self.assertNotIn("staleNote", agent)
        self.assertNotIn("auth", agent)

    def test_live_claude_spend_can_confirm_auth_without_limit_rows(self):
        agent = self.run_with({"fetchedAt": time.time() - 15})
        self.assertNotIn("auth", agent)

    def test_recent_claude_auth_failure_surfaces_while_last_limits_are_retained(self):
        agent = self.run_with({**self.live(), "stale": True, "error": "refused (401)",
                               "attemptedAt": time.time() - 10})
        self.assertEqual(agent["auth"]["help"], "refused (401)")
        self.assertEqual(agent["limits"][0]["percent"], 50)

    def test_future_claude_auth_failure_is_ignored(self):
        agent = self.run_with({"ok": False, "error": "refused (401)", "attemptedAt": time.time() + 120},
                              limitsStale=False, usageStatusText="")
        self.assertNotIn("auth", agent)

    def test_older_claude_auth_failure_cannot_override_later_local_success(self):
        agent = self.run_with({"ok": False, "error": "refused (401)", "attemptedAt": time.time() - 30},
                              limitsStale=False, usageStatusText="", limitsFetchedAt=time.time() * 1000)
        self.assertNotIn("auth", agent)

    def test_old_check_or_second_account_is_ignored(self):
        for agent in (self.run_with(self.live(age=1000)),
                      self.run_with(self.live(), accounts=[{"id": "a"}])):
            self.assertEqual([x["percent"] for x in agent["limits"]], [18.0])
            self.assertTrue(agent["stale"])

    def test_elapsed_window_is_removed_even_with_a_previously_fresh_record(self):
        agent = self.run_with(limitsStale=False, limits=[
            {"label": "Session (5-hour)", "percent": 0.9, "resetsAt": "2000-01-01T00:00:00Z"},
            {"label": "Weekly (7-day)", "percent": 0.1, "resetsAt": "2099-01-01T00:00:00Z"}])
        self.assertEqual([l["percent"] for l in agent["limits"]], [10])
        self.assertTrue(agent["stale"])

    def test_nearly_full_windows_stay_below_the_blocked_threshold(self):
        agent = self.run_with(limitsStale=False, limits=[
            {"label": "Session (5-hour)", "percent": 0.9996, "resetsAt": "2099-01-01T00:00:00Z"}])
        self.assertAlmostEqual(agent["limits"][0]["percent"], 99.96)

    def test_failed_newer_check_cannot_make_old_limits_look_live(self):
        agent = self.run_with({**self.live(), "stale": True, "error": "TimeoutError"})
        self.assertTrue(agent["stale"])
        self.assertEqual(agent["staleNote"], "TimeoutError")
        self.assertEqual(agent["auth"]["status"], "Sign-in expired")

    def test_success_time_wins_over_recent_cache_read_time(self):
        agent = self.run_with({"fetchedAt": time.time() - 1800})
        self.assertTrue(agent["extra"]["stale"])

    def test_previous_sign_in_cannot_overlay_limits_or_spend(self):
        with Sandbox() as box:
            box.write_record("claude", self.STALE)
            config = os.environ["CLAUDE_CONFIG_DIR"]
            os.makedirs(config)
            with open(os.path.join(config, ".credentials.json"), "w") as fh:
                json.dump({"claudeAiOauth": {"accessToken": "current-test-token"}}, fh)
            box.write_cache("claude-extra.json", {"credentialId": "old-test-fingerprint", "ok": True,
                                                   "used": 10, "fetchedAt": time.time(), **self.live()})
            agent = run_read("--claude-extra")["agents"][0]
        self.assertNotIn("extra", agent)
        self.assertEqual([l["percent"] for l in agent["limits"]], [18])

    def test_newer_omarchy_record_wins(self):
        agent = self.run_with(self.live(age=300), limitsStale=False, limitsFetchedAt=time.time() * 1000)
        self.assertEqual([x["percent"] for x in agent["limits"]], [0.0, 18.0])


class ElapsedWindows(unittest.TestCase):
    """Past resetsAt must clear meters so the exhausted logo mark drops."""

    def test_elapsed_non_claude_window_clears_to_zero(self):
        with Sandbox() as box:
            box.write_record("grok", {"limits": [
                {"label": "Weekly", "percent": 1.0, "resetsAt": "2000-01-01T00:00:00+00:00"}]})
            agent = run_read()["agents"][0]
        self.assertEqual(agent["limits"][0]["percent"], 0.0)
        self.assertTrue(agent["stale"])

    def test_future_window_stays_full(self):
        with Sandbox() as box:
            box.write_record("grok", {"limits": [
                {"label": "Weekly", "percent": 1.0, "resetsAt": "2099-01-01T00:00:00+00:00"}]})
            agent = run_read()["agents"][0]
        self.assertEqual(agent["limits"][0]["percent"], 100.0)
        self.assertFalse(agent["stale"])


if __name__ == "__main__":
    unittest.main()
