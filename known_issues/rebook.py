"""An accepted second reschedule replaces the prior public time for that booking."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from caldesk.ical import ICalendarReader
from caldesk.scenario import build_world
from caldesk.time_utils import as_utc, local


class RepeatRescheduleTest(unittest.TestCase):
    def test_second_accepted_time_is_published(self):
        world = build_world()
        original = local(2026, 11, 18, 10, 0)
        first = local(2026, 11, 4, 16, 0)
        second = local(2026, 11, 5, 16, 0)

        def changed_slots():
            exported = ICalendarReader().parse(world.lender.export())[0]
            relevant = {as_utc(t).strftime("%Y%m%dT%H%M%SZ") for t in (first, second)}
            starts = []
            for event in exported["_children"]:
                if event["_name"] != "VEVENT":
                    continue
                props = {key: value for key, _, value in event["_props"]}
                if props.get("LOCATION") == "接待室B" and props.get("DTSTART") in relevant:
                    starts.append(props["DTSTART"])
            return starts

        first_receipt = world.engine.reschedule_instance("north-biweekly", original, first, None)
        self.assertEqual(first_receipt.new_start, first, "control: first request is accepted")
        self.assertEqual(changed_slots(), ["20261104T210000Z"], "control: first change is published")
        second_receipt = world.engine.reschedule_instance("north-biweekly", original, second, None)
        self.assertEqual(second_receipt.new_start, second, "control: second request is accepted")
        self.assertEqual(changed_slots(), ["20261105T210000Z"],
                         "D2: public calendar must follow the latest accepted time")


if __name__ == "__main__":
    unittest.main()
