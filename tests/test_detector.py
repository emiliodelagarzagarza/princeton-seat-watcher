import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import detector as d  # noqa: E402


def c(cap, enr, status="Closed"):
    return {"course_id": "005128", "capacity": cap, "enrollment": enr,
            "status": "O" if status == "Open" else "C", "pu_calc_status": status, "seat_status": status}


T = {"22731": {"label": "C02B", "primary": True}, "22730": {"label": "C02A", "primary": False}}


class DetectorTests(unittest.TestCase):
    def test_primary_closed_to_open_is_urgent(self):
        a = d.diff({"22731": c(24, 27)}, {"22731": c(24, 23, "Open")}, T, 1000, {})
        self.assertEqual([x.tier for x in a], [d.T1_OPEN])
        self.assertEqual(a[0].priority, "urgent")
        self.assertIn("1 open seat", a[0].message)
        self.assertEqual(a[0].key, "open:22731")

    def test_first_poll_open_fires(self):
        a = d.diff({}, {"22731": c(24, 20, "Open")}, T, 1000, {})
        self.assertEqual([x.tier for x in a], [d.T1_OPEN])

    def test_primary_open_repeats_only_after_interval(self):
        cur = {"22731": c(24, 23, "Open")}
        self.assertEqual(d.diff(cur, cur, T, 1030, {"open:22731": 1000}, 60), [])
        a = d.diff(cur, cur, T, 1061, {"open:22731": 1000}, 60)
        self.assertEqual([x.tier for x in a], [d.T1_OPEN])

    def test_unchanged_closed_is_silent(self):
        cur = {"22731": c(24, 27), "22730": c(24, 26)}
        self.assertEqual(d.diff(cur, cur, T, 1, {}), [])

    def test_drop_while_closed(self):
        a = d.diff({"22731": c(24, 27)}, {"22731": c(24, 26)}, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.T2_DROP])
        self.assertIn("27 -> 26", a[0].message)
        self.assertIn("Need 3 more drop(s)", a[0].message)
        self.assertEqual(a[0].key, "drop:22731:26")
        self.assertEqual(a[0].priority, "high")

    def test_free_but_closed_primary_repeats(self):
        a = d.diff({"22731": c(24, 24)}, {"22731": c(24, 23)}, T, 1000, {})
        self.assertEqual([x.tier for x in a], [d.T4_FREE_CLOSED])
        self.assertEqual(a[0].priority, "high")
        self.assertIn("1 free seat", a[0].message)
        self.assertEqual(a[0].key, "freeclosed:22731")
        cur = {"22731": c(24, 23)}
        self.assertEqual(d.diff(cur, cur, T, 1500, {"freeclosed:22731": 1000}, 60, 1800), [])
        a = d.diff(cur, cur, T, 2801, {"freeclosed:22731": 1000}, 60, 1800)
        self.assertEqual([x.tier for x in a], [d.T4_FREE_CLOSED])

    def test_free_but_closed_sibling_once(self):
        a = d.diff({"22730": c(24, 26)}, {"22730": c(15, 12)}, T, 1000, {})
        self.assertEqual([x.tier for x in a], [d.T4_FREE_CLOSED])
        self.assertEqual(a[0].priority, "default")
        cur = {"22730": c(15, 12)}
        self.assertEqual(d.diff(cur, cur, T, 99999, {"freeclosed:22730": 1000}), [])

    def test_free_but_closed_on_first_poll(self):
        a = d.diff({}, {"22731": c(15, 12)}, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.T4_FREE_CLOSED])

    def test_free_then_open_is_seat_open(self):
        a = d.diff({"22731": c(24, 23)}, {"22731": c(24, 23, "Open")}, T, 1, {"freeclosed:22731": 0})
        self.assertEqual([x.tier for x in a], [d.T1_OPEN])

    def test_open_status_but_full_is_not_a_seat(self):
        a = d.diff({"22731": c(24, 27)}, {"22731": c(24, 24, "Open")}, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.T2_DROP])

    def test_open_but_over_enrolled_is_not_a_seat(self):
        a = d.diff({"22731": c(24, 27, "Open")}, {"22731": c(24, 27, "Open")}, T, 1, {})
        self.assertEqual(a, [])

    def test_sibling_open_once(self):
        prev = {"22730": c(24, 26)}
        cur = {"22730": c(24, 20, "Open")}
        a = d.diff(prev, cur, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.T3_SIBLING])
        self.assertEqual(a[0].priority, "high")
        self.assertEqual(d.diff(cur, cur, T, 500, {"sibling:22730": 1}), [])

    def test_canceled_once(self):
        canceled = {"course_id": "005128", "capacity": 0, "enrollment": 0, "status": "C",
                    "pu_calc_status": "Canceled", "seat_status": "Canceled"}
        a = d.diff({"22731": c(24, 10)}, {"22731": canceled}, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.INFO])
        self.assertIn("Canceled", a[0].message)
        self.assertEqual(d.diff({"22731": canceled}, {"22731": canceled}, T, 2, {"canceled:22731": 1}), [])

    def test_unlimited_capacity(self):
        a = d.diff({}, {"22731": c(999, 1500, "Open")}, T, 1, {})
        self.assertEqual(a[0].tier, d.T1_OPEN)
        self.assertIn("unlimited", a[0].message)

    def test_missing_after_present(self):
        a = d.diff({"22731": c(24, 27)}, {}, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.INFO])
        self.assertIn("no longer appears", a[0].message)
        self.assertEqual(d.diff({}, {}, T, 1, {}), [])
        self.assertEqual(d.diff({"22731": c(24, 27)}, {}, T, 2, {"missing:22731": 1}), [])

    def test_seat_gone_again(self):
        a = d.diff({"22731": c(24, 23, "Open")}, {"22731": c(24, 24)}, T, 1, {})
        self.assertEqual([x.tier for x in a], [d.INFO])
        self.assertEqual(a[0].priority, "low")
        self.assertIn("closed again", a[0].message)

    def test_long_opening_repeats_slow_down(self):
        o = {"22731": c(24, 20, "Open")}

        def fires(since_open, since_alert):
            return bool(d.diff(o, o, T, 10000, {"open:22731": 10000 - since_alert}, open_since={"22731": 10000 - since_open}))
        self.assertTrue(fires(300, 61))
        self.assertFalse(fires(700, 61))
        self.assertTrue(fires(4000, 1801))

    def test_none_fields_are_safe(self):
        weird = {"course_id": "005128", "capacity": None, "enrollment": None, "status": "", "pu_calc_status": "Open"}
        a = d.diff({}, {"22731": weird}, T, 1, {})  # listed Open with unreadable counts: alert anyway
        self.assertEqual([x.tier for x in a], [d.T1_OPEN])
        self.assertIn("unknown number", a[0].message)
        weird["pu_calc_status"] = "Closed"
        self.assertEqual(d.diff({}, {"22731": weird}, T, 1, {}), [])

    def test_summary(self):
        s = d.summary({"22731": c(24, 27)}, T)
        self.assertIn("C02B 27/24 Closed", s)
        self.assertIn("C02A missing", s)


if __name__ == "__main__":
    unittest.main()
