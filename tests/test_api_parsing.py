import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import princeton_api as api  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def load(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


class ParseTests(unittest.TestCase):
    def test_parse_seats_fixture(self):
        seats = api.parse_seats(load("seats_005128.json"))
        self.assertEqual(len(seats), 30)
        c = seats["22731"]
        self.assertEqual((c["capacity"], c["enrollment"], c["pu_calc_status"]), (27, 27, "Closed"))
        self.assertEqual(c["course_id"], "005128")
        self.assertEqual(seats["20624"]["pu_calc_status"], "Open")
        self.assertEqual(seats["22736"]["pu_calc_status"], "Canceled")

    def test_parse_seats_rejects_garbage(self):
        with self.assertRaises(api.ApiError):
            api.parse_seats({"foo": 1})
        self.assertEqual(api.parse_seats({"course": []}), {})

    def test_odd_payloads(self):
        with self.assertRaises(api.ApiError):
            api.parse_seats({"course": [{"course_id": "1", "classes": 5}]})
        self.assertEqual([api._to_int(v) for v in ("24", 24.0, "24.0", "24.5", None, "x", "inf")],
                         [24, 24, 24, None, None, None, None])

    def test_oit_mint_error_kinds(self):
        orig = api._request
        try:
            for status, kind in ((401, api.AuthError), (429, api.ThrottleError), (503, api.ApiError)):
                api._request = lambda *a, **k: (status, "")
                with self.assertRaises(api.ApiError) as cm:
                    api.OITTokenSource("k", "s").get_token()
                self.assertIs(type(cm.exception), kind)
        finally:
            api._request = orig

    def test_parse_sections_fixture(self):
        detail = load("course_details_005128.json")["course_details"]["course_detail"][0]
        secs = api.parse_sections(detail)
        self.assertEqual(len(secs), 30)
        by_section = {s["section"]: s for s in secs}
        self.assertEqual(by_section["C02B"]["class_number"], "22731")
        self.assertEqual(by_section["C02B"]["pattern"], "MWF5")
        self.assertEqual(by_section["L01"]["class_number"], "20620")

    def test_resolve_course_registrar_with_fixtures(self):
        rows = load("classes_1272_catnum103.json")["classes"]["class"]
        detail = load("course_details_005128.json")["course_details"]["course_detail"][0]
        orig_classes, orig_details = api.fetch_classes, api.fetch_course_details
        try:
            api.fetch_classes = lambda token, term, subject=None, catnum=None: rows
            api.fetch_course_details = lambda token, term, course_id: detail
            info = api.resolve_course_registrar("t", "1272", "phy 103")
        finally:
            api.fetch_classes, api.fetch_course_details = orig_classes, orig_details
        self.assertEqual(info["course_id"], "005128")
        self.assertEqual(info["title"], "General Physics I")
        self.assertEqual(len(info["sections"]), 30)

    def test_is_fault(self):
        self.assertTrue(api.is_fault('<ams:fault xmlns:ams="x"><ams:code>900902</ams:code></ams:fault>'))
        self.assertTrue(api.is_fault('  <am:fault><am:code>404</am:code></am:fault>'))
        self.assertFalse(api.is_fault('{"course": []}'))
        self.assertFalse(api.is_fault(""))

    def test_registrar_token_shape(self):
        good = base64.b64encode(b"11111111-2222-3333-4444-555555555555:registrarapi@carbon.super").decode()
        self.assertTrue(api.RegistrarTokenSource.looks_valid(good))
        self.assertTrue(api.RegistrarTokenSource.looks_valid("  " + good + "\n"))
        self.assertFalse(api.RegistrarTokenSource.looks_valid("hello world"))
        self.assertFalse(api.RegistrarTokenSource.looks_valid(base64.b64encode(b"just some other text here ok").decode()))
        self.assertFalse(api.RegistrarTokenSource.looks_valid(""))

    def test_split_course_code(self):
        self.assertEqual(api.split_course_code("PHY103"), ("PHY", "103"))
        self.assertEqual(api.split_course_code("phy 103"), ("PHY", "103"))
        self.assertEqual(api.split_course_code("COS126"), ("COS", "126"))
        with self.assertRaises(ValueError):
            api.split_course_code("1234")

    def test_get_json_error_mapping(self):
        orig = api._request
        try:
            api._request = lambda url, headers=None, data=None, timeout=15: (
                401, '<ams:fault xmlns:ams="http://wso2.org/apimanager/security"><ams:code>900902</ams:code></ams:fault>')
            with self.assertRaises(api.AuthError):
                api.get_json("https://x", "t")
            api._request = lambda url, headers=None, data=None, timeout=15: (
                200, '<ams:fault xmlns:ams="x"><ams:code>900901</ams:code><ams:message>Invalid Credentials</ams:message></ams:fault>')
            with self.assertRaises(api.AuthError):
                api.get_json("https://x", "t")
            api._request = lambda url, headers=None, data=None, timeout=15: (429, "")
            with self.assertRaises(api.ThrottleError):
                api.get_json("https://x", "t")
            api._request = lambda url, headers=None, data=None, timeout=15: (
                200, '<ams:fault xmlns:ams="x"><ams:code>900800</ams:code></ams:fault>')
            with self.assertRaises(api.ThrottleError):
                api.get_json("https://x", "t")
            api._request = lambda url, headers=None, data=None, timeout=15: (200, "not json")
            with self.assertRaises(api.ApiError):
                api.get_json("https://x", "t")
            seen = {}

            def ok(url, headers=None, data=None, timeout=15):
                seen["url"] = url
                seen["auth"] = headers.get("Authorization")
                return 200, '{"course": []}'
            api._request = ok
            self.assertEqual(api.get_json(api.SEATS_URL, "tok", {"term": "1272", "course_ids": "005128", "fmt": "json"}),
                             {"course": []})
            self.assertEqual(seen["auth"], "Bearer tok")
            self.assertIn("term=1272", seen["url"])
            self.assertIn("course_ids=005128", seen["url"])
        finally:
            api._request = orig

    def test_request_wraps_http_client_exceptions(self):
        import http.client
        import urllib.request
        orig = urllib.request.urlopen
        try:
            def boom(req, timeout=None):
                raise http.client.IncompleteRead(b"partial")
            urllib.request.urlopen = boom
            with self.assertRaises(api.ApiError) as cm:
                api._request("https://x")
            self.assertNotIsInstance(cm.exception, api.AuthError)
        finally:
            urllib.request.urlopen = orig

    def test_probe_token_tri_state(self):
        orig = api._request
        try:
            api._request = lambda url, headers=None, data=None, timeout=15: (
                401, '<ams:fault xmlns:ams="x"><ams:code>900901</ams:code></ams:fault>')
            self.assertEqual(api.probe_token("t", "1272", "005128")[0], False)
            api._request = lambda url, headers=None, data=None, timeout=15: (429, "")
            self.assertIsNone(api.probe_token("t", "1272", "005128")[0])

            def down(url, headers=None, data=None, timeout=15):
                raise api.ApiError("network error: timed out")
            api._request = down
            self.assertIsNone(api.probe_token("t", "1272", "005128")[0])
            with open(os.path.join(FIX, "seats_005128.json")) as f:
                body = f.read()
            api._request = lambda url, headers=None, data=None, timeout=15: (200, body)
            self.assertEqual(api.probe_token("t", "1272", "005128"), (True, ""))
        finally:
            api._request = orig

    def test_oit_token_source_mints_and_caches(self):
        orig = api._request
        calls = []
        try:
            def fake(url, headers=None, data=None, timeout=15):
                calls.append((url, headers.get("Authorization"), data))
                return 200, '{"access_token": "abc", "expires_in": 3600}'
            api._request = fake
            src = api.OITTokenSource("key", "secret")
            self.assertEqual(src.get_token(), "abc")
            self.assertEqual(src.get_token(), "abc")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], api.TOKEN_URL)
            self.assertEqual(calls[0][1], "Basic " + base64.b64encode(b"key:secret").decode())
            self.assertEqual(calls[0][2], b"grant_type=client_credentials")
            src.invalidate()
            src.get_token()
            self.assertEqual(len(calls), 2)
        finally:
            api._request = orig


if __name__ == "__main__":
    unittest.main()
