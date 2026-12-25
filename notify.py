#!/usr/bin/env python3
"""Notification channels. Each is independently enabled in config["notify"]; failures are logged, never fatal.

  ntfy         free push to the ntfy iOS/Android app (topic name is the secret)      https://ntfy.sh
  local_alarm  say + afplay loop on this Mac for urgent alerts until ACK file exists or max_seconds
  banner       macOS notification via osascript (best effort: silently dropped without permission / in Focus)
  pushover     optional, $4.99 once; urgent alerts use priority 2 (repeat until acknowledged)
  email        optional, SMTP with an app password (personal Gmail works, school Google accounts do not)
"""
import logging
import os
import smtplib
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage

log = logging.getLogger("notify")

NTFY_PRIORITY = {"urgent": "5", "high": "4", "default": "3", "low": "2"}
NTFY_TAGS = {"urgent": "rotating_light", "high": "warning", "default": "information_source", "low": "zzz"}
PUSHOVER_PRIORITY = {"urgent": 2, "high": 1, "default": 0, "low": -1}
REMOTE = ("ntfy", "pushover", "email")  # channels that reach you away from the Mac
DEFAULT_SOUND = "/System/Library/Sounds/Sosumi.aiff"


def delivered(results):
    """Did a send() reach the user? With a remote channel enabled only that counts: a sound or banner on an
    unattended Mac must not hide a failed push."""
    remote = [ok for name, ok in results.items() if name in REMOTE]
    return any(remote) if remote else (not results or any(results.values()))


def _run(cmd, timeout=60):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        log.debug("%s failed: %s", cmd[0], e)
        return None


def _run_until(cmd, timeout, should_stop, poll=0.3):
    """Run cmd but terminate it as soon as should_stop() is true or timeout passes. Returns True if interrupted."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log.debug("%s failed: %s", cmd[0], e)
        return False
    end = time.time() + timeout
    while p.poll() is None:
        if should_stop() or time.time() > end:
            try:
                p.terminate()
                p.wait(3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            return True
        time.sleep(poll)
    return False


def _ascii(s, limit=200):
    return (s or "").encode("ascii", "replace").decode("ascii")[:limit]


def _osa(s):
    return (s or "").replace("\\", "\\\\").replace('"', '\\"')


class AlarmLoop(threading.Thread):
    """Repeats a sound and a spoken phrase until the ACK file appears, stop() is called, or max_seconds pass."""

    def __init__(self, phrase, sound, ack_path, max_seconds, on_ack=None):
        super().__init__(daemon=True)
        self.phrase = phrase
        self.sound = sound
        self.ack_path = ack_path
        self.max_seconds = max_seconds
        self.on_ack = on_ack
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def _acked(self):
        if os.path.exists(self.ack_path):
            try:
                os.remove(self.ack_path)
            except OSError:
                pass
            return True
        return False

    def run(self):
        end = time.time() + self.max_seconds

        def stop():
            return self.stop_event.is_set() or os.path.exists(self.ack_path)

        while not stop() and time.time() < end:
            if os.path.exists(self.sound):
                _run_until(["afplay", self.sound], 15, stop)
            if stop():
                break
            _run_until(["say", "-r", "185", self.phrase], 20, stop)
            self.stop_event.wait(1.0)
        if self._acked():
            log.info("alarm acknowledged")
            if self.on_ack:
                self.on_ack()
        else:
            log.info("alarm loop ended")


_once_lock = threading.Lock()


class Notifier:
    def __init__(self, cfg, project_dir):
        self.cfg = cfg or {}
        self.project_dir = project_dir
        self.ack_path = os.path.join(project_dir, "ACK")
        self._alarm = None
        self._once = None
        self._muted_until = 0.0

    # ---------------------------------------------------------------- public
    def send(self, title, message, priority="default", url=None, speak=None, only=None):
        """Fan out to every enabled channel (local alarm first: it is asynchronous and must not wait on the network).
        `only` limits it to those channel names. Returns {channel: ok}."""
        results = {}
        for name, fn in (("local_alarm", self._local_alarm), ("ntfy", self._ntfy), ("pushover", self._pushover),
                         ("email", self._email), ("banner", self._banner)):
            ch = self.cfg.get(name) or {}
            if not ch.get("enabled") or (only is not None and name not in only):
                continue
            try:
                fn(ch, title, message, priority, url, speak)
                results[name] = True
            except Exception as e:
                log.warning("notify via %s failed: %s", name, e)
                results[name] = False
        return results

    def ack(self):
        with open(self.ack_path, "w") as f:
            f.write(str(time.time()))

    def alarm_active(self):
        return bool(self._alarm and self._alarm.is_alive())

    def wait_alarm(self, timeout=None):
        for t in (self._alarm, self._once):
            if t:
                t.join(timeout)

    def stop_alarm(self):
        if self._alarm:
            self._alarm.stop()

    # ---------------------------------------------------------------- channels
    def _ntfy(self, ch, title, message, priority, url, speak):
        base = (ch.get("url") or "https://ntfy.sh").rstrip("/")
        topic = (ch.get("topic") or "").strip()
        if not topic:
            raise RuntimeError("ntfy topic not set")
        headers = {
            "Title": _ascii(title, 120),
            "Priority": NTFY_PRIORITY.get(priority, "3"),
            "Tags": NTFY_TAGS.get(priority, "information_source"),
            "Content-Type": "text/plain; charset=utf-8",
        }
        if url:
            headers["Click"] = url
        req = urllib.request.Request("%s/%s" % (base, urllib.parse.quote(topic)), data=message.encode("utf-8"),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status >= 300:
                raise RuntimeError("ntfy HTTP %s" % resp.status)

    def _pushover(self, ch, title, message, priority, url, speak):
        fields = {
            "token": ch.get("token", ""), "user": ch.get("user", ""),
            "title": title[:250], "message": message[:1024],
            "priority": str(PUSHOVER_PRIORITY.get(priority, 0)),
        }
        if url:
            fields["url"] = url
        if fields["priority"] == "2":
            fields["retry"] = "30"
            fields["expire"] = "900"
        if ch.get("sound"):
            fields["sound"] = ch["sound"]
        req = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                     data=urllib.parse.urlencode(fields).encode("utf-8"), method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status >= 300:
                raise RuntimeError("pushover HTTP %s" % resp.status)

    def _email(self, ch, title, message, priority, url, speak):
        msg = EmailMessage()
        msg["Subject"] = "[Seat watcher] " + title
        msg["From"] = ch.get("username", "")
        msg["To"] = ch.get("to") or ch.get("username", "")
        msg.set_content(message + ("\n\n" + url if url else ""))
        host, port = ch.get("smtp_host", "smtp.gmail.com"), int(ch.get("smtp_port", 465))
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as s:
                s.login(ch.get("username", ""), ch.get("app_password", ""))
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as s:
                s.starttls()
                s.login(ch.get("username", ""), ch.get("app_password", ""))
                s.send_message(msg)

    def _banner(self, ch, title, message, priority, url, speak):
        script = 'display notification "%s" with title "%s"' % (_osa(message[:200]), _osa(title[:80]))
        if speak and priority in ("urgent", "high"):
            script += ' sound name "Sosumi"'
        r = _run(["osascript", "-e", script], timeout=10)
        if r is None or r.returncode != 0:
            raise RuntimeError("osascript rc=%s %s" % (getattr(r, "returncode", "?"), getattr(r, "stderr", "")))

    def _local_alarm(self, ch, title, message, priority, url, speak):
        if not speak:
            return  # only seat news makes noise; token and health messages stay silent (they can come at 4 am)
        phrase = speak
        sound = os.path.expanduser(ch.get("sound") or DEFAULT_SOUND)
        if not os.path.exists(sound):
            log.warning("alarm sound %s not found; using speech only", sound)
        mute_seconds = int(ch.get("ack_mute_seconds", 900))

        def on_ack():
            self._muted_until = time.time() + mute_seconds
            log.info("local alarm muted for %ds after ack (pushes continue)", mute_seconds)

        if not self.alarm_active():
            # An --ack given while nothing was ringing: honor its mute, but never let the file silence later alerts.
            try:
                acked_at = os.path.getmtime(self.ack_path)
                os.remove(self.ack_path)
                self._muted_until = max(self._muted_until, acked_at + mute_seconds)
            except OSError:
                pass

        if priority == "urgent":
            if self.alarm_active():
                self._alarm.phrase = phrase  # announce the newest opening
                return
            if time.time() < self._muted_until:
                log.info("local alarm muted after ack; not re-arming")
                return
            self._alarm = AlarmLoop(phrase, sound, self.ack_path, int(ch.get("max_seconds", 300)), on_ack=on_ack)
            self._alarm.start()
        elif priority == "high":
            def stop():
                return os.path.exists(self.ack_path) or self.alarm_active()

            def once():
                with _once_lock:  # never talk over another 'high' alert
                    if stop():
                        return
                    if os.path.exists(sound):
                        _run_until(["afplay", sound], 15, stop)
                    _run_until(["say", "-r", "185", phrase], 20, stop)
            self._once = threading.Thread(target=once, daemon=True)
            self._once.start()
