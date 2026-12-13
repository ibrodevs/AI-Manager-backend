"""Unit gates for private paired staging; no DNS, TLS credentials or remote requests."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import retention_check, review
else:
    import retention_check, review


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.root = Path(self.sandbox.name).resolve()
        self.config = self.root / "candidate.json"
        self.raw = dict(frontendCheckout=str(self.root / "web"), frontendCommit="1"*40, backendCommit="2"*40,
                        origin="https://127.0.0.1:13443", privateBind="127.0.0.1", tlsDirectory=str(self.root / "tls"),
                        ledger=str(self.root / "pair.jsonl"))
        self.config.write_text(json.dumps(self.raw))
        self.c = review.load(self.config)
        self.api = dict(status="ready", backendCommit="2"*40, audioStorageEnabled=False, providersConfigured=False,
                        checks={k: "ok" for k in ("database", "tenantDatabase", "cache", "releaseIdentity")})
        self.web = dict(status="ready", backendReady=True, frontendCommit="1"*40, backendCommit="2"*40,
                        pairStatus="matched")

    def sample(self, **changes):
        base = dict(scope=review.scope(self.c), minute=10, ok=True, api=True, pair=True,
                    frontendCommit=self.c["frontendCommit"], backendCommit=self.c["backendCommit"])
        return json.dumps({**base, **changes}) + "\n"

    def test_reject_unpinned_or_nonprivate_config(self):
        for key, value in (("frontendCommit", "main"), ("backendCommit", "abcdef"),
                           ("privateBind", "0.0.0.0"), ("privateBind", "8.8.8.8"),
                           ("origin", "http://127.0.0.1:13443"), ("origin", "https://127.0.0.1:13443/"),
                           ("origin", "https://a@review.example.org:13443"), ("origin", "https://www.example.invalid:13443"),
                           ("tlsDirectory", str(self.root / "web/tls")), ("ledger", str(self.root / "tls/history"))):
            with self.subTest(key=key, value=value):
                self.config.write_text(json.dumps({**self.raw, key: value}))
                with self.assertRaises(ValueError):
                    review.load(self.config)

    def test_web_never_inherits_provider_env(self):
        with patch.dict(os.environ, {"DATABASE_URL": "not-a-dsn", "LLM_PROVIDER": "anthropic",
                                    "ALLOW_MOCK_AUTH": "1", "NODE_TLS_REJECT_UNAUTHORIZED": "0"}):
            env = review.web_environment(self.c)
        self.assertNotIn("DATABASE_URL", env)
        self.assertNotIn("NODE_TLS_REJECT_UNAUTHORIZED", env)
        self.assertEqual((env["LLM_PROVIDER"], env["ALLOW_MOCK_AUTH"], env["DATA_SOURCE"]), ("none", "0", "django"))
        self.assertEqual(env["REQUIRE_RELEASE_IDENTITY"], "1")
        self.assertEqual(env["EXPECTED_BACKEND_COMMIT"], "2"*40)

    def test_neither_half_can_claim_full_readiness(self):
        def check(api, web):
            return review.check_pair(self.c, lambda host, port, *_: api if port == 18443 else web)["ok"]
        self.assertTrue(check(self.api, self.web))
        for key, value in (("providersConfigured", True), ("audioStorageEnabled", True),
                           ("backendCommit", "3"*40), ("checks", {})):
            with self.subTest(key=key):
                self.assertFalse(check({**self.api, key: value}, self.web))
        for key in self.api["checks"]:
            self.assertFalse(check({**self.api, "checks": {**self.api["checks"], key: "error"}}, self.web))
        for key, value in (("pairStatus", "mismatch"), ("frontendCommit", None),
                           ("backendReady", False), ("backendCommit", "3"*40)):
            self.assertFalse(check(self.api, {**self.web, key: value}))
        def outage(*args):
            raise TimeoutError
        self.assertFalse(review.check_pair(self.c, outage)["ok"])

    def test_probe_only_uses_the_chosen_private_interface(self):
        calls = []
        def record(host, port, path, ca, bind):
            calls.append((host, port, bind))
            return self.web if port == 13443 else self.api
        c = {**self.c, "origin": "https://review.host.test:13443", "privateBind": "10.20.30.40"}
        self.assertTrue(review.check_pair(c, record)["ok"])
        self.assertEqual(calls, [("127.0.0.1", 18443, "127.0.0.1"), ("review.host.test", 13443, "10.20.30.40")])

    def test_missing_minutes_fail_and_bad_retries_are_not_hidden(self):
        history = [self.sample(), self.sample(ok=False, pair=False), self.sample(), self.sample(minute=11),
                   self.sample(minute=12, backendCommit="3"*40), self.sample(minute=13)]
        r = review.summarize(self.c, history, end_min=13)
        self.assertEqual((r["observedMinutes"], r["healthyMinutes"], r["wrongPairMinutes"]), (3, 1, 1))
        self.assertEqual(r["missingMinutes"], 43197)
        self.assertEqual(r["status"], "incomplete")
        self.assertFalse(r["externalSlaVerified"])
        with self.assertRaises(ValueError):
            review.summarize(self.c, [self.sample(scope="other")], end_min=13)
        with self.assertRaises(ValueError):
            review.summarize(self.c, [self.sample(ok=True, pair=False)], end_min=13)

    def test_threshold_uses_complete_period(self):
        def report(failed):
            return review.summarize(self.c, (self.sample(minute=i, api=i>=failed, ok=i>=failed)
                                              for i in range(review.WINDOW)), end_min=review.WINDOW)
        self.assertEqual(report(216)["status"], "target_met")
        self.assertEqual(report(217)["status"], "below_target")

    def test_retention_health_current_past_future_and_invalid(self):
        marker = self.root / "heartbeat"
        self.assertFalse(retention_check.fresh(marker, 20000))
        for sample, expected in (("bad", False), ("20001", False), ("12799", False),
                                 ("12800", True), ("20000", True), ("1"*40, False)):
            with self.subTest(sample=sample):
                marker.write_text(sample)
                self.assertEqual(retention_check.fresh(marker, 20000), expected)
        marker.write_text("20000")
        symlink = self.root / "other"
        symlink.symlink_to(marker)
        self.assertFalse(retention_check.fresh(symlink, 20000))

    def test_no_insecure_or_redirected_ledger(self):
        path = self.c["ledger"]
        with review.ledger_file(self.c, append=True) as f:
            f.write(self.sample())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            review.ledger_file(self.c, append=True)
        path.chmod(0o600)
        other = self.root / "other"
        other.symlink_to(path)
        with self.assertRaises(OSError):
            review.ledger_file({**self.c, "ledger": other}, append=True)
        self.assertEqual(len(path.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
