#!/usr/bin/env python3
"""Princeton seat-data client. Standard library only (Python 3.9+).

Endpoints, verified live on 2026-12-25 (except the two that need OIT keys, which are untested):
  GET  https://api.princeton.edu/student-app/courses/seats?term=&course_ids=&fmt=json
       -> {"course":[{"course_id","classes":[{"class_number","capacity","enrollment",
                      "status","pu_calc_status","seat_status"}]}]}   (numbers are strings)
  GET  https://api.princeton.edu/registrar/course-offerings/1.0.7/classes/{term}
         ?subjects_count=1&subjects=PHY&catnum=103            (catalog rows, no seat data)
  GET  https://api.princeton.edu/registrar/course-offerings/1.0.7/course-details?term=&course_id=
       -> course_details.course_detail[0].course_sections.course_section[]  (section -> class_number)
  GET  https://api.princeton.edu/student-app/1.0.3/courses/courses?term=&subject=&catnum=%20103&fmt=json
       (only with OIT keys)
  POST https://api.princeton.edu:443/token   grant_type=client_credentials   (only with OIT keys)

Two token sources:
  RegistrarTokenSource  the public token the registrar's own website embeds in
                        https://registrar.princeton.edu/course-offerings (drupalSettings.ps_registrar.apiToken).
                        Rotates roughly daily; the user copies a fresh one from their browser.
  OITTokenSource        OAuth2 client-credentials keys from the OIT API Store (auto-refresh).
"""
import base64
import http.client
import json
import logging
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("api")

SEATS_URL = "https://api.princeton.edu/student-app/courses/seats"
STUDENT_APP_BASE = "https://api.princeton.edu/student-app/1.0.3"
REGISTRAR_BASE = "https://api.princeton.edu/registrar/course-offerings/1.0.7"
TOKEN_URL = "https://api.princeton.edu:443/token"
PROBE_COURSE = "002054"  # COS 226: any course that always exists, for checking a token when none is watched
REGISTRAR_PAGE = "https://registrar.princeton.edu/course-offerings"
TIMEOUT = 15
USER_AGENT = "personal-seat-watcher/1.0"

# WSO2 gateway fault codes that mean "your token is bad", not "the API is down".
AUTH_FAULT_CODES = ("900901", "900902", "900903", "900904", "900905", "900908")
THROTTLE_FAULT_CODES = ("900800", "900801", "900802", "900803")


class ApiError(Exception):
    def __init__(self, message, status=None, body=""):
        super().__init__(message)
        self.status = status
        self.body = body or ""


class ThrottleError(ApiError):
    """The gateway asked us to slow down."""


class AuthError(ApiError):
    """Token missing / invalid / expired. Caller should refresh the token."""


def is_fault(body):
    s = (body or "").lstrip()
    return s.startswith("<ams:fault") or s.startswith("<am:fault")


def _request(url, headers=None, data=None, timeout=TIMEOUT):
    """Return (status, body_text). HTTP errors are returned, not raised; network errors raise ApiError."""
    req = urllib.request.Request(url, data=data, headers=headers or {})
    req.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise ApiError("network error: %s" % e)


def get_json(url, token, params=None):
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    status, body = _request(url, {"Authorization": "Bearer " + token, "Accept": "application/json"})
    if status == 401 or (is_fault(body) and any(c in body for c in AUTH_FAULT_CODES)):
        raise AuthError("auth rejected (HTTP %s): %s" % (status, body[:200]), status, body)
    if status == 429 or (is_fault(body) and any(c in body for c in THROTTLE_FAULT_CODES)):
        raise ThrottleError("throttled (HTTP %s): %s" % (status, body[:200]), status, body)
    if status != 200:
        raise ApiError("HTTP %s: %s" % (status, body[:200]), status, body)
    if is_fault(body):
        raise ApiError("gateway fault: %s" % body[:200], status, body)
    try:
        return json.loads(body)
    except ValueError:
        raise ApiError("non-JSON body: %s" % body[:200], status, body)


# ----------------------------------------------------------------------------- token sources

class TokenSource:
    name = "base"

    def get_token(self):
        raise NotImplementedError

    def invalidate(self):
        pass


class RegistrarTokenSource(TokenSource):
    name = "registrar"

    def __init__(self, token):
        self.token = (token or "").strip()
        self.expired = False

    def get_token(self):
        if not self.token:
            raise AuthError("no registrar token configured (run: python3 watcher.py --set-token)")
        return self.token

    def invalidate(self):
        self.expired = True

    def set_token(self, token):
        self.token = (token or "").strip()
        self.expired = False

    @staticmethod
    def looks_valid(s):
        """True if s is shaped like the registrar site's token: base64 of '<uuid>:registrarapi@carbon.super'."""
        s = (s or "").strip()
        if not (40 <= len(s) <= 300) or any(ch.isspace() for ch in s):
            return False
        try:
            raw = base64.b64decode(s, validate=True).decode("utf-8", "replace")
        except Exception:
            return False
        return ":" in raw and "carbon.super" in raw


class OITTokenSource(TokenSource):
    name = "oit"

    def __init__(self, consumer_key, consumer_secret):
        self.consumer_key = (consumer_key or "").strip()
        self.consumer_secret = (consumer_secret or "").strip()
        self.access_token = None
        self.expires_at = 0.0

    def get_token(self):
        if not self.consumer_key or not self.consumer_secret:
            raise AuthError("OIT consumer_key/consumer_secret not configured")
        if self.access_token and time.time() < self.expires_at - 30:
            return self.access_token
        self._mint()
        return self.access_token

    def invalidate(self):
        self.access_token = None
        self.expires_at = 0.0

    def _mint(self):
        basic = base64.b64encode(("%s:%s" % (self.consumer_key, self.consumer_secret)).encode("utf-8")).decode("ascii")
        status, body = _request(
            TOKEN_URL,
            {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded",
             "Accept": "application/json"},
            data=b"grant_type=client_credentials",
        )
        if status != 200:
            kind = {400: AuthError, 401: AuthError, 403: AuthError, 429: ThrottleError}.get(status, ApiError)
            raise kind("token mint failed (HTTP %s): %s" % (status, body[:200]), status, body)
        try:
            j = json.loads(body)
            self.access_token = j["access_token"]
        except (ValueError, KeyError):
            raise AuthError("token mint returned no access_token: %s" % body[:200], status, body)
        self.expires_at = time.time() + int(j.get("expires_in", 3600) or 3600)
        log.info("minted OIT access token, expires in %ss", int(self.expires_at - time.time()))


# ----------------------------------------------------------------------------- seats

def _to_int(v):
    try:
        f = float(str(v).strip())
        return int(f) if f.is_integer() else None
    except (TypeError, ValueError, OverflowError):
        return None


def fetch_seats_raw(token, term, course_ids):
    return get_json(SEATS_URL, token, {"term": str(term), "course_ids": str(course_ids), "fmt": "json"})


def parse_seats(raw):
    """-> {class_number: {course_id, capacity, enrollment, status, pu_calc_status, seat_status}}"""
    courses = raw.get("course") if isinstance(raw, dict) else None
    if not isinstance(courses, list):
        raise ApiError("unexpected seats payload: %s" % json.dumps(raw)[:200])
    out = {}
    for course in courses:
        if not isinstance(course, dict):
            continue
        cid = str(course.get("course_id", "")).strip()
        classes = course.get("classes") or []
        if not isinstance(classes, list):
            raise ApiError("unexpected seats payload: %s" % json.dumps(raw)[:200])
        for c in classes:
            if not isinstance(c, dict):
                continue
            cn = str(c.get("class_number", "")).strip()
            if not cn:
                continue
            out[cn] = {
                "course_id": cid,
                "capacity": _to_int(c.get("capacity")),
                "enrollment": _to_int(c.get("enrollment")),
                "status": str(c.get("status") or ""),
                "pu_calc_status": str(c.get("pu_calc_status") or ""),
                "seat_status": str(c.get("seat_status") or ""),
            }
    return out


def fetch_seats(token, term, course_ids):
    return parse_seats(fetch_seats_raw(token, term, course_ids))


def probe_token(token, term, course_id):
    """Return (ok, message). ok is True (accepted), False (rejected by the gateway), or None (inconclusive:
    network trouble or throttling, so do not blacklist the token). Never raises."""
    try:
        seats = fetch_seats(token, term, course_id)
    except AuthError as e:
        return False, str(e)
    except ApiError as e:
        return None, str(e)
    if not seats:
        return True, "token accepted but no classes returned for course %s (check course_id)" % course_id
    return True, ""


# ----------------------------------------------------------------------------- catalog / resolve

def terms_around(today):
    """[(code, name)] for this academic year and next fall. 2026-27 is 127x: 1272 is Fall 2026, 1274 is Spring 2027."""
    end = today.year + (1 if today.month >= 8 else 0)
    return [("1%02d2" % (end % 100), "Fall %d" % (end - 1)), ("1%02d4" % (end % 100), "Spring %d" % end),
            ("1%02d2" % ((end + 1) % 100), "Fall %d" % end)]


def split_course_code(code):
    """'PHY103' / 'phy 103' -> ('PHY', '103')"""
    code = (code or "").replace(" ", "").upper()
    subj, num = code[:3], code[3:]
    if len(subj) != 3 or not subj.isalpha() or not num:
        raise ValueError("expected a course code like PHY103, got %r" % code)
    return subj, num


def fetch_classes(token, term, subject=None, catnum=None):
    params = {}
    if subject:
        params["subjects_count"] = "1"
        params["subjects"] = subject
    if catnum:
        params["catnum"] = str(catnum).strip()
    raw = get_json("%s/classes/%s" % (REGISTRAR_BASE, term), token, params or None)
    return (raw.get("classes") or {}).get("class") or []


def fetch_course_details(token, term, course_id):
    raw = get_json(REGISTRAR_BASE + "/course-details", token, {"term": str(term), "course_id": str(course_id)})
    details = (raw.get("course_details") or {}).get("course_detail") or []
    if not details:
        raise ApiError("no course_detail returned for course %s" % course_id)
    return details[0]


def parse_sections(detail):
    secs = (detail.get("course_sections") or {}).get("course_section") or []
    if isinstance(secs, dict):
        secs = [secs]
    out = []
    for s in secs:
        out.append({
            "class_number": str(s.get("class_number", "")).strip(),
            "section": str(s.get("section") or "").strip(),
            "type": str(s.get("class_type") or ""),
            "pattern": str(s.get("meeting_pattern") or "").strip(),
            "start": str(s.get("start_time") or "").strip(),
            "end": str(s.get("end_time") or "").strip(),
            "status": str(s.get("class_status") or ""),
        })
    return sorted(out, key=lambda x: x["section"])


def resolve_course_registrar(token, term, code):
    subj, num = split_course_code(code)
    rows = fetch_classes(token, term, subject=subj, catnum=num)
    wanted = "%s %s" % (subj, num)
    match = [
        r for r in rows
        if (str(r.get("subject", "")).upper() == subj and str(r.get("catnum", "")).strip() == num)
        or wanted in str(r.get("crosslistings", ""))
    ]
    ids = sorted({str(r["course_id"]) for r in match if r.get("course_id")})
    if not ids:
        raise ApiError("course %s not found in term %s (%d catalog rows checked)" % (wanted, term, len(rows)))
    if len(ids) > 1:
        log.warning("several course_ids match %s: %s; using %s", wanted, ids, ids[0])
    detail = fetch_course_details(token, term, ids[0])
    return {
        "course_id": ids[0],
        "title": str(detail.get("long_title") or ""),
        "sections": parse_sections(detail),
        "seat_reservations": detail.get("seat_reservations"),
    }


def resolve_course_oit(token, term, code):
    """Same result shape via the OIT student-app catalog (needs OIT keys). Shape per TigerSnatch/monitor_utils.py."""
    subj, num = split_course_code(code)
    raw = get_json(STUDENT_APP_BASE + "/courses/courses", token,
                   {"term": str(term), "subject": subj, "catnum": " " + num, "fmt": "json"})
    for t in raw.get("term") or []:
        for s in t.get("subjects") or []:
            if str(s.get("code", "")).upper() != subj:
                continue
            for c in s.get("courses") or []:
                if str(c.get("catalog_number", "")).strip() != num:
                    continue
                secs = [{
                    "class_number": str(k.get("class_number", "")).strip(),
                    "section": str(k.get("section") or "").strip(),
                    "type": str(k.get("type_name") or ""),
                    "pattern": "", "start": "", "end": "",
                    "status": str(k.get("status") or ""),
                } for k in c.get("classes") or []]
                return {"course_id": str(c.get("course_id")), "title": str(c.get("title") or ""),
                        "sections": sorted(secs, key=lambda x: x["section"]), "seat_reservations": None}
    raise ApiError("course %s %s not found via student-app catalog" % (subj, num))


# ----------------------------------------------------------------------------- local helpers

def read_clipboard():
    try:
        return subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def open_in_browser(url):
    try:
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False
