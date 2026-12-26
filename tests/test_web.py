import base64
import http.client
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import princeton_api as api  # noqa: E402
import watcher  # noqa: E402
import web  # noqa: E402

TOKEN = base64.b64encode(b"bbbbbbbb-1111-2222-3333-444444444444:registrarapi@carbon.super").decode()
FULL = {"course_id": "002054", "capacity": 24, "enrollment": 24, "status": "C", "pu_calc_status": "Closed",
        "seat_status": "Closed"}


class WebTests(unittest.TestCase):
    """A real watcher loop and a real server on a free port, with Princeton and every alert channel replaced."""

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "config.json")
        with open(self.path, "w") as f:
            json.dump({"term": "1274", "targets": {}, "heartbeat_hour": -1, "notify": {},
                       "token": {"source": "registrar", "registrar_token": "old"}}, f)
        self.saved = {n: getattr(api, n) for n in ("fetch_seats", "read_clipboard", "open_in_browser",
                                                   "resolve_course_registrar")}
        self.asked, self.opened = [], []
        api.fetch_seats = lambda tok, term, ids: self.asked.append((tok, term, ids)) or {
            "42263": dict(FULL), "42304": dict(FULL, course_id="004150")}
        api.read_clipboard = lambda: ""
        api.open_in_browser = self.opened.append
        self.w = watcher.Watcher(watcher.load_config(self.path), self.path, self.dir)
        self.srv = web.Server(("127.0.0.1", 0), web.Handler)
        self.srv.watcher = self.w
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.port = self.srv.server_address[1]
        self.loop = threading.Thread(target=self.w.run, daemon=True)
        self.loop.start()
        while not self.w.looping:
            pass

    def tearDown(self):
        self.w.stop = True
        self.loop.join(5)
        self.srv.shutdown()
        self.srv.server_close()
        for n, v in self.saved.items():
            setattr(api, n, v)
        logging.disable(logging.NOTSET)
        shutil.rmtree(self.dir, ignore_errors=True)

    def ask(self, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {web.HEADER: "1"} if headers is None else headers
        if body is None:
            c.request("GET", path, headers=h)
        else:
            c.request("POST", path, body if isinstance(body, str) else json.dumps(body), h)
        r = c.getresponse()
        data = r.read().decode()
        c.close()
        return r, (json.loads(data) if "json" in r.getheader("Content-Type") else data)

    def test_page_is_served_with_its_bookmark_and_policy(self):
        r, page = self.ask("/")
        self.assertEqual(r.status, 200)
        self.assertNotIn("__NONCE__", page)
        self.assertNotIn("__BOOKMARKLET__", page)
        self.assertIn("javascript:(async()=>", page)
        self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"))

    def test_other_websites_cannot_use_it(self):
        self.assertEqual(self.ask("/api/state", headers={"Host": "evil.example"})[0].status, 403)
        self.assertEqual(self.ask("/api/targets", {"term": "1274", "targets": {}}, headers={})[0].status, 403)
        self.assertEqual(self.ask("/api/course?term=1274&code=COS226", headers={})[0].status, 403)
        self.assertEqual(self.ask("/", headers={})[0].status, 200)
        r, _ = self.ask("/api/state")
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")

    def test_state_never_contains_the_token(self):
        self.w.token_source.set_token("very-secret")
        self.assertNotIn("very-secret", json.dumps(self.ask("/api/state")[1]))

    def test_watching_two_courses_starts_at_once_and_is_saved(self):
        self.assertEqual(self.asked, [])  # nothing to watch, nothing asked
        r, _ = self.ask("/api/targets", {"term": "1274", "targets": {
            "42263": {"label": "COS 226 P01", "primary": True, "course_id": "002054"},
            "42304": {"label": "MAT 202 <b>C01", "primary": False, "course_id": "004150"}}})
        self.assertEqual(r.status, 200)
        for _ in range(100):
            s = self.ask("/api/state")[1]
            if all(x["state"] for x in s["sections"]):
                break
        self.assertEqual([x["state"] for x in s["sections"]], ["closed", "closed"])
        self.assertEqual(s["sections"][1]["label"], "MAT 202 bC01")
        self.assertEqual(self.asked[0][1:], ("1274", "002054,004150"))
        self.assertIn("courseid=004150", s["sections"][1]["url"])
        with open(self.path) as f:
            self.assertEqual(set(json.load(f)["targets"]), {"42263", "42304"})
        self.ask("/api/targets", {"term": "1274", "targets": {}})
        self.assertEqual(self.ask("/api/state")[1]["sections"], [])
        self.assertEqual(self.w.state["last_seats"], {})

    def test_bad_requests_are_refused_and_change_nothing(self):
        for body in ({"term": "1274", "targets": {"x": {"course_id": "002054"}}},
                     {"term": "1274", "targets": {"42263": {"course_id": "1&x=2"}}},
                     {"term": "12", "targets": {}}, {"term": "1274", "targets": []}, "not json", "[]"):
            self.assertEqual(self.ask("/api/targets", body)[0].status, 400, body)
        self.assertEqual(self.w.targets, {})
        self.assertEqual(self.ask("/api/nope")[0].status, 404)

    def test_course_search_with_an_expired_token_starts_looking_for_a_new_one(self):
        def refuse(*a):
            raise api.AuthError("no", 401)
        api.resolve_course_registrar = refuse
        self.w.token_source.token = ""  # skips the one-second second try
        r, body = self.ask("/api/course?term=1274&code=COS226")
        self.assertEqual((r.status, body["code"]), (409, "token"))
        self.assertTrue(self.ask("/api/state")[1]["paused_since"])
        self.assertEqual(self.opened, [])  # nothing is watched, so no browser window and no push
        api.read_clipboard = lambda: TOKEN
        for _ in range(400):
            s = self.ask("/api/state")[1]
            if not s["paused_since"]:
                break
            threading.Event().wait(0.02)
        self.assertEqual((s["paused_since"], s["token"]["by"]), (0, "the bookmark"))

    def test_first_run_asks_for_a_token(self):
        self.w.stop = True
        self.loop.join(5)
        self.w.stop, self.w.looping = False, False
        self.w.token_source.set_token("")
        self.loop = threading.Thread(target=self.w.run, daemon=True)
        self.loop.start()
        while not self.w.looping:
            pass
        s = self.ask("/api/state")[1]
        self.assertTrue(s["paused_since"] and s["token"]["missing"])
        self.assertEqual(self.opened, [])

    def test_daily_refresh_reports_to_the_page(self):
        self.assertEqual(self.ask("/api/token", {"token": TOKEN, "by": "the daily refresh"})[1]["result"], "ok")
        s = self.ask("/api/state")[1]
        self.assertTrue(s["refresh"]["ok"])
        self.assertEqual(s["token"]["by"], "the daily refresh")
        self.ask("/api/refresh-failed", {"note": "the page asked for a check"})
        s = self.ask("/api/state")[1]
        self.assertEqual((s["refresh"]["ok"], s["refresh"]["note"]), (False, "the page asked for a check"))
        self.assertEqual(s["history"][0]["title"], "Daily refresh failed")
        self.assertEqual(self.ask("/api/token", {"token": "junk"})[1]["result"], "malformed")

    def test_silence_button_acknowledges_the_alarm(self):
        self.ask("/api/ack", {})
        self.assertTrue(os.path.exists(self.w.notifier.ack_path))


class PortTests(unittest.TestCase):
    def test_a_taken_port_is_tried_again(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        orig, web.RETRY_SECONDS = web.RETRY_SECONDS, 0.02
        try:
            web.start(None, port)
            threading.Event().wait(0.1)
            busy.close()
            for _ in range(100):
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    c.request("GET", "/")
                    self.assertEqual(c.getresponse().status, 200)
                    break
                except OSError:
                    threading.Event().wait(0.02)
            else:
                self.fail("the dashboard never came up")
        finally:
            web.RETRY_SECONDS = orig


class TermTests(unittest.TestCase):
    def test_terms(self):
        import datetime
        d = datetime.date
        self.assertEqual(api.terms_around(d(2026, 12, 25)),
                         [("1272", "Fall 2026"), ("1274", "Spring 2027"), ("1282", "Fall 2027")])
        self.assertEqual(api.terms_around(d(2027, 2, 1))[1], ("1274", "Spring 2027"))
        self.assertEqual(api.terms_around(d(2027, 9, 1))[0], ("1282", "Fall 2027"))


if __name__ == "__main__":
    unittest.main()
