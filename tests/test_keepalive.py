"""keepalive.py: renewing sign-ins through stand-in CLIs."""
import json
import os
import time
import unittest
from unittest import mock

from helpers import Sandbox, load


class Keep(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox().__enter__()
        self.addCleanup(self.box.__exit__, None, None, None)
        self.home = os.path.join(self.box.dir.name, "home")
        self.bin = os.path.join(self.box.dir.name, "bin")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(self.bin)
        os.makedirs(self.box.plugin_state)
        env = mock.patch.dict(os.environ, {"HOME": self.home, "PATH": self.bin + ":/usr/bin:/bin"})
        env.start()
        self.addCleanup(env.stop)
        self.keep = load("keepalive")
        self.state = os.path.join(self.box.plugin_state, "keepalive.json")
        self.calls = os.path.join(self.box.dir.name, "calls")
        self.script("omarchy-agent-usage-update", 'echo "update $*" >>"%s"' % self.calls)

    def script(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as fh:
            fh.write("#!/bin/bash\n" + body + "\n")
        os.chmod(path, 0o755)

    def sign_in(self, seconds, **extra):
        path = os.path.join(self.home, ".claude", ".credentials.json")
        with open(path, "w") as fh:
            json.dump({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r",
                                         "expiresAt": int((time.time() + seconds) * 1000), **extra}}, fh)
        return path

    def renewing_claude(self):
        fresh = int((time.time() + 8 * 3600) * 1000)
        self.script("claude", 'echo "claude $* [$CLAUDE_CONFIG_DIR]" >>"%s"\n' % self.calls
                    + """echo '{"claudeAiOauth":{"accessToken":"b","refreshToken":"s","expiresAt":%d}}' >"$HOME/.claude/.credentials.json" """ % fresh)

    def logged(self):
        try:
            with open(self.calls) as fh:
                return fh.read().splitlines()
        except OSError:
            return []

    def test_fresh_sign_in_is_left_alone(self):
        self.sign_in(3600)
        self.renewing_claude()
        self.assertEqual(self.keep.keep(self.state), [])
        self.assertEqual(self.logged(), [])

    def test_lapsing_sign_in_is_renewed_and_collected(self):
        self.sign_in(60)
        self.renewing_claude()
        self.assertEqual(self.keep.keep(self.state), ["claude"])
        self.assertEqual(self.logged(), ["claude -p /usage --no-session-persistence --strict-mcp-config []", "update claude"])

    def test_failed_renewal_backs_off_until_the_sign_in_changes(self):
        self.sign_in(-60)
        self.script("claude", 'echo claude >>"%s"' % self.calls)
        for _ in range(3):
            self.assertEqual(self.keep.keep(self.state), [])
        self.assertEqual(self.logged(), ["claude"])
        time.sleep(0.02)
        self.sign_in(-30)
        self.keep.keep(self.state)
        self.assertEqual(self.logged(), ["claude", "claude"])

    def test_expired_refresh_token_is_not_tried(self):
        self.sign_in(-60, refreshTokenExpiresAt=int((time.time() - 1) * 1000))
        self.renewing_claude()
        self.keep.keep(self.state)
        self.assertEqual(self.logged(), [])

    def test_paused_record_with_a_fresh_token_is_collected_once(self):
        self.sign_in(3600)
        self.box.write_record("claude", {"usageStatusText": "Limits paused"})
        self.keep.keep(self.state)
        self.keep.keep(self.state)
        self.assertEqual(self.logged(), ["update claude"])

    def test_dispatcher_is_skipped(self):
        dispatchers = os.path.join(self.box.dir.name, "omarchy", "agent-accounts", "bin")
        os.makedirs(dispatchers)
        with open(os.path.join(dispatchers, "claude"), "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(os.path.join(dispatchers, "claude"), 0o755)
        self.script("claude", "true")
        os.environ["PATH"] = dispatchers + ":" + os.environ["PATH"]
        self.assertEqual(self.keep.find_cli("claude"), os.path.join(self.bin, "claude"))


if __name__ == "__main__":
    unittest.main()
