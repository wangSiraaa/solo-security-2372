"""D2/D3 修复回归：二次改时跟随最新日期、改房目标进入公开忙闲。

与 ``known_issues/rebook.py``、``known_issues/room.py`` 同一断言，
但纳入 ``tests/`` 的 unittest 发现，保证 ``unittest discover`` 全量守门。
"""

import unittest
from datetime import timedelta

from caldesk.ical import ICalendarReader, ICalendarWriter
from caldesk.scenario import FIXED_DTSTAMP, build_world
from caldesk.time_utils import local


def _b_booked_starts(world, location="接待室B"):
    exported = ICalendarReader().parse(world.lender.export())[0]
    starts = []
    for event in exported["_children"]:
        if event["_name"] != "VEVENT":
            continue
        props = {key: value for key, _, value in event["_props"]}
        if props.get("LOCATION") == location and props.get("DTSTART"):
            starts.append(props["DTSTART"])
    return starts


class LatestRescheduleTests(unittest.TestCase):
    def test_second_reschedule_replaces_prior_public_time(self):
        world = build_world()
        original = local(2026, 11, 18, 10, 0)
        first = local(2026, 11, 4, 16, 0)
        second = local(2026, 11, 5, 16, 0)

        r1 = world.engine.reschedule_instance(
            "north-biweekly", original, first, None,
            moment=local(2026, 11, 1, 9, 0))
        self.assertEqual(r1.new_start, first)
        self.assertIn("20261104T210000Z", _b_booked_starts(world))

        r2 = world.engine.reschedule_instance(
            "north-biweekly", original, second, None,
            moment=local(2026, 11, 2, 9, 0))
        self.assertEqual(r2.new_start, second)
        starts = _b_booked_starts(world)
        self.assertIn("20261105T210000Z", starts)
        self.assertNotIn("20261104T210000Z", starts)
        # 同一 RECURRENCE-ID 只有一份最新例外，但两次接受各有回执
        series = world.north.get("north-biweekly")
        self.assertEqual(len([ov for ov in series.overrides
                             if ov.recurrence_id == original]), 1)
        self.assertEqual(len(world.north.receipts), 2)

    def test_room_transfer_names_target_room_in_public_calendar(self):
        world = build_world()
        original = local(2026, 11, 18, 10, 0)
        target = local(2026, 11, 5, 16, 0)
        receipt = world.engine.reschedule_instance(
            "north-biweekly", original, target, "接待室A")
        self.assertEqual(receipt.action, "RESCHEDULE")
        exported = ICalendarReader().parse(world.lender.export())[0]
        rooms = []
        for event in exported["_children"]:
            if event["_name"] != "VEVENT":
                continue
            props = {key: value for key, _, value in event["_props"]}
            if props.get("DTSTART") == "20261105T210000Z":
                rooms.append(props["LOCATION"])
        self.assertEqual(rooms, ["接待室A"])
        # 引擎忙闲口径同样落在目标房间
        self.assertIn((target, target + timedelta(hours=1)),
                      world.engine.schedule_busy("接待室A"))
        self.assertFalse(any(s == target for s, _ in
                             world.engine.schedule_busy("接待室B")))

    def test_second_time_only_change_keeps_previously_moved_room(self):
        world = build_world()
        rid = local(2026, 11, 18, 10, 0)
        world.engine.reschedule_instance(
            "north-biweekly", rid, local(2026, 11, 5, 16, 0), "接待室A")
        # 二次只改时间、不改房间 → 房间应保留为接待室A
        world.engine.reschedule_instance(
            "north-biweekly", rid, local(2026, 11, 6, 16, 0), None)
        exported = ICalendarReader().parse(world.lender.export())[0]
        rooms = [props["LOCATION"] for ev in exported["_children"]
                 if ev["_name"] == "VEVENT"
                 for props in [{k: v for k, _, v in ev["_props"]}]
                 if props.get("DTSTART") == "20261106T210000Z"]
        self.assertEqual(rooms, ["接待室A"])

    def test_room_override_roundtrips_through_internal_ical(self):
        world = build_world()
        rid = local(2026, 11, 18, 10, 0)
        world.engine.reschedule_instance(
            "north-biweekly", rid, local(2026, 11, 5, 16, 0), "接待室A")
        ics = ICalendarWriter(dtstamp=FIXED_DTSTAMP).write_internal(
            world.north.series)
        self.assertIn("LOCATION:接待室A", ics)
        reloaded = ICalendarReader().load_series(
            ics, world.rooms, owner="desk-north")
        moved = next(ov for ov in reloaded[0].overrides if ov.is_reschedule)
        self.assertEqual(moved.room.name, "接待室A")
        occ = reloaded[0].effective_occurrences()
        self.assertTrue(any(s == local(2026, 11, 5, 16, 0) for s, _, _ in occ))

    def test_cancel_after_reschedule_replaces_exception(self):
        world = build_world()
        rid = local(2026, 11, 18, 10, 0)
        world.engine.reschedule_instance(
            "north-biweekly", rid, local(2026, 11, 5, 16, 0), "接待室A")
        world.engine.cancel_instance("north-biweekly", rid)
        series = world.north.get("north-biweekly")
        self.assertEqual(len(series.overrides), 1)
        self.assertTrue(series.overrides[0].cancelled)
        self.assertFalse(any(s.strftime("%Y-%m-%d") == "2026-11-05"
                             for s, _, _ in series.effective_occurrences()))


if __name__ == "__main__":
    unittest.main()
