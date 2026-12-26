#!/usr/bin/env python3
"""The dashboard: a small website on this Mac only (127.0.0.1), served by the running watcher.

Anything that changes the watcher is handed to its main thread with Watcher.submit(), so there is one writer.
Other websites open in the same browser must not be able to use this server, so every request has to name localhost
as its host (stops DNS rebinding) and everything but the page itself has to carry a custom header, which a browser will not send across
sites without a permission this server never gives.
"""
import datetime
import http.server
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse

import detector
import princeton_api as api

HERE = os.path.dirname(os.path.abspath(__file__))
HEADER = "X-Seat-Watcher"
MAX_BODY = 64 * 1024
MAX_TARGETS = 40
RETRY_SECONDS = 15
log = logging.getLogger("web")


class Refused(Exception):
    """A request we answer with an error the page can show. args: message, HTTP status, short code."""

    def __init__(self, message, status=400, code="bad_request"):
        super().__init__(message)
        self.status = status
        self.code = code


def bookmarklet():
    with open(os.path.join(HERE, "bookmarklet.js")) as f:
        return next(line.strip() for line in f if line.startswith("javascript:"))


def _copy(obj):
    """Copy state that the main thread may be changing."""
    for _ in range(20):
        try:
            return json.loads(json.dumps(obj))
        except RuntimeError:  # changed size during iteration
            time.sleep(0.01)
    raise Refused("the watcher is busy; try again", 503, "busy")


def snapshot(w):
    st, targets, cfg = _copy(w.state), _copy(w.targets), w.cfg
    seats = st.get("last_seats") or {}
    sections = []
    for cn, m in targets.items():
        c = seats.get(cn)
        sections.append({
            "class_number": cn, "label": m.get("label", cn), "primary": bool(m.get("primary")),
            "course_id": w.course_of(cn), "url": w.course_url(cn),
            "enrollment": (c or {}).get("enrollment"), "capacity": (c or {}).get("capacity"),
            "listed": (c or {}).get("pu_calc_status", ""), "state": "missing" if "missing:" + cn in (st.get("last_alerts") or {}) else detector.seat_state(c)})
    ntfy = (cfg.get("notify") or {}).get("ntfy") or {}
    return {
        "now": time.time(), "term": w.term, "terms": api.terms_around(datetime.date.today()), "interval": w.interval,
        "sections": sections, "history": list(reversed(st.get("history") or [])),
        "last_ok": st.get("last_ok_ts") or 0, "next_poll": st.get("next_poll_ts") or 0,
        "failures": st.get("consecutive_failures") or 0, "last_failure": st.get("last_failure") or "",
        "paused_since": st.get("token_expired_since") or 0,
        "token": {"source": w.token_source.name, "set": st.get("token_set_ts") or 0, "by": st.get("token_by") or "",
                  "missing": w.token_source.name == "registrar" and not w.token_source.token},
        "refresh": st.get("refresh") or {}, "alarm": w.notifier.alarm_active(),
        "topic": ntfy.get("topic", "") if ntfy.get("enabled") else "", "registrar": api.REGISTRAR_PAGE,
    }


def find_course(w, term, code):
    if not re.fullmatch(r"\d{4}", term or ""):
        raise Refused("Pick a term.")
    try:
        api.split_course_code(code)
    except ValueError:
        raise Refused("Type a course code like COS 226.")
    for last in (False, True):
        try:
            token = w.token_source.get_token()
            resolve = api.resolve_course_oit if w.token_source.name == "oit" else api.resolve_course_registrar
            info = resolve(token, term, code)
            seats = api.fetch_seats(token, term, info["course_id"])
            break
        except api.AuthError:
            if last or not getattr(w.token_source, "token", "x"):
                w.submit(w.note_refused)
                raise Refused("Get %s access token first, then search again."
                              % ("a new" if getattr(w.token_source, "token", "x") else "an"), 409, "token")
            time.sleep(1)  # one refusal can be a hiccup
        except api.ApiError as e:
            if "not found" in str(e):
                raise Refused("No %s in that term." % code.upper(), 404, "not_found")
            raise Refused("Princeton's server did not answer properly. Try again in a minute.", 502, "upstream")
    subj, num = api.split_course_code(code)
    for s in info["sections"]:
        c = seats.get(s["class_number"])
        s.update(enrollment=(c or {}).get("enrollment"), capacity=(c or {}).get("capacity"),
                 listed=(c or {}).get("pu_calc_status", ""), state=detector.seat_state(c))
    return {"code": "%s %s" % (subj, num), "title": info["title"], "course_id": info["course_id"], "term": term,
            "sections": info["sections"]}


def clean_targets(raw):
    if not isinstance(raw, dict) or len(raw) > MAX_TARGETS:
        raise Refused("You can watch up to %d sections." % MAX_TARGETS)
    out = {}
    for cn, m in raw.items():
        if not (re.fullmatch(r"\d{4,6}", cn) and isinstance(m, dict)
                and re.fullmatch(r"\d{4,8}", str(m.get("course_id", "")))):
            raise Refused("That section does not look right. Search for the course again.")
        label = re.sub(r"[^\w .&/-]", "", str(m.get("label") or cn)).strip()[:40] or cn
        out[cn] = {"label": label, "primary": bool(m.get("primary")), "course_id": str(m["course_id"])}
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "SeatWatcher"
    sys_version = ""
    timeout = 60

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _send(self, status, body, ctype="application/json", extra=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(status)
        for k, v in (("Content-Type", ctype + "; charset=utf-8"), ("Content-Length", str(len(data))),
                     ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                     ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer")) + tuple(extra):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _answer(self, fn):
        try:
            port = self.server.server_address[1]
            if self.headers.get("Host") not in ("localhost:%d" % port, "127.0.0.1:%d" % port):
                raise Refused("wrong host", 403, "host")
            if self.path != "/" and not self.headers.get(HEADER):
                raise Refused("missing header", 403, "header")
            fn()
        except Refused as e:
            self._send(e.status, {"error": str(e), "code": e.code})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("request failed")
            self._send(500, {"error": str(e) or "Something went wrong.", "code": "internal"})

    def do_GET(self):
        self._answer(self._get)

    def do_POST(self):
        self._answer(self._post)

    def _get(self):
        w = self.server.watcher
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/":
            nonce = secrets.token_urlsafe(16)
            with open(os.path.join(HERE, "dashboard.html"), encoding="utf-8") as f:
                page = f.read().replace("__NONCE__", nonce)
            page = page.replace("__BOOKMARKLET__", json.dumps(bookmarklet()).replace("<", "\\u003c"))
            self._send(200, page.encode("utf-8"), "text/html", [(
                "Content-Security-Policy", "default-src 'none'; connect-src 'self'; img-src data:; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'; style-src 'nonce-%s'; script-src 'nonce-%s'"
                % (nonce, nonce))])
        elif url.path == "/api/state":
            self._send(200, snapshot(w))
        elif url.path == "/api/course":
            q = urllib.parse.parse_qs(url.query)
            self._send(200, find_course(w, q.get("term", [""])[0], q.get("code", [""])[0]))
        else:
            raise Refused("not found", 404, "not_found")

    def _post(self):
        w = self.server.watcher
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            raise Refused("bad request body")
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/targets":
            term, targets = str(body.get("term") or ""), clean_targets(body.get("targets"))
            if not re.fullmatch(r"\d{4}", term):
                raise Refused("Pick a term.")
            result = w.submit(lambda: w.set_targets(term, targets))
        elif path == "/api/token":
            tok = str(body.get("token") or "").strip()
            by = "the daily refresh" if body.get("by") == "the daily refresh" else "you"
            result = w.submit(lambda: w.token_from_outside(tok, by))
        elif path == "/api/refresh-failed":
            note = str(body.get("note") or "It did not say why.")
            result = w.submit(lambda: w.note_refresh(False, note))
        elif path == "/api/ack":
            w.notifier.ack()
            result = "ok"
        elif path == "/api/test":
            result = w.submit(lambda: (w.notifier.send(
                "Seat watcher test", "If you can read this on your phone, alerts will reach you.", "high",
                speak="Seat watcher test."), False))
        else:
            raise Refused("not found", 404, "not_found")
        self._send(200, {"result": result})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):  # skip the slow reverse DNS lookup in HTTPServer.server_bind
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = "localhost", self.server_address[1]


def start(w, port):
    """Serve the dashboard in the background. A taken port is logged, never fatal: watching matters more."""
    if not port:
        return None

    def serve():
        complained = False
        while True:
            try:
                srv = Server(("127.0.0.1", port), Handler)
                break
            except OSError as e:
                if not complained:
                    log.error("no dashboard yet: port %s is taken (%s). Still trying; or change web_port in config.json.",
                              port, e)
                complained = True
                time.sleep(RETRY_SECONDS)
        srv.watcher = w
        log.info("dashboard at http://localhost:%d", port)
        srv.serve_forever()
    t = threading.Thread(target=serve, name="web", daemon=True)
    t.start()
    return t
