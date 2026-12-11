"""remote.py: the network checks, against simulated providers."""
import fcntl
import io
import json
import os
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

from helpers import Sandbox, load


def remote():
    return load("remote")  # fresh per test, after the sandbox sets the environment


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://example", code, "error", headers or {}, io.BytesIO(b""))


class ClaudeExtra(unittest.TestCase):
    PAYLOAD = {
        "spend": {"used": {"amount_minor": 2726, "currency": "USD", "exponent": 2},
                  "limit": {"amount_minor": 6000, "currency": "USD", "exponent": 2}, "enabled": True},
        "extra_usage": {"is_enabled": True, "monthly_limit": 6000, "used_credits": 2726.0,
                        "decimal_places": 2, "currency": "USD", "spend_limit_reached": False},
    }

    def sign_in(self, expires_ms=None, token="test-token"):
        os.makedirs(os.environ["CLAUDE_CONFIG_DIR"], exist_ok=True)
        oauth = {"accessToken": token}
        if expires_ms is not None:
            oauth["expiresAt"] = expires_ms
        with open(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".credentials.json"), "w") as fh:
            json.dump({"claudeAiOauth": oauth}, fh)

    def test_parse_both_shapes(self):
        r = remote()
        self.assertEqual(r.parse_extra(self.PAYLOAD)["used"], 27.26)
        only_extra = {"extra_usage": self.PAYLOAD["extra_usage"]}
        self.assertEqual(r.parse_extra(only_extra)["limit"], 60.0)
        with self.assertRaises(ValueError):
            r.parse_extra({})

    def test_parse_limits(self):
        limits = remote().parse_limits({
            "five_hour": {"utilization": 50.0, "resets_at": "2026-11-29T16:20:00+00:00"},
            "seven_day": {"utilization": 0.6, "resets_at": None},
            "limits": [{"kind": "weekly_scoped", "percent": 12, "scope": {"model": {"display_name": "Fable"}}},
                       {"kind": "session", "percent": 9, "scope": None}],
        })
        self.assertEqual([(x["label"], x["percent"]) for x in limits],
                         [("Session (5-hour)", 50.0), ("Weekly (7-day)", 0.6), ("Fable Weekly", 12.0)])
        self.assertEqual(remote().parse_limits({"five_hour": "nonsense"}), [])

    def test_no_sign_in_is_none(self):
        with Sandbox():
            self.assertIsNone(remote().claude_extra("/nonexistent/cache.json"))

    def test_success_is_cached_and_reused(self):
        with Sandbox() as box:
            self.sign_in()
            r = remote()
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            body = io.BytesIO(json.dumps(self.PAYLOAD).encode())
            with mock.patch.object(r.urllib.request, "urlopen", return_value=mock.MagicMock(
                    __enter__=lambda s: body, __exit__=lambda *a: False)) as opener:
                first = r.claude_extra(cache)
                second = r.claude_extra(cache)
            self.assertEqual(first["used"], 27.26)
            self.assertEqual(opener.call_count, 1)  # second answer came from the cache
            self.assertEqual(second["used"], 27.26)

    def test_forced_refresh_skips_the_fresh_wait(self):
        with Sandbox() as box:
            self.sign_in()
            r = remote()
            r.FORCED = True
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            r.save_spend(cache, {"ok": True, "used": 1, "fetchedAt": time.time() - 30})
            body = io.BytesIO(json.dumps(self.PAYLOAD).encode())
            with mock.patch.object(r.urllib.request, "urlopen", return_value=mock.MagicMock(
                    __enter__=lambda s: body, __exit__=lambda *a: False)) as opener:
                result = r.claude_extra(cache)
            self.assertEqual(opener.call_count, 1)
            self.assertEqual(result["used"], 27.26)

    def test_forced_refresh_still_honours_retry_after(self):
        with Sandbox() as box:
            self.sign_in()
            r = remote()
            r.FORCED = True
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            r.save_spend(cache, {"ok": True, "used": 1, "fetchedAt": time.time() - 30, "retryAt": time.time() + 300})
            with mock.patch.object(r.urllib.request, "urlopen") as opener:
                r.claude_extra(cache)
            opener.assert_not_called()

    def test_429_waits_before_asking_again(self):
        with Sandbox() as box:
            self.sign_in()
            r = remote()
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            with mock.patch.object(r.urllib.request, "urlopen", side_effect=http_error(429, {"Retry-After": "120"})) as opener:
                first = r.claude_extra(cache)
                r.save_spend(cache, first)
                r.claude_extra(cache)
            self.assertIn("retrying at", first["error"])
            self.assertGreater(first["retryAt"], time.time() + 100)
            self.assertEqual(opener.call_count, 1)

    def test_waits_a_minute_after_omarchys_own_check(self):
        with Sandbox() as box:
            self.sign_in()
            box.write_record("claude", {"limits": [], "limitsFetchedAt": time.time() * 1000 - 20000})
            r = remote()
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            r.save_spend(cache, {"ok": True, "used": 1, "fetchedAt": time.time() - 900})
            with mock.patch.object(r.urllib.request, "urlopen") as opener:
                result = r.claude_extra(cache)
            opener.assert_not_called()
            self.assertTrue(result.get("_deferred"))

    def test_first_check_defers_after_omarchy_success(self):
        with Sandbox() as box:
            self.sign_in()
            box.write_record("claude", {"limitsFetchedAt": time.time() * 1000})
            r = remote()
            with mock.patch.object(r.urllib.request, "urlopen") as opener:
                result = r.claude_extra(os.path.join(box.plugin_state, "claude-extra.json"))
            self.assertTrue(result["_deferred"])
            opener.assert_not_called()

    def test_managed_accounts_do_not_probe_default_credentials(self):
        with Sandbox() as box:
            self.sign_in()
            box.write_record("claude", {"accounts": [{"id": "other", "active": True}]})
            r = remote()
            with mock.patch.object(r.urllib.request, "urlopen") as opener:
                result = r.claude_extra(os.path.join(box.plugin_state, "claude-extra.json"))
            self.assertFalse(result["ok"])
            opener.assert_not_called()

    def test_rotated_token_does_not_reuse_a_previous_result(self):
        with Sandbox() as box:
            self.sign_in()
            r = remote()
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            r.save_spend(cache, {"ok": True, "used": 1, "fetchedAt": time.time(),
                                 "credentialId": r._common.credential_id("test-token")})
            self.sign_in(token="new-test-token")
            with mock.patch.object(r.urllib.request, "urlopen", side_effect=TimeoutError) as opener:
                result = r.claude_extra(cache)
            self.assertFalse(result["ok"])
            self.assertNotIn("used", result)
            self.assertEqual(opener.call_args.args[0].unredirected_hdrs["Authorization"], "Bearer new-test-token")
            self.assertNotIn("Authorization", opener.call_args.args[0].headers)

    def test_timeout_preserves_data_and_suppresses_immediate_retries(self):
        with Sandbox() as box:
            self.sign_in()
            r = remote()
            cache = os.path.join(box.plugin_state, "claude-extra.json")
            r.save_spend(cache, {"ok": True, "used": 1, "fetchedAt": time.time() - 400,
                                 "credentialId": r._common.credential_id("test-token")})
            with mock.patch.object(r.urllib.request, "urlopen", side_effect=TimeoutError) as opener:
                result = r.claude_extra(cache)
                again = r.claude_extra(cache)
            self.assertEqual(result, again)
            self.assertTrue(result["stale"])
            self.assertEqual(result["used"], 1)
            self.assertEqual(opener.call_count, 1)

    def test_retry_after_accepts_http_dates_and_long_delays(self):
        r = remote()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        later = format_datetime(now + timedelta(hours=2), usegmt=True)
        self.assertEqual(r.retry_after(later, now.timestamp()), 7200)
        self.assertEqual(r.retry_after("7200", now.timestamp()), 7200)
        self.assertEqual(r.retry_after(None, now.timestamp()), 600)

    def test_a_concurrent_check_does_not_call_provider(self):
        with Sandbox() as box:
            os.makedirs(box.plugin_state)
            r = remote()
            with open(os.path.join(box.plugin_state, "claude-extra.json.lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with mock.patch.object(r.sys, "argv", ["remote.py", "claude"]), mock.patch.object(r, "claude_extra") as check:
                    self.assertEqual(r.main(), 75)
                    check.assert_not_called()

    def test_lapsed_token_is_not_sent(self):
        with Sandbox() as box:
            self.sign_in(expires_ms=1000)
            r = remote()
            with mock.patch.object(r.urllib.request, "urlopen") as opener:
                result = r.claude_extra(os.path.join(box.plugin_state, "claude-extra.json"))
            opener.assert_not_called()
            self.assertIn("lapsed", result["error"])

    def test_expired_credential_reports_a_stable_observation(self):
        with Sandbox() as box:
            expires_ms = int((time.time() - 60) * 1000)
            self.sign_in(expires_ms=expires_ms)
            r = remote()
            path = os.path.join(box.plugin_state, "claude-extra.json")
            first = r.claude_extra(path)
            r.save_spend(path, first)
            self.assertEqual(r.claude_extra(path), first)
            self.assertEqual(first["attemptedAt"], expires_ms / 1000)


class Freshness(unittest.TestCase):
    def test_answers_are_due_slightly_early(self):
        r = remote()
        self.assertEqual(r.still_fresh(30), 24)
        self.assertEqual(r.still_fresh(60), 48)
        self.assertEqual(r.still_fresh(300), 280)


class OpenRouter(unittest.TestCase):
    def keys(self, box, **keys):
        with open(os.path.join(box.config, "omarchy", "agents", "openrouter.json"), "w") as fh:
            json.dump(keys, fh)

    def fake(self, down=False, management_refused=False):
        def get(path, key, kind=dict, *, payload=None):
            if down:
                raise urllib.error.URLError("down")
            if path.startswith("/keys"):
                if management_refused:
                    with http_error(403) as error:
                        raise error
                return [{"usage_daily": 1, "usage_weekly": 2, "usage_monthly": 3},
                        {"usage_daily": 0.5, "usage_weekly": 1, "usage_monthly": 1}] if path.endswith("=0") else []
            if path.startswith("/analytics"):
                raise ValueError("not available")
            if path == "/key":
                return {"usage_daily": 0.83, "usage_weekly": 3.2, "usage_monthly": 6.1,
                        "limit": 20, "limit_remaining": 12, "limit_reset": "monthly"}
            if path == "/credits" and key == "inference":
                return {"total_credits": 50, "total_usage": 37.6}
            with http_error(403) as error:
                raise error
        return get

    def test_no_keys_is_none(self):
        with Sandbox() as box:
            self.assertIsNone(remote().openrouter_live(os.path.join(box.plugin_state, "or.json")))

    def test_management_key_sums_every_key(self):
        with Sandbox() as box:
            self.keys(box, apiKey="inference", managementKey="manager")
            r = remote()
            r.openrouter_get = self.fake()
            result = r.openrouter_live(os.path.join(box.plugin_state, "or.json"))
        self.assertEqual((result["today"], result["month"], result["scope"]), (1.5, 4.0, "account"))
        self.assertEqual(result["remaining"], 12.4)
        self.assertFalse(result["stale"])

    def test_analytics_is_the_primary_account_spend(self):
        with Sandbox() as box:
            self.keys(box, apiKey="inference", managementKey="manager")
            r = remote()
            now = datetime.now(timezone.utc)
            start = now.date().replace(day=1)
            previous = start - timedelta(days=1)

            def get(path, key, kind=dict, *, payload=None):
                if path.startswith("/analytics"):
                    return {"data": [
                        {"date__day": start.isoformat() + "T00:00:00Z", "tokens_total": 100,
                         "total_usage": 2.25},
                        {"date__day": now.date().isoformat() + "T00:00:00Z", "tokens_total": 200,
                         "total_usage": 0.75},
                        {"date__day": previous.isoformat() + "T00:00:00Z", "tokens_total": 50,
                         "total_usage": 3},
                    ], "metadata": {"truncated": False}}
                return self.fake()(path, key, kind, payload=payload)
            r.openrouter_get = get
            result = r.openrouter_live(os.path.join(box.plugin_state, "or.json"))
        self.assertEqual((result["today"], result["month"]), (0.75, 3.0))
        self.assertEqual((result["scope"], result["spendSource"]), ("account", "analytics"))
        week = now.date() - timedelta(days=now.weekday())
        self.assertEqual(result["spendStats"]["week"],
                         0.75 + (2.25 if start >= week else 0.0) + (3.0 if previous >= week else 0.0))

    def test_unavailable_analytics_falls_back_to_key_spend(self):
        with Sandbox() as box:
            self.keys(box, apiKey="inference", managementKey="manager")
            r = remote()
            r.openrouter_get = self.fake()
            result = r.openrouter_live(os.path.join(box.plugin_state, "or.json"))
        self.assertEqual((result["today"], result["month"], result["spendSource"]), (1.5, 4.0, "keys"))

    def test_refused_management_key_falls_back_to_one_key(self):
        with Sandbox() as box:
            self.keys(box, apiKey="inference", managementKey="manager")
            r = remote()
            r.openrouter_get = self.fake(management_refused=True)
            result = r.openrouter_live(os.path.join(box.plugin_state, "or.json"))
        self.assertEqual((result["today"], result["scope"], result["limit"]), (0.83, "key", 20))
        self.assertTrue(result["stale"])

    def test_slow_keys_answer_keeps_account_figures(self):
        with Sandbox() as box:
            self.keys(box, apiKey="inference", managementKey="manager")
            cache = os.path.join(box.plugin_state, "or.json")
            r = remote()
            r.openrouter_get = self.fake()
            good = r.openrouter_live(cache)
            good["fetchedAt"] -= 600
            r.save_spend(cache, good)
            fast = self.fake()

            def slow_keys(path, key, kind=dict, *, payload=None):
                if path.startswith("/keys"):
                    raise TimeoutError("slow")
                return fast(path, key, kind, payload=payload)
            r.openrouter_get = slow_keys
            result = r.openrouter_live(cache)
        self.assertEqual((result["today"], result["month"], result["scope"]), (1.5, 4.0, "account"))
        self.assertNotIn("limit", result)
        self.assertTrue(result["stale"])

    def test_outage_keeps_last_good_answer(self):
        with Sandbox() as box:
            self.keys(box, apiKey="inference", managementKey="manager")
            cache = os.path.join(box.plugin_state, "or.json")
            r = remote()
            r.openrouter_get = self.fake()
            good = r.openrouter_live(cache)
            good["fetchedAt"] -= 600
            r.save_spend(cache, good)
            r.openrouter_get = self.fake(down=True)
            result = r.openrouter_live(cache)
        self.assertTrue(result["ok"] and result["stale"])
        self.assertEqual(result["remaining"], 12.4)


class Gemini(unittest.TestCase):
    def test_project_totals(self):
        r = remote()

        def series(project, token, metric_filter, start, end, group_by):
            if "request_count" in metric_filter:
                return [({"response_code_class": "2xx"}, 30), ({"response_code_class": "4xx"}, 2)]
            if "output_token_count" in metric_filter:
                return [({"model": "flash"}, 100)]
            if "paid_tier_input" in metric_filter:
                # the same count reported once per limit: counted once
                return [({"model": "flash", "limit_name": "PerMinute"}, 250), ({"model": "flash", "limit_name": "PerUser"}, 250)]
            return []
        r.monitoring_series = series
        result = r.gemini_project("proj-abcdef", "token", datetime.now(timezone.utc) - timedelta(hours=1), datetime.now(timezone.utc))
        self.assertEqual((result["requests"], result["errors"]), (32, 2))
        self.assertEqual(result["models"]["flash"], {"in": 250, "out": 100})

    def test_expired_google_sign_in(self):
        with Sandbox() as box:
            r = remote()
            r.gcloud_token = lambda: (None, "Google sign-in expired: run gcloud auth login")
            result = r.gemini_usage(["proj-abcdef"], os.path.join(box.plugin_state, "gemini.json"))
        self.assertFalse(result["ok"])
        self.assertIn("gcloud auth login", result["error"])


class CommandLine(unittest.TestCase):
    def test_missing_key_is_recorded(self):
        with Sandbox() as box:
            import subprocess, sys
            subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(os.path.dirname(__file__)), "remote.py"),
                            "openrouter"], check=True, env=dict(os.environ))
            self.assertTrue(box.read_cache("openrouter-live.json")["missing"])


if __name__ == "__main__":
    unittest.main()
