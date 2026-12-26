#!/usr/bin/env python3
"""Pure seat-change logic. No I/O and no clocks: callers pass timestamps in, so this is fully unit-testable.

Tiers
  SEAT_OPEN        primary target is Open with capacity > enrollment. Urgent; repeats every t1_repeat_seconds while
                   open, and every LONG_REPEAT once it has been open for LONG_OPEN (you have surely noticed by then).
  SIBLING_OPEN     a non-primary watched section became Open. High; once per transition.
  FREE_BUT_CLOSED  enrollment < capacity but pu_calc_status is not Open (manual close / instructor consent).
                   Once per transition; the primary target repeats every free_closed_repeat_seconds.
  DROP             enrollment fell but the section is still full. Progress signal; once per new count.
  INFO             canceled / vanished / seat gone again. Once per transition.

Status rule follows TigerSnatch (src/monitor_utils.py): pu_calc_status must be exactly "Open";
capacity >= 999 means unlimited (registrar class_search.js calculateSeatsOpenForClass).
"""
from collections import namedtuple

T1_OPEN = "SEAT_OPEN"
T2_DROP = "DROP"
T3_SIBLING = "SIBLING_OPEN"
T4_FREE_CLOSED = "FREE_BUT_CLOSED"
INFO = "INFO"
UNLIMITED = 999
LONG_OPEN = 600
LONG_REPEAT = 1800

Alert = namedtuple("Alert", "tier class_number label title message priority key")
# priority is one of: urgent, high, default, low


def is_unlimited(cap):
    return cap is not None and cap >= UNLIMITED


def open_seats(c):
    cap, enr = c.get("capacity"), c.get("enrollment")
    if is_unlimited(cap):
        return 10 ** 6
    if cap is None or enr is None:
        return 0
    return cap - enr


def seat_state(c):
    """'open' | 'closed' | 'canceled'"""
    if not c:
        return None
    st = (c.get("pu_calc_status") or "").strip().lower()
    if st.startswith("cancel"):
        return "canceled"
    unreadable = c.get("capacity") is None or c.get("enrollment") is None
    if st == "open" and (unreadable or open_seats(c) > 0):
        return "open"  # listed Open but the counts are unreadable: a false alarm beats a missed seat
    return "closed"


def fmt(c):
    if not c:
        return "missing"
    cap, enr = c.get("capacity"), c.get("enrollment")
    caps = "inf" if is_unlimited(cap) else ("?" if cap is None else str(cap))
    return "%s/%s %s" % ("?" if enr is None else enr, caps, c.get("pu_calc_status") or "?")


def diff(prev, cur, targets, now, last_alerts, t1_repeat_seconds=60, free_closed_repeat_seconds=1800,
         open_since=None):
    """Compare previous vs current seat snapshots for the watched class numbers.

    prev, cur:    {class_number: {capacity, enrollment, pu_calc_status, ...}}
    targets:      {class_number: {"label": str, "primary": bool}}
    now:          epoch seconds
    last_alerts:  {alert.key: epoch seconds of the last time that key fired}
    open_since:   {class_number: epoch seconds when it was first seen open}, to slow the repeats down
    Returns a list of Alert. The caller records alert.key -> now after sending.
    """
    prev = prev or {}
    last_alerts = last_alerts or {}
    alerts = []
    for cn, meta in targets.items():
        label = meta.get("label", cn)
        primary = bool(meta.get("primary"))
        c = cur.get(cn)
        p = prev.get(cn)
        if c is None:
            key = "missing:" + cn
            if p is not None and key not in last_alerts:
                alerts.append(Alert(INFO, cn, label, "Section vanished: %s" % label,
                                    "%s (class %s) no longer appears in the seats feed." % (label, cn), "default", key))
            continue
        state, pstate = seat_state(c), seat_state(p)
        if state == "canceled":
            key = "canceled:" + cn
            if pstate != "canceled" and key not in last_alerts:
                alerts.append(Alert(INFO, cn, label, "Section canceled: %s" % label,
                                    "%s (class %s) is now Canceled." % (label, cn), "default", key))
            continue
        if state == "open":
            n = open_seats(c)
            n_s = "unlimited" if is_unlimited(c.get("capacity")) else (str(n) if n > 0 else "an unknown number of")
            if primary:
                key = "open:" + cn
                long_open = now - (open_since or {}).get(cn, now) >= LONG_OPEN
                repeat = max(t1_repeat_seconds, LONG_REPEAT) if long_open else t1_repeat_seconds
                if pstate != "open" or (now - last_alerts.get(key, 0)) >= repeat:
                    alerts.append(Alert(T1_OPEN, cn, label, "SEAT OPEN: %s" % label,
                                        "%s has %s open seat(s) [%s]. Go enroll in TigerHub NOW." % (label, n_s, fmt(c)),
                                        "urgent", key))
            else:
                key = "sibling:" + cn
                if pstate != "open":
                    alerts.append(Alert(T3_SIBLING, cn, label, "Alt section open: %s" % label,
                                        "%s has %s open seat(s) [%s]." % (label, n_s, fmt(c)),
                                        "high", key))
            continue
        # state == closed
        if pstate == "open":
            alerts.append(Alert(INFO, cn, label, "Seat gone: %s" % label,
                                "%s closed again [%s]." % (label, fmt(c)), "low", "closed:%s:%d" % (cn, int(now))))
        if open_seats(c) > 0:
            # Seats exist by the numbers but the registrar does not call it Open: manual close or consent required.
            key = "freeclosed:" + cn
            was_free_closed = pstate == "closed" and open_seats(p) > 0
            repeat = primary and (now - last_alerts.get(key, 0)) >= free_closed_repeat_seconds
            if not was_free_closed or repeat:
                n = open_seats(c)
                alerts.append(Alert(T4_FREE_CLOSED, cn, label, "Seats free but Closed: %s" % label,
                                    "%s shows %s free seat(s) by the numbers [%s] but is not listed Open "
                                    "(instructor consent or manual close?). Try TigerHub anyway or email the instructor."
                                    % (label, "unlimited" if is_unlimited(c.get("capacity")) else n, fmt(c)),
                                    "high" if primary else "default", key))
            continue
        if p and c.get("enrollment") is not None and p.get("enrollment") is not None and c["enrollment"] < p["enrollment"]:
            cap = c.get("capacity")
            need = ""
            if cap is not None and not is_unlimited(cap):
                gap = c["enrollment"] - cap + 1
                if gap > 0:
                    need = " Need %d more drop(s) before a seat exists." % gap
            alerts.append(Alert(T2_DROP, cn, label, "Drop in %s" % label,
                                "%s enrollment %d -> %d (cap %s, %s).%s" % (
                                    label, p["enrollment"], c["enrollment"],
                                    "inf" if is_unlimited(cap) else cap, c.get("pu_calc_status") or "?", need),
                                "high" if primary else "default", "drop:%s:%d" % (cn, c["enrollment"])))
    return alerts


def summary(cur, targets):
    return " | ".join("%s %s" % (meta.get("label", cn), fmt(cur.get(cn))) for cn, meta in targets.items())
