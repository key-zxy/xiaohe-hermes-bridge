import unittest

from bridge.multi_device_session import (
    LEASE_GRANTED, OTHER_DEVICE_RESPONDED, SESSION_ENDED, MultiDeviceCoordinator,
)


class MultiDeviceSessionTest(unittest.TestCase):
    def setUp(self):
        self.t = [100.0]
        self.c = MultiDeviceCoordinator(lease_seconds=8, heartbeat_timeout=5,
                                        now=lambda: self.t[0])
        self.c.register("display", name="音箱")
        self.c.register("tablet", name="手机")

    def test_only_one_device_wins_and_other_is_notified(self):
        a = self.c.wake_candidate("display", wake_id="w1", confidence=.8)
        b = self.c.wake_candidate("tablet", wake_id="w1", confidence=.9)
        self.assertEqual(a.kind, LEASE_GRANTED)
        self.assertEqual(b.kind, OTHER_DEVICE_RESPONDED)
        self.assertEqual(b.owner_device_id, "display")
        self.assertTrue(self.c.state("tablet")["other_device_responding"])

    def test_same_session_is_reused_after_owner_timeout(self):
        a = self.c.wake_candidate("display", wake_id="w1")
        self.t[0] += 9
        self.c.heartbeat("tablet")
        b = self.c.wake_candidate("tablet", wake_id="w2")
        self.assertEqual(b.kind, LEASE_GRANTED)
        self.assertEqual(a.session_id, b.session_id)
        self.assertEqual(self.c.state("tablet")["owner_device_id"], "tablet")

    def test_live_owner_cannot_be_preempted(self):
        a = self.c.wake_candidate("display", wake_id="w1")
        self.t[0] += 6
        self.c.heartbeat("display")
        self.c.heartbeat("tablet")
        b = self.c.wake_candidate("tablet", wake_id="w2")
        self.assertEqual(b.kind, OTHER_DEVICE_RESPONDED)
        self.assertEqual(b.owner_device_id, "display")

    def test_end_broadcasts_and_clears_context(self):
        self.c.wake_candidate("display", wake_id="w1")
        events = self.c.end_conversation(source_device_id="display")
        self.assertEqual({e.kind for e in events}, {SESSION_ENDED})
        self.assertIsNone(self.c.session_id)
        self.assertTrue(any(e.kind == SESSION_ENDED for e in self.c.drain_events("tablet")))


if __name__ == "__main__":
    unittest.main()
