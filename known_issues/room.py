"""An accepted room transfer places the updated public interval in the target room."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from caldesk.ical import ICalendarReader
from caldesk.scenario import build_world
from caldesk.time_utils import local


class RoomTransferTest(unittest.TestCase):
    def test_public_calendar_names_the_room_that_was_booked(self):
        world = build_world()
        original = local(2026, 11, 18, 10, 0)
        target = local(2026, 11, 5, 16, 0)
        target_room = "接待室A"

        def rooms_at_target():
            exported = ICalendarReader().parse(world.lender.export())[0]
            rooms = []
            for event in exported["_children"]:
                if event["_name"] != "VEVENT":
                    continue
                props = {key: value for key, _, value in event["_props"]}
                if props.get("DTSTART") == "20261105T210000Z":
                    rooms.append(props["LOCATION"])
            return rooms

        self.assertEqual(rooms_at_target(), [], "control: the target interval starts out free")
        receipt = world.engine.reschedule_instance("north-biweekly", original, target, target_room)
        self.assertEqual(receipt.action, "RESCHEDULE", "control: the transfer is accepted")
        self.assertEqual(receipt.new_start, target, "control: the updated time is confirmed")
        self.assertEqual(rooms_at_target(), [target_room],
                         "D3: the confirmed target room must appear in the public occupancy")


if __name__ == "__main__":
    unittest.main()
