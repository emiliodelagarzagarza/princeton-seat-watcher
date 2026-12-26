#!/usr/bin/env python3
"""Atomic JSON persistence for the watcher's small state file."""
import json
import os
import tempfile

DEFAULT = {
    "last_seats": {},          # {class_number: seat dict} from the last successful poll
    "open_since": {},          # {class number: epoch seconds}
    "last_alerts": {},         # {alert key: epoch seconds}
    "last_poll_ts": 0,
    "last_ok_ts": 0,
    "polls": 0,
    "consecutive_failures": 0,
    "last_failure": "",
    "failing_since": 0,
    "health": {},              # delivery state of the "paused" and "blind" messages
    "next_poll_ts": 0,
    "last_heartbeat_date": "",
    "token_set_ts": 0,
    "token_expired_since": 0,
    "token_by": "",
    "refresh": {},             # last automatic token refresh: {ts, ok, note}
    "history": [],             # newest last, for the dashboard
    "started_ts": 0,
}


def load(path):
    st = json.loads(json.dumps(DEFAULT))
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            st.update(data)
    except (OSError, ValueError):
        pass
    return st


def save(path, st):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
