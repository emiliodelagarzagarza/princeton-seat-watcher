#!/usr/bin/env python3
"""Princeton Seat Watcher: watches one Princeton course's sections and alerts the moment a seat opens. It never enrolls you.

  python3 watcher.py                        run forever (what the LaunchAgent runs)
  python3 watcher.py --once                 one poll, print the summary, exit
  python3 watcher.py --resolve PHY103       list every section of a course with class numbers and live seats
  python3 watcher.py --status               what the watcher last saw, token age, recent alerts
  python3 watcher.py --simulate-open [CN]   fake a seat opening in class CN and fire REAL notifications
  python3 watcher.py --set-token [TOKEN]    store a fresh registrar token (argument or clipboard)
  python3 watcher.py --test-notify          send a test message through every enabled channel
  python3 watcher.py --ack                  silence the local alarm

While it runs, the dashboard is at http://localhost:8274 (web_port in config.json; 0 turns it off).
"""
import argparse
import datetime
import json
import logging
import logging.handlers
import os
import queue
import secrets
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import princeton_api as api  # noqa: E402
import detector  # noqa: E402
import notify  # noqa: E402
import state as statemod  # noqa: E402
import web  # noqa: E402

DEFAULT_CONFIG = os.path.join(HERE, "config.json")
DEFAULT_PORT = 8274
HISTORY = 60
MIN_INTERVAL = 10
EXPIRED_RETRY_SECONDS = 900   # an expired registrar token does not come back; stop polling the API with it
MAX_BACKOFF_SECONDS = 300     # ceiling when the API throttles us or OIT keys are refused


# ----------------------------------------------------------------------------- config / logging

def load_config(path):
    try:
        with open(path) as f:
            cfg = json.load(f)
    except FileNotFoundError:
        raise SystemExit("config %s not found. Run:  cp config.example.json config.json  and edit it." % path)
    except ValueError as e:
        raise SystemExit("config %s is not valid JSON: %s" % (path, e))
    if not isinstance(cfg, dict) or not cfg.get("term"):
        raise SystemExit("config %s is missing: term" % path)
    if not isinstance(cfg.get("targets") or {}, dict):
        raise SystemExit("config %s: targets must be an object" % path)
    cfg["targets"] = {str(k): (v if isinstance(v, dict) else {"label": str(v)}) for k, v in (cfg.get("targets") or {}).items()}
    return cfg


def save_config(path, cfg):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def setup_logging(project_dir, verbose=False):
    os.makedirs(os.path.join(project_dir, "logs"), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = logging.handlers.RotatingFileHandler(os.path.join(project_dir, "logs", "watcher.log"),
                                              maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stderr.isatty():  # under launchd stderr is a file; watcher.log already has everything
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)


def ensure_ntfy_topic(cfg, cfg_path):
    ch = cfg.setdefault("notify", {}).setdefault("ntfy", {})
    if ch.get("enabled") and not (ch.get("topic") or "").strip():
        ch["topic"] = "seats-" + secrets.token_hex(12)
        save_config(cfg_path, cfg)
        base = (ch.get("url") or "https://ntfy.sh").rstrip("/")
        print("Generated ntfy topic: %s\nSubscribe to it in the ntfy app on your phone, or open %s/%s" % (
            ch["topic"], base, ch["topic"]))
    return ch.get("topic")


# ----------------------------------------------------------------------------- watcher

class Watcher:
    def __init__(self, cfg, cfg_path, project_dir, sim=False):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.dir = project_dir
        self.sim = sim
        self.state_path = os.path.join(project_dir, "state.sim.json" if sim else "state.json")
        self.state = statemod.load(self.state_path)
        self.targets = cfg["targets"]
        self.term = str(cfg["term"])
        self.course_id = str(cfg.get("course_id") or "")  # for targets that do not name their own course
        self.interval = max(MIN_INTERVAL, int(cfg.get("poll_seconds", 20)))
        self.t1_repeat = int(cfg.get("t1_repeat_seconds", 60))
        self.free_closed_repeat = int(cfg.get("free_closed_repeat_seconds", 1800))
        self.token_source = self._make_token_source()
        self.notifier = notify.Notifier(cfg.get("notify"), project_dir)
        self.log = logging.getLogger("watcher")
        self.stop = False
        self._jobs = queue.Queue()  # work handed over by the dashboard; only the main thread touches our state
        self.looping = False
        self._skip_until = {}   # {candidate token: do not probe it again before this time}
        self._probe_gap = {}
        self._saved_seen = 0.0  # newest --set-token already picked up from config.json
        self.save_error = None
        self._last_token = getattr(self.token_source, "token", "")
        self._warned_missing = False
        self._trouble = None   # None | "auth" | "throttle": why the last poll failed, for _next_delay()
        self._trouble_count = 0

    def _make_token_source(self):
        t = self.cfg.get("token") or {}
        if (t.get("source") or "").lower() == "oit":
            return api.OITTokenSource(t.get("consumer_key", ""), t.get("consumer_secret", ""))
        return api.RegistrarTokenSource(t.get("registrar_token", ""))

    def course_of(self, cn):
        return str((self.targets.get(cn) or {}).get("course_id") or self.course_id)

    def course_ids(self):
        return ",".join(sorted({self.course_of(cn) for cn in self.targets} - {""})) or self.course_id

    def course_url(self, cn=None):
        cn = cn or next(iter(self.targets), "")
        return "https://registrar.princeton.edu/course-offerings/course-details?term=%s&courseid=%s" % (
            self.term, self.course_of(cn))

    def remember(self, kind, title, message, ok=True, key=""):
        """Add a line to the activity list on the dashboard."""
        self.state["history"] = (self.state.get("history") or [])[-(HISTORY - 1):] + [
            {"ts": time.time(), "kind": kind, "title": title, "message": message, "ok": bool(ok), "key": key}]

    def fetch(self):
        return api.fetch_seats(self.token_source.get_token(), self.term, self.course_ids())

    # ------------------------------------------------------------------ one poll
    def poll_once(self):
        now = time.time()
        st = self.state
        if not self.targets:
            self._trouble = None
            return {}  # nothing to watch yet: pick sections on the dashboard
        st["last_poll_ts"] = now
        st["polls"] = int(st.get("polls", 0)) + 1
        trouble, self._trouble = self._trouble, None
        try:
            cur_all = self.fetch()
        except api.AuthError as e:
            self.log.error("auth error: %s", e)
            self._note_trouble("auth", trouble)
            self._record_failure(now, "auth: %s" % e)
            self._handle_auth_error(now)
            statemod.save(self.state_path, st)
            return None
        except api.ApiError as e:
            self.log.warning("poll failed: %s", e)
            if isinstance(e, api.ThrottleError):
                self._note_trouble("throttle", trouble)
            self._record_failure(now, str(e))
            statemod.save(self.state_path, st)
            return None

        cur = {cn: cur_all[cn] for cn in self.targets if cn in cur_all}
        missing = [cn for cn in self.targets if cn not in cur_all]
        if not cur:
            self.log.warning("seats feed returned %d classes for course %s but none of the watched ones %s",
                             len(cur_all), self.course_ids(), list(self.targets))
            self._record_failure(now, "watched classes absent from feed")
            statemod.save(self.state_path, st)
            return None
        if missing and not self._warned_missing:
            self.log.warning("watched class numbers not in feed: %s (check --resolve)", missing)
            self._warned_missing = True

        if st.get("token_expired_since"):
            st["token_expired_since"] = 0
            st.setdefault("health", {}).pop("token", None)  # the next expiry must be announced at once
        if not st.get("token_set_ts"):
            st["token_set_ts"] = now  # seeded token: count its age from the first successful poll
        st["consecutive_failures"] = 0
        st["failing_since"] = 0
        st["last_ok_ts"] = now

        was_open = st.get("open_since") or {}
        st["open_since"] = {cn: was_open.get(cn, now) for cn, c in cur.items() if detector.seat_state(c) == "open"}
        alerts = detector.diff(st.get("last_seats") or {}, cur, self.targets, now, st.get("last_alerts") or {},
                               self.t1_repeat, self.free_closed_repeat, st["open_since"])
        if not any(m.get("primary") and detector.seat_state(cur.get(cn)) == "open" for cn, m in self.targets.items()):
            self.notifier.stop_alarm()  # the seat it was announcing is gone
        for a in alerts:
            self.dispatch(a, now)
        self._retry_pending(now, cur)  # after the new alerts: a slow retry must not hold up a fresh opening
        for cn, c in cur.items():  # so a section that vanishes or is canceled a second time is reported again
            st["last_alerts"].pop("missing:" + cn, None)
            if detector.seat_state(c) != "canceled":
                st["last_alerts"].pop("canceled:" + cn, None)
        st["last_seats"] = cur
        self.log.info("%s", detector.summary(cur, self.targets))
        self._heartbeat(now, cur)
        statemod.save(self.state_path, st)
        return cur

    @staticmethod
    def _speak_for(a):
        if a.tier == detector.T1_OPEN:
            return "Seat open in %s. Go enroll now." % a.label
        if a.tier == detector.T3_SIBLING:
            return "Alternate section open: %s." % a.label
        if a.tier == detector.T4_FREE_CLOSED:
            return "Seats free in %s but it is marked closed." % a.label
        if a.tier == detector.T2_DROP:
            return "Someone dropped %s. It is still full." % a.label
        return None

    def dispatch(self, a, now):
        self.log.warning("ALERT %s %s: %s", a.tier, a.label, a.message)
        speak = self._speak_for(a)
        url = self.course_url(a.class_number)
        res = self.notifier.send(a.title, a.message, a.priority, url=url, speak=speak)
        repeat = a.tier == detector.T1_OPEN and self.state.get("open_since", {}).get(a.class_number, now) != now
        if not repeat:  # one line per opening, or the repeats would push everything else off the list
            self.remember(a.tier, a.title, a.message, notify.delivered(res), key=a.key)
        self.state.setdefault("last_alerts", {})[a.key] = now
        pending = [p for p in self.state.get("pending") or [] if p.get("key") != a.key]
        if notify.delivered(res):
            self.log.info("notified via %s", res or "no channels enabled")
            self._mark_delivered(a.key)
        else:
            self.log.error("push for %s was not delivered (%s); queued for retry", a.key, res)
            pending.append({"title": a.title, "message": a.message, "priority": a.priority, "key": a.key,
                            "ts": now, "url": url})
        self.state["pending"] = pending

    def _mark_delivered(self, key):
        for h in self.state.get("history") or []:
            if h.get("key") == key:
                h["ok"] = True

    @staticmethod
    def _still_true(key, cur):
        """Is a queued alert still worth sending, given the seats just fetched?"""
        kind, _, rest = key.partition(":")
        c = cur.get(rest.split(":")[0])
        state = detector.seat_state(c)
        if kind in ("open", "sibling"):
            return state == "open"
        if kind == "freeclosed":
            return state == "closed" and detector.open_seats(c) > 0
        if kind == "closed":
            return state != "open"
        return True

    def _retry_pending(self, now, cur=None):
        """Re-send undelivered pushes for up to 15 minutes. Only to remote channels: the Mac already made its noise."""
        keep, stuck = [], False
        for p in self.state.get("pending") or []:
            if p.get("ts") == now or stuck:  # failed a moment ago, or the network is clearly still down
                keep.append(p)
                continue
            if now - float(p.get("ts", 0)) > 900:
                self.log.error("giving up on undelivered alert %s", p.get("key"))
                continue
            if cur is not None and not self._still_true(p.get("key", ""), cur):
                self.log.info("dropping queued alert %s: no longer true", p.get("key"))
                continue
            res = self.notifier.send(p["title"], "(delayed) " + p["message"], p.get("priority", "default"),
                                     url=p.get("url"), only=notify.REMOTE)
            if notify.delivered(res):
                self.log.info("delivered queued alert %s via %s", p.get("key"), res)
                self._mark_delivered(p.get("key"))
            else:
                stuck = True
                keep.append(p)
        self.state["pending"] = keep

    def _health_alert(self, key, now, every, title, message, url=None):
        """Send a "watching is not working" message at most once per `every` seconds. If the push itself fails,
        keep trying the remote channels once a minute."""
        h = self.state.setdefault("health", {}).setdefault(key, {"tried": 0, "undelivered": False})
        if now - h["tried"] < (60 if h["undelivered"] else every):
            return
        res = self.notifier.send(title, message, "high", url=url, only=notify.REMOTE if h["undelivered"] else None)
        if not h["undelivered"]:
            self.remember("HEALTH", title, message, notify.delivered(res))
        h["tried"] = now
        h["undelivered"] = not notify.delivered(res)

    def _note_trouble(self, kind, previous):
        self._trouble_count = self._trouble_count + 1 if previous == kind else 1
        self._trouble = kind

    def _next_delay(self):
        """Seconds until the next poll: the normal interval unless polling again right away would be pointless."""
        if self._trouble == "auth" and self.token_source.name == "registrar" and self.state.get("token_expired_since"):
            return EXPIRED_RETRY_SECONDS  # _sleep() still looks for a new token every few seconds and wakes early
        if self._trouble:
            return max(self.interval, min(MAX_BACKOFF_SECONDS, self.interval * 2 ** min(self._trouble_count - 1, 10)))
        return self.interval

    def _record_failure(self, now, why):
        st = self.state
        st["consecutive_failures"] = n = int(st.get("consecutive_failures", 0)) + 1
        st["last_failure"] = why[:300]
        if n == 1 or not st.get("failing_since"):
            st["failing_since"] = now
        if self._trouble == "auth" and self.token_source.name == "registrar":
            return  # _handle_auth_error() sends the message that says what to do about it
        thresh = int(self.cfg.get("failure_alert_after", 10))
        # Backoff makes failures rare, so also go by the time those failures would normally have taken.
        if n >= thresh or (n >= 3 and now - st["failing_since"] >= thresh * self.interval):
            self._health_alert("blind", now, int(self.cfg.get("failure_realert_minutes", 30)) * 60, "Watcher blind",
                               "%d failed checks in a row. Last: %s" % (n, why[:160]))

    # ------------------------------------------------------------------ token handling
    def _handle_auth_error(self, now):
        self.token_source.invalidate()
        if self.token_source.name == "oit":
            return  # next get_token() mints a fresh one
        if self._try_config_token() or self._try_clipboard_token():
            return  # recovered without bothering the user
        st = self.state
        if not st.get("token_expired_since"):
            if self.token_source.token and self._trouble_count < 2:
                return  # could be a hiccup: believe it only if the next poll is refused too
            st["token_expired_since"] = now
            self._remind_token(now)
            if self.targets:
                api.open_in_browser(api.REGISTRAR_PAGE)
        else:
            self._remind_token(now)

    def _remind_token(self, now):
        if not self.targets:
            return  # nothing is being missed
        every = max(1, int(self.cfg.get("token_reminder_minutes", 120))) * 60
        self._health_alert("token", now, every, "Seat watching is PAUSED",
                           "The registrar token expired. On your Mac, open (or reload) registrar.princeton.edu/"
                           "course-offerings and click the 'Copy seat token' bookmark. Watching resumes within seconds.",
                           url=api.REGISTRAR_PAGE)

    def _adopt_candidate(self, tok, origin, same_ok=False):
        """Try a candidate registrar token. Returns True if adopted. A refused token is left alone for a while, and
        one we could not check is retried with growing gaps, so waiting for a token never hammers the API."""
        now = time.time()
        if not tok or (tok == self.token_source.token and not same_ok) or now < self._skip_until.get(tok, 0):
            return False
        if not api.RegistrarTokenSource.looks_valid(tok):
            return False
        result = self.set_registrar_token(tok, announce=bool(self.state.get("token_expired_since")), by=origin)
        if result == "ok":
            self.log.info("adopted a new registrar token from %s", origin)
            return True
        if result == "rejected":
            self._skip_until[tok] = now + MAX_BACKOFF_SECONDS
        else:
            gap = min(MAX_BACKOFF_SECONDS, self._probe_gap.get(tok, self.interval / 2) * 2)
            self._probe_gap[tok] = gap
            self._skip_until[tok] = now + gap
        return False

    def _try_clipboard_token(self):
        return self._adopt_candidate(api.read_clipboard(), "the bookmark")

    def _try_config_token(self):
        """Pick up a token the user stored with --set-token while this process was already running."""
        try:
            with open(self.cfg_path) as f:
                t = json.load(f).get("token") or {}
            tok, saved = str(t.get("registrar_token") or "").strip(), float(t.get("saved_at") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            return False
        # --set-token has just verified this one, so it deserves a try even if it was refused before.
        newly_saved = saved > max(self._saved_seen, float(self.state.get("token_expired_since") or 0))
        if newly_saved:
            self._saved_seen = saved
            self._skip_until.pop(tok, None)
        return self._adopt_candidate(tok, "config.json", same_ok=newly_saved)

    @staticmethod
    def _merge_token(cfg, fields):
        if not isinstance(cfg.get("token"), dict):
            cfg["token"] = {}
        cfg["token"].update(fields)

    def set_registrar_token(self, tok, announce=False, by="you"):
        """Verify and store a registrar token. Returns 'ok', 'rejected' (bad token) or 'inconclusive' (could not check)."""
        ok, msg = api.probe_token(tok, self.term, self.course_ids() or api.PROBE_COURSE)
        if ok is None:
            self.log.warning("could not verify token right now: %s", msg)
            return "inconclusive"
        if not ok:
            self.log.warning("token rejected: %s", msg)
            return "rejected"
        if msg:
            self.log.warning(msg)
        if self.token_source.name != "registrar":
            self.token_source = api.RegistrarTokenSource(tok)
        else:
            self.token_source.set_token(tok)
        now = time.time()
        fields = {"source": "registrar", "registrar_token": tok, "saved_at": now}
        self._merge_token(self.cfg, fields)
        self._saved_seen = now
        self._skip_until.clear()
        self._probe_gap.clear()
        self._trouble = None
        if tok != self._last_token or self.state.get("token_expired_since"):
            self.remember("TOKEN", "Token refreshed", "Saved by %s." % by)
            self.state["token_set_ts"] = now
        self._last_token = tok
        self.state.update(token_by=by, token_expired_since=0, consecutive_failures=0, failing_since=0)
        self.state.setdefault("health", {}).pop("token", None)
        self.save_error = None
        try:
            # Read-modify-write so a long-running agent never clobbers edits made to config.json while it runs.
            try:
                with open(self.cfg_path) as f:
                    disk = json.load(f)
                if not isinstance(disk, dict):
                    raise ValueError("config is not an object")
            except (OSError, ValueError):
                disk = self.cfg
            self._merge_token(disk, fields)
            save_config(self.cfg_path, disk)
            statemod.save(self.state_path, self.state)
        except OSError as e:
            self.save_error = e
            self.log.error("using the new token, but could not save it: %s", e)
        if announce:
            self.notifier.send("Token refreshed", "Watcher resumed with a new registrar token.", "low")
        return "ok"

    # ------------------------------------------------------------------ heartbeat / loop
    def _heartbeat(self, now, cur):
        hour = int(self.cfg.get("heartbeat_hour", 9))
        if hour < 0 or not cur:
            return
        today = datetime.date.today().isoformat()
        if datetime.datetime.now().hour >= hour and self.state.get("last_heartbeat_date") != today:
            res = self.notifier.send("Watcher alive", detector.summary(cur, self.targets), "low")
            self.log.info("heartbeat sent via %s", res or "no channels enabled")
            self.state["last_heartbeat_date"] = today

    def run(self):
        self.state["started_ts"] = time.time()
        statemod.save(self.state_path, self.state)
        if self.token_source.name == "registrar" and not self.token_source.token:
            self.note_refused()  # first run: say so on the dashboard, and pick the token up as soon as it is copied
        self.looping = True
        self.log.info("watching course %s, term %s, every %ss, token source %s; targets: %s",
                      self.course_ids() or "(none yet)", self.term, self.interval,
                      self.token_source.name,
                      ", ".join("%s=%s%s" % (cn, m.get("label"), "*" if m.get("primary") else "")
                                for cn, m in self.targets.items()))
        while not self.stop:
            t0 = time.time()
            try:
                self.poll_once()
            except Exception as e:
                self.log.exception("unexpected error during poll")
                self._record_failure(time.time(), "unexpected error: %r" % e)
            delay = max(1.0, self._next_delay() - (time.time() - t0))
            self.state["next_poll_ts"] = time.time() + delay
            try:
                statemod.save(self.state_path, self.state)
            except OSError as e:
                self.log.error("could not save state: %s", e)
            self._sleep(delay)
        self.log.info("stopped")

    def _sleep(self, seconds):
        end = time.time() + seconds
        next_look = 0
        while not self.stop and time.time() < end:
            if self._run_jobs():
                return
            if (self.state.get("token_expired_since") and self.token_source.name == "registrar"
                    and time.time() >= next_look):
                next_look = time.time() + 5
                try:
                    if self._try_config_token() or self._try_clipboard_token():
                        return
                    self._remind_token(time.time())
                except Exception as e:  # keep waiting whatever happens: this loop is the only way out of the pause
                    self.log.error("unexpected error while waiting for a token: %r", e)
            time.sleep(min(0.5, max(0.0, end - time.time())))

    # ------------------------------------------------------------------ dashboard requests
    def submit(self, fn, timeout=45):
        """Run fn() on the main thread and return its result. fn returns (result, poll_now)."""
        if not self.looping or self.stop:
            raise RuntimeError("the watcher is not running")
        done, box = threading.Event(), {}
        self._jobs.put((fn, done, box))
        if not done.wait(timeout):
            box["abandoned"] = True
            raise RuntimeError("the watcher is busy; try again in a moment")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def _run_jobs(self):
        """Do whatever the dashboard asked for. Returns True if the next poll should happen right away."""
        poll_now = False
        while True:
            try:
                fn, done, box = self._jobs.get_nowait()
            except queue.Empty:
                return poll_now
            if box.get("abandoned"):
                continue  # its sender was already told that it failed
            try:
                box["result"], now = fn()
                poll_now = poll_now or now
                statemod.save(self.state_path, self.state)
            except Exception as e:
                self.log.error("dashboard request failed: %r", e)
                box["error"] = e
            done.set()

    def set_targets(self, term, targets):
        """Replace what is being watched, in config.json and right now."""
        with open(self.cfg_path) as f:
            disk = json.load(f)
        disk.update(term=term, targets=targets)
        for k in ("course_id", "course_label"):
            disk.pop(k, None)  # each target names its own course now
        save_config(self.cfg_path, disk)
        gone = set(self.targets) - set(targets) if term == self.term else set(self.targets)
        self.cfg.update(term=term, targets=targets)
        self.term, self.targets, self.course_id = term, targets, ""
        self._warned_missing = False
        st = self.state
        for cn in gone:
            (st.get("last_seats") or {}).pop(cn, None)
        st["last_alerts"] = {k: v for k, v in (st.get("last_alerts") or {}).items() if k.split(":")[1] not in gone}
        st["pending"] = [p for p in st.get("pending") or [] if p.get("key", "::").split(":")[1] not in gone]
        if not any(m.get("primary") for m in targets.values()):
            self.notifier.stop_alarm()
        self.log.info("now watching: %s", ", ".join(m["label"] for m in targets.values()) or "nothing")
        return "ok", bool(targets)

    def token_from_outside(self, tok, by):
        """A token handed over by the dashboard, --set-token or the daily refresh."""
        if not api.RegistrarTokenSource.looks_valid(tok):
            result = "malformed"
        else:
            result = self.set_registrar_token(tok, announce=bool(self.state.get("token_expired_since")), by=by)
        if by == "the daily refresh":
            self.note_refresh(result == "ok", "" if result == "ok" else "The token it found was %s." % result)
        return result, result == "ok"

    def note_refresh(self, ok, note):
        self.state["refresh"] = {"ts": time.time(), "ok": bool(ok), "note": note[:200]}
        if not ok:
            self.remember("TOKEN", "Daily refresh failed", note[:200])
        return "ok", False

    def note_refused(self):
        """The dashboard was refused with the current token: start looking for a new one."""
        if self.token_source.name == "registrar" and not self.state.get("token_expired_since"):
            self.state["token_expired_since"] = time.time()
        return "ok", bool(self.targets)


# ----------------------------------------------------------------------------- commands

def cmd_resolve(w, code):
    token = w.token_source.get_token()
    if w.token_source.name == "oit":
        info = api.resolve_course_oit(token, w.term, code)
    else:
        info = api.resolve_course_registrar(token, w.term, code)
    seats = api.fetch_seats(token, w.term, info["course_id"])
    print("%s  %s  course_id=%s  term=%s" % (code.replace(" ", "").upper(), info["title"], info["course_id"], w.term))
    if info.get("seat_reservations"):
        print("seat_reservations: %s" % json.dumps(info["seat_reservations"])[:300])
    print("%-7s %-6s %-4s %-24s %-8s %-9s %s" % ("class#", "sect", "typ", "meets", "enr/cap", "status", ""))
    for s in info["sections"]:
        c = seats.get(s["class_number"])
        meets = ("%s %s-%s" % (s["pattern"], s["start"], s["end"])).strip()
        enr_cap = detector.fmt(c).split(" ")[0] if c else "?"
        mark = "<== watched" if s["class_number"] in w.targets else ""
        print("%-7s %-6s %-4s %-24s %-8s %-9s %s" % (
            s["class_number"], s["section"], s["type"], meets[:24], enr_cap, (c or {}).get("pu_calc_status", "?"), mark))
    print('\nTo watch this course, set these in config.json (then restart the watcher):')
    print('  "term": "%s",  "course_id": "%s",' % (w.term, info["course_id"]))
    print('  "targets": {"<class#>": {"label": "%s <sect>", "primary": true}}' % code.replace(" ", "").upper())


def cmd_status(w):
    st = w.state
    now = time.time()

    def age(ts):
        return "never" if not ts else "%ds ago" % int(now - float(ts))

    print("last poll: %s | last success: %s | polls: %s | consecutive failures: %s" % (
        age(st.get("last_poll_ts")), age(st.get("last_ok_ts")), st.get("polls", 0), st.get("consecutive_failures", 0)))
    if st.get("last_failure") and st.get("consecutive_failures"):
        print("last failure: %s" % st["last_failure"])
    exp = st.get("token_expired_since")
    print("token: %s, set %s, %s" % (w.token_source.name, age(st.get("token_set_ts")),
                                     ("EXPIRED since %s" % age(exp)) if exp else "ok"))
    print("seats: %s" % detector.summary(st.get("last_seats") or {}, w.targets))
    for k, ts in sorted((st.get("last_alerts") or {}).items(), key=lambda kv: -float(kv[1]))[:8]:
        print("  alert %-22s %s" % (k, age(ts)))
    print("ntfy topic: %s" % ((w.cfg.get("notify") or {}).get("ntfy") or {}).get("topic", ""))
    last = float(st.get("last_poll_ts") or 0)
    if now > max(last, float(st.get("next_poll_ts") or 0)) + 3 * w.interval:
        print("WARNING: watcher does not look alive (last poll %s)" % age(last))
    elif not w.targets:
        print("Running, but nothing is being watched yet.")


def cmd_simulate(w, cn):
    if not w.targets:
        raise SystemExit("nothing is being watched yet; pick a section on the dashboard first")
    cn = str(cn or "").strip() or next((k for k, m in w.targets.items() if m.get("primary")), next(iter(w.targets)))
    if cn not in w.targets:
        raise SystemExit("class %s is not in config targets %s" % (cn, list(w.targets)))
    try:
        cur_all = w.fetch()
    except api.ApiError as e:
        w.log.warning("live fetch failed (%s); using last known seats", e)
        cur_all = dict(w.state.get("last_seats") or {})
    cur = {k: dict(v) for k, v in cur_all.items() if k in w.targets}
    # Previous snapshot = the real feed, except the simulated section keeps its simulated history so a second
    # run within t1_repeat_seconds demonstrates the anti-spam rule instead of re-firing.
    prev = {k: dict(v) for k, v in cur.items()}
    sim_prev = (w.state.get("last_seats") or {}).get(cn)
    if sim_prev:
        prev[cn] = dict(sim_prev)
    c = dict(cur.get(cn) or {"course_id": w.course_id, "capacity": 24, "enrollment": 24})
    cap = c.get("capacity") or 24
    c.update({"capacity": cap, "enrollment": max(0, cap - 1), "status": "O", "pu_calc_status": "Open",
              "seat_status": "Open"})
    cur[cn] = c
    now = time.time()
    alerts = detector.diff(prev, cur, w.targets, now, w.state.get("last_alerts") or {},
                           w.t1_repeat, w.free_closed_repeat)
    if not alerts:
        last = float((w.state.get("last_alerts") or {}).get("open:" + cn, 0))
        print("No alert fired (anti-spam): last SEAT_OPEN for %s was %ds ago, repeat interval is %ss." % (
            cn, now - last, w.t1_repeat))
    for a in alerts:
        w.dispatch(a, now)
        print("FIRED %s %s: %s" % (a.tier, a.label, a.message))
    w.state["last_seats"] = cur
    statemod.save(w.state_path, w.state)
    if w.notifier.alarm_active():
        print("Local alarm is sounding. Stop it with: python3 watcher.py --ack   (auto-stops after max_seconds)")
    w.notifier.wait_alarm()


def tell_running_watcher(w, path, body):
    """POST to the dashboard of the running watcher. Returns its answer, or None if it is not running."""
    port = int(w.cfg.get("web_port", DEFAULT_PORT))
    if not port:
        return None
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", web.HEADER: "1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return None
    except (OSError, ValueError):
        return None


def cmd_set_token(w, tok, by):
    tok = (tok or "").strip() or api.read_clipboard()
    if not api.RegistrarTokenSource.looks_valid(tok):
        raise SystemExit("That does not look like a registrar token (expected base64 of '<uuid>:registrarapi@carbon.super'). "
                         "Copy it with the bookmarklet, or from view-source of registrar.princeton.edu/course-offerings "
                         "(search for apiToken), then re-run.")
    answer = tell_running_watcher(w, "/api/token", {"token": tok, "by": by})
    result = (answer or {}).get("result") or w.set_registrar_token(tok, announce=False, by=by)
    if result == "rejected":
        raise SystemExit("Token was rejected by the seats endpoint (expired or mis-copied); see logs/watcher.log")
    if result != "ok":
        raise SystemExit("Could not verify the token right now (network or throttling); try again in a minute.")
    if w.save_error:
        raise SystemExit("The token works but could not be saved: %s" % w.save_error)
    print("Token saved to %s and verified against the seats endpoint." % w.cfg_path)
    print("The running watcher is using it." if answer else "The watcher is not running; it will use it when it starts.")


def cmd_test_notify(w):
    topic = ((w.cfg.get("notify") or {}).get("ntfy") or {}).get("topic", "")
    res = w.notifier.send("Seat watcher test", "Push works. Watching %s. ntfy topic: %s" % (
        detector.summary(w.state.get("last_seats") or {}, w.targets) or "(no poll yet)", topic), "high",
        url=w.course_url(), speak="Seat watcher test. Notifications work.")
    print("channels: %s" % (res or "none enabled"))
    w.notifier.wait_alarm(40)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--resolve", metavar="CODE")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--simulate-open", nargs="?", const="", metavar="CLASS_NUMBER")
    ap.add_argument("--set-token", nargs="?", const="", metavar="TOKEN")
    ap.add_argument("--daily", action="store_true", help="with --set-token: this is the automatic daily refresh")
    ap.add_argument("--refresh-failed", metavar="WHY", help="tell the dashboard that the daily refresh did not work")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--ack", action="store_true")
    ap.add_argument("--interval", type=int, help="override poll_seconds")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    project_dir = os.path.dirname(os.path.abspath(args.config))
    setup_logging(project_dir, args.verbose)
    cfg = load_config(args.config)
    ensure_ntfy_topic(cfg, args.config)
    sim = args.simulate_open is not None
    w = Watcher(cfg, args.config, project_dir, sim=sim)
    if args.interval:
        w.interval = max(MIN_INTERVAL, args.interval)  # runtime override only; never persisted to config.json

    if args.ack:
        w.notifier.ack()
        print("ACK written; the alarm stops within a couple of seconds.")
        return 0
    if args.set_token is not None:
        cmd_set_token(w, args.set_token, "the daily refresh" if args.daily else "you")
        return 0
    if args.refresh_failed is not None:
        if not tell_running_watcher(w, "/api/refresh-failed", {"note": args.refresh_failed}):
            raise SystemExit("the watcher is not running, so there was nobody to tell")
        print("Noted on the dashboard.")
        return 0
    if args.test_notify:
        cmd_test_notify(w)
        return 0
    if args.resolve:
        try:
            cmd_resolve(w, args.resolve)
        except (api.ApiError, ValueError) as e:
            raise SystemExit("could not look up %s: %s" % (args.resolve, e))
        return 0
    if args.status:
        cmd_status(w)
        return 0
    if sim:
        cmd_simulate(w, args.simulate_open)
        return 0
    if args.once:
        if not w.targets:
            print("Nothing is being watched yet. Pick a section on the dashboard.")
            return 0
        cur = w.poll_once()
        print(detector.summary(cur, w.targets) if cur else "poll failed: %s" % w.state.get("last_failure"))
        return 0 if cur else 1

    def _stop(signum, frame):
        w.stop = True
        w.notifier.stop_alarm()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    web.start(w, int(cfg.get("web_port", DEFAULT_PORT)))
    w.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
