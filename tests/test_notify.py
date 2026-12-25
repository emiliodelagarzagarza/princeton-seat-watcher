import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notify  # noqa: E402


class NotifyTests(unittest.TestCase):
    """Playback, banners and pushes are replaced, so running these is silent."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.played, self.scripts = [], []
        self.orig = notify._run_until, notify._run

        def play(cmd, timeout, should_stop, poll=0.3):
            self.played.append(cmd[-1])
            time.sleep(0.02)
        notify._run_until = play
        notify._run = lambda cmd, timeout=60: self.scripts.append(cmd[-1]) or type("R", (), {"returncode": 0})
        self.n = notify.Notifier({"local_alarm": {"enabled": True, "max_seconds": 30}, "banner": {"enabled": True}},
                                 self.dir)

    def tearDown(self):
        self.n.stop_alarm()
        self.n.wait_alarm(5)
        notify._run_until, notify._run = self.orig
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_delivered_means_the_push_arrived(self):
        self.assertFalse(notify.delivered({"local_alarm": True, "banner": True, "ntfy": False}))
        self.assertTrue(notify.delivered({"ntfy": False, "email": True}))
        self.assertTrue(notify.delivered({"local_alarm": True, "banner": False}))
        self.assertFalse(notify.delivered({"banner": False}))
        self.assertTrue(notify.delivered({}))

    def test_ack_with_nothing_ringing_mutes_alarm_but_not_later_sounds(self):
        self.n.ack()
        self.n.send("t", "m", "urgent", speak="seat open")
        self.assertFalse(self.n.alarm_active())
        self.assertFalse(os.path.exists(self.n.ack_path))
        self.n.send("t", "m", "high", speak="alt open")
        self.n.wait_alarm(5)
        self.assertIn("alt open", self.played)

    def test_old_ack_does_not_mute_a_new_alarm(self):
        self.n.ack()
        os.utime(self.n.ack_path, (time.time() - 5000,) * 2)
        self.n.send("t", "m", "urgent", speak="seat open")
        self.assertTrue(self.n.alarm_active())

    def test_ack_stops_and_mutes_a_ringing_alarm(self):
        self.n.send("t", "m", "urgent", speak="seat open")
        self.n.ack()
        self.n.wait_alarm(5)
        self.assertFalse(self.n.alarm_active())
        self.n.send("t", "m", "urgent", speak="seat open")
        self.assertFalse(self.n.alarm_active())

    def test_ringing_alarm_switches_to_the_newest_opening(self):
        self.n.send("t", "m", "urgent", speak="first")
        self.n.send("t", "m", "urgent", speak="second")
        self.assertEqual(self.n._alarm.phrase, "second")

    def test_health_messages_are_silent(self):
        self.n.send("Seat watching is PAUSED", "m", "high")
        self.n.wait_alarm(5)
        self.assertEqual(self.played, [])
        self.assertNotIn("sound name", self.scripts[-1])
        self.n.send("open", "m", "urgent", speak="seat open")
        self.assertIn("sound name", self.scripts[-1])


if __name__ == "__main__":
    unittest.main()
