import unittest

from app.services.signup_stall import SignupStallTracker


class SignupStallTests(unittest.TestCase):
    def test_reload_then_stop_only_after_another_timeout(self):
        tracker = SignupStallTracker(timeout=10)
        self.assertIsNone(tracker.check("quiz", 0))
        self.assertIsNone(tracker.check("quiz", 9))
        self.assertEqual(tracker.check("quiz", 10), "reload")
        self.assertIsNone(tracker.check("quiz", 19))
        self.assertEqual(tracker.check("quiz", 20), "stop")

    def test_new_stage_gets_its_own_retry(self):
        tracker = SignupStallTracker(timeout=10)
        tracker.check("login", 0)
        self.assertEqual(tracker.check("login", 10), "reload")
        self.assertIsNone(tracker.check("quiz", 11))
        self.assertEqual(tracker.check("quiz", 21), "reload")

    def test_explicit_retry_is_bounded(self):
        tracker = SignupStallTracker()
        self.assertTrue(tracker.retry("login-restarts"))
        self.assertFalse(tracker.retry("login-restarts"))
