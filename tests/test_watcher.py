import base64
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import princeton_api as api  # noqa: E402
import detector  # noqa: E402
import notify  # noqa: E402
import watcher  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

TOKEN_A = base64.b64encode(b"aaaaaaaa-1111-2222-3333-444444444444:registrarapi@carbon.super").decode()


def seats_fixture():
    with open(os.path.join(FIX, "seats_005128.json")) as f:
        return api.parse_seats(json.load(f))


class FakeNotifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []
        self.only = []
        self.stopped = 0
        self.ack_path = "/nonexistent/ACK"

    def send(self, title, message, priority="default", url=None, speak=None, only=None):
        self.sent.append((title, priority))
        self.only.append(only)
        return {"ntfy": self.ok} if only else {"local_alarm": True, "ntfy": self.ok, "banner": True}

    def alarm_active(self):
        return False

    def stop_alarm(self):
        self.stopped += 1


class WatcherTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.dir, "config.json")
        cfg = {
            "term": "1272", "course_id": "005128", "poll_seconds": 20, "heartbeat_hour": -1,
            "targets": {"22731": {"label": "C02B", "primary": True}, "22730": {"label": "C02A", "primary": False}},
            "token": {"source": "registrar", "registrar_token": "old"},
            "notify": {"ntfy": {"enabled": False}},
        }
        with open(self.cfg_path, "w") as f:
            json.dump(cfg, f)
        self.w = watcher.Watcher(watcher.load_config(self.cfg_path), self.cfg_path, self.dir)
        self.w.notifier = FakeNotifier()
        self.orig_fetch = api.fetch_seats
        self.orig_probe = api.probe_token
        self.orig_clip = api.read_clipboard
        self.orig_open = api.open_in_browser
        api.read_clipboard = lambda: ""
        self.opened = []
        api.open_in_browser = lambda url: self.opened.append(url) or True

    def tearDown(self):
        api.fetch_seats = self.orig_fetch
        api.probe_token = self.orig_probe
        api.read_clipboard = self.orig_clip
        api.open_in_browser = self.orig_open
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_poll_then_open_alerts_once_and_persists(self):
        seats = seats_fixture()
        api.fetch_seats = lambda token, term, cid: seats
        self.assertIsNotNone(self.w.poll_once())
        self.assertEqual(self.w.notifier.sent, [])
        opened = {k: dict(v) for k, v in seats.items()}
        opened["22731"].update({"enrollment": 23, "pu_calc_status": "Open"})
        api.fetch_seats = lambda token, term, cid: opened
        self.w.poll_once()
        self.assertEqual([p for _, p in self.w.notifier.sent], ["urgent"])
        self.w.poll_once()  # within repeat interval: silent
        self.assertEqual(len(self.w.notifier.sent), 1)
        with open(os.path.join(self.dir, "state.json")) as f:
            st = json.load(f)
        self.assertIn("open:22731", st["last_alerts"])
        self.assertEqual(st["last_seats"]["22731"]["enrollment"], 23)

    def test_empty_feed_is_a_failure_not_a_vanish(self):
        api.fetch_seats = lambda token, term, cid: seats_fixture()
        self.w.poll_once()
        api.fetch_seats = lambda token, term, cid: {}
        self.assertIsNone(self.w.poll_once())
        self.assertEqual(self.w.state["consecutive_failures"], 1)
        self.assertEqual(self.w.notifier.sent, [])
        self.assertIn("22731", self.w.state["last_seats"])

    def test_all_channels_failed_queues_and_retries(self):
        self.w.notifier = FakeNotifier(ok=False)
        a = detector.Alert(detector.T2_DROP, "22731", "C02B", "Drop", "msg", "high", "drop:22731:26")
        self.w.dispatch(a, 1000.0)
        self.assertEqual(len(self.w.state["pending"]), 1)
        self.w._retry_pending(1020.0)
        self.assertEqual(len(self.w.state["pending"]), 1)
        self.assertEqual(self.w.notifier.only, [None, notify.REMOTE])  # the retry does not repeat the Mac's noise
        self.w.notifier.ok = True
        self.w._retry_pending(1040.0)
        self.assertEqual(self.w.state["pending"], [])
        self.w.notifier.ok = False
        self.w.state["pending"] = [{"title": "t", "message": "m", "priority": "high", "key": "k", "ts": 0, "tries": 1}]
        self.w._retry_pending(5000.0)  # older than 15 minutes: dropped
        self.assertEqual(self.w.state["pending"], [])

    def test_auth_error_flow_and_config_token_pickup(self):
        def auth_fail(token, term, cid):
            raise api.AuthError("bad", 401, "")
        api.fetch_seats = auth_fail
        api.probe_token = lambda tok, term, cid: (False, "rejected")
        self.assertIsNone(self.w.poll_once())
        self.assertFalse(self.w.state["token_expired_since"])  # one 401 may be a hiccup
        self.assertEqual((self.w.notifier.sent, self.w._next_delay()), ([], 20))
        self.assertIsNone(self.w.poll_once())
        self.assertTrue(self.w.state["token_expired_since"] > 0)
        self.assertEqual([t for t, _ in self.w.notifier.sent], ["Seat watching is PAUSED"])
        self.assertEqual(self.opened, [api.REGISTRAR_PAGE])
        self.assertIsNone(self.w.poll_once())  # no second nag
        self.assertEqual(len(self.w.notifier.sent), 1)
        # user runs --set-token in another process: config.json changes
        with open(self.cfg_path) as f:
            cfg = json.load(f)
        import base64
        new = base64.b64encode(b"11111111-2222-3333-4444-555555555555:registrarapi@carbon.super").decode()
        cfg["token"]["registrar_token"] = new
        with open(self.cfg_path, "w") as f:
            json.dump(cfg, f)
        api.probe_token = lambda tok, term, cid: (True, "")
        self.assertTrue(self.w._try_config_token())
        self.assertEqual(self.w.token_source.token, new)
        self.assertEqual(self.w.state["token_expired_since"], 0)
        self.assertEqual([t for t, _ in self.w.notifier.sent][-1], "Token refreshed")

    def test_inconclusive_probe_does_not_blacklist(self):
        import base64
        cand = base64.b64encode(b"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee:registrarapi@carbon.super").decode()
        api.probe_token = lambda tok, term, cid: (None, "network error")
        self.assertFalse(self.w._adopt_candidate(cand, "test"))
        self.assertGreater(self.w._skip_until.pop(cand), 0)  # retried later, not refused
        api.probe_token = lambda tok, term, cid: (False, "invalid")
        self.assertFalse(self.w._adopt_candidate(cand, "test"))
        self.assertIn(cand, self.w._skip_until)
        api.probe_token = lambda tok, term, cid: (True, "")
        self.assertFalse(self.w._adopt_candidate(cand, "test"))  # refused a moment ago: not retried yet

    def _auth_fail(self, *a):
        raise api.AuthError("bad", 401, "")

    def test_dead_token_backs_off_and_reminds_without_spamming(self):
        api.fetch_seats = self._auth_fail
        real, clock = watcher.time.time, [1000000.0]
        watcher.time.time = lambda: clock[0]
        try:
            polls = 0
            while clock[0] < 1000000.0 + 24 * 3600:
                self.w.poll_once()
                polls += 1
                clock[0] += self.w._next_delay()
        finally:
            watcher.time.time = real
        self.assertLessEqual(polls, 98)  # was 4320 a day at 20 s
        titles = [t for t, _ in self.w.notifier.sent]
        self.assertEqual(set(titles), {"Seat watching is PAUSED"})  # no separate "Watcher blind" stream
        self.assertTrue(10 <= len(titles) <= 12, len(titles))
        self.assertEqual(len(self.opened), 1)

    def test_new_token_restores_the_normal_interval(self):
        api.fetch_seats = self._auth_fail
        self.w.poll_once()
        self.w.poll_once()
        self.assertEqual(self.w._next_delay(), watcher.EXPIRED_RETRY_SECONDS)
        api.probe_token = lambda tok, term, cid: (True, "")
        self.assertEqual(self.w.set_registrar_token("fresh"), "ok")
        self.assertEqual(self.w._next_delay(), 20)
        api.fetch_seats = lambda token, term, cid: seats_fixture()
        self.w.poll_once()
        self.assertEqual(self.w._next_delay(), 20)

    def test_network_errors_keep_polling_at_full_speed(self):
        def down(*a):
            raise api.ApiError("network error")
        api.fetch_seats = down
        for _ in range(12):
            self.w.poll_once()
        self.assertEqual(self.w._next_delay(), 20)
        self.assertEqual([t for t, _ in self.w.notifier.sent], ["Watcher blind"])

    def test_throttling_backs_off_then_recovers(self):
        def slow(*a):
            raise api.ThrottleError("throttled", 429)
        api.fetch_seats = slow
        delays = []
        for _ in range(6):
            self.w.poll_once()
            delays.append(self.w._next_delay())
        self.assertEqual(delays, [20, 40, 80, 160, 300, 300])
        api.fetch_seats = lambda token, term, cid: seats_fixture()
        self.w.poll_once()
        self.assertEqual(self.w._next_delay(), 20)

    def test_resolve_errors_are_one_line(self):
        def resolve(code):
            with self.assertRaises(SystemExit) as cm:
                watcher.main(["--config", self.cfg_path, "--resolve", code])
            return str(cm.exception)
        asked, orig = [], api._request
        api._request = lambda url, *a, **k: asked.append(url) or (401, "")
        try:
            self.assertIn("expected a course code", resolve("1234"))
            self.assertEqual(asked, [])
            self.assertIn("could not look up PHY103", resolve("PHY103"))
        finally:
            api._request = orig

    def test_interval_override_not_persisted(self):
        seen = []
        api.probe_token = lambda tok, term, cid: (True, "")

        def fake_run(w):
            seen.append(w.interval)
            w.set_registrar_token("fresh")  # rewrites config.json
        orig, watcher.Watcher.run = watcher.Watcher.run, fake_run
        handlers = [(s, signal.getsignal(s)) for s in (signal.SIGTERM, signal.SIGINT)]
        try:
            self.assertEqual(watcher.main(["--config", self.cfg_path, "--interval", "45"]), 0)
        finally:
            watcher.Watcher.run = orig
            for sig, h in handlers:
                signal.signal(sig, h)
        self.assertEqual(seen, [45])
        with open(self.cfg_path) as f:
            cfg = json.load(f)
        self.assertEqual((cfg["poll_seconds"], cfg["token"]["registrar_token"]), (20, "fresh"))

    # ---- waiting for a token, on a fake clock
    def _paused(self, on_tick):
        """Run _sleep(900) in the expired state on a fake clock; on_tick(n) runs before the nth nap. -> seconds slept"""
        t0 = 2000000.0
        self.w.state["token_expired_since"] = t0 - 10
        self.w.state["health"] = {"token": {"tried": t0 - 10, "undelivered": False}}
        clock, naps = [t0], []

        def nap(s):
            naps.append(s)
            on_tick(len(naps))
            clock[0] += s
        real = watcher.time
        watcher.time = types.SimpleNamespace(time=lambda: clock[0], sleep=nap)
        try:
            self.w._sleep(900)
        finally:
            watcher.time = real
        return clock[0] - t0

    def _save_token(self, tok, saved_at=0):
        with open(self.cfg_path) as f:
            cfg = json.load(f)
        cfg["token"] = {"source": "registrar", "registrar_token": tok, "saved_at": saved_at}
        with open(self.cfg_path, "w") as f:
            json.dump(cfg, f)

    def test_pause_ends_within_seconds_of_a_new_token(self):
        api.probe_token = lambda tok, term, cid: (tok == TOKEN_A, "")
        self.assertLessEqual(self._paused(lambda n: n == 2 and self._save_token(TOKEN_A)), 15)
        self.assertEqual(self.w.state["token_expired_since"], 0)
        self.w.token_source.set_token("old")
        self._save_token("old")

        def copy(n):
            if n == 2:
                api.read_clipboard = lambda: TOKEN_A
        self.assertLessEqual(self._paused(copy), 15)
        self.assertEqual(self.w.token_source.token, TOKEN_A)

    def test_unverifiable_token_is_probed_with_growing_gaps(self):
        probes = []
        api.probe_token = lambda tok, term, cid: (probes.append(tok), (None, "throttled"))[1]
        api.read_clipboard = lambda: TOKEN_A
        self._save_token(TOKEN_A)
        self.assertEqual(self._paused(lambda n: None), 900)
        self.assertLessEqual(len(probes), 7)  # was 362

    def test_set_token_works_for_a_token_refused_before(self):
        self.w.token_source.set_token(TOKEN_A)
        api.probe_token = lambda tok, term, cid: (False, "refused")
        self._save_token(TOKEN_A)
        self.assertEqual(self._paused(lambda n: None), 900)

        def verified(n):
            if n == 2:
                api.probe_token = lambda tok, term, cid: (True, "")
                self._save_token(TOKEN_A, saved_at=2000005.0)
        self.assertLessEqual(self._paused(verified), 15)

    def test_failed_pause_push_is_retried_every_minute(self):
        self.w.notifier.ok = False
        api.fetch_seats = self._auth_fail
        self.w.poll_once()
        self.w.poll_once()
        self.assertEqual(len(self.w.notifier.sent), 1)
        h = self.w.state["health"]["token"]
        self.assertTrue(h["undelivered"])
        self.w._remind_token(h["tried"] + 30)
        self.assertEqual(len(self.w.notifier.sent), 1)
        self.w.notifier.ok = True
        self.w._remind_token(h["tried"] + 61)
        self.w._remind_token(h["tried"] + 200)
        self.assertEqual(self.w.notifier.only, [None, notify.REMOTE])

    def test_errors_while_paused_do_not_kill_the_watcher(self):
        def boom():
            raise RuntimeError("boom")
        api.read_clipboard = boom
        with open(self.cfg_path, "w") as f:
            f.write('{"token": "abc"}')
        self.assertEqual(self._paused(lambda n: None), 900)

    def test_token_still_used_when_it_cannot_be_saved(self):
        def full(*a):
            raise OSError("disk full")
        api.probe_token = lambda tok, term, cid: (True, "")
        orig, watcher.save_config = watcher.save_config, full
        try:
            self.assertEqual(self.w.set_registrar_token(TOKEN_A), "ok")
        finally:
            watcher.save_config = orig
        self.assertEqual(self.w.token_source.token, TOKEN_A)
        self.assertIsNotNone(self.w.save_error)

    # ---- alerts
    def _seats(self, **changes):
        seats = {k: dict(v) for k, v in seats_fixture().items()}
        seats["22731"].update(changes)
        api.fetch_seats = lambda token, term, cid: seats

    def test_failed_push_is_retried_even_though_the_mac_made_noise(self):
        self._seats()
        self.w.poll_once()
        self.w.notifier.ok = False
        self._seats(enrollment=20, pu_calc_status="Open")
        self.w.poll_once()
        self.assertEqual([p["key"] for p in self.w.state["pending"]], ["open:22731"])
        self.w.notifier.ok = True
        self.w.poll_once()
        self.assertEqual(self.w.state["pending"], [])
        self.assertEqual(self.w.notifier.only[-1], notify.REMOTE)

    def test_queued_opening_is_dropped_once_the_seat_is_gone(self):
        self.w.notifier.ok = False
        self._seats(enrollment=20, pu_calc_status="Open")
        self.w.poll_once()
        self.w.notifier.ok = True
        self.w.notifier.sent = []
        self._seats()
        self.w.poll_once()
        self.assertEqual([t for t, _ in self.w.notifier.sent], ["Seat gone: C02B"])
        self.assertGreater(self.w.notifier.stopped, 0)

    def test_opening_is_listed_once_and_marked_delivered_after_a_retry(self):
        self.w.notifier.ok = False
        self._seats(enrollment=20, pu_calc_status="Open")
        self.w.poll_once()
        self.assertFalse(self.w.state["history"][-1]["ok"])
        self.w.notifier.ok = True
        self.w.t1_repeat = 0
        for _ in range(3):
            self.w.poll_once()
        lines = [h for h in self.w.state["history"] if h["kind"] == detector.T1_OPEN]
        self.assertEqual([h["ok"] for h in lines], [True])

    def test_second_expiry_after_a_false_one_is_announced_at_once(self):
        api.fetch_seats = self._auth_fail
        self.w.poll_once()
        self.w.poll_once()
        self._seats()
        self.w.poll_once()
        api.fetch_seats = self._auth_fail
        self.w.poll_once()
        self.w.poll_once()
        self.assertEqual([t for t, _ in self.w.notifier.sent], ["Seat watching is PAUSED"] * 2)

    def test_second_cancellation_is_reported_again(self):
        for status in ("Closed", "Canceled", "Closed", "Canceled"):
            self._seats(pu_calc_status=status)
            self.w.poll_once()
        self.assertEqual([t for t, _ in self.w.notifier.sent].count("Section canceled: C02B"), 2)

    def test_blind_alert_comes_within_minutes_despite_backoff(self):
        def slow(*a):
            raise api.ThrottleError("throttled", 429)
        api.fetch_seats = slow
        clock, real = [3000000.0], watcher.time
        watcher.time = types.SimpleNamespace(time=lambda: clock[0])
        try:
            while not self.w.notifier.sent:
                self.w.poll_once()
                sent_at = clock[0]
                clock[0] += self.w._next_delay()
        finally:
            watcher.time = real
        self.assertLessEqual(sent_at - 3000000.0, 300)  # was 1800

    def test_missing_config_is_a_clean_error(self):
        with self.assertRaises(SystemExit) as cm:
            watcher.load_config(os.path.join(self.dir, "nope.json"))
        self.assertIn("cp config.example.json", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
