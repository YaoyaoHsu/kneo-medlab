"""Offline regression tests for the original monitor, without a board or a LINE account."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "medlab_live_events"))
from event_state import SlotState


class SlotTests(unittest.TestCase):
    def setUp(self):
        self.state = SlotState()

    def series(self, *items):
        events = []
        for start, label, offsets in items:
            for delta in offsets:
                event = self.state.observe(label, start + delta)
                if event is not None:
                    events.append(event)
        return events

    def test_three_frames_and_a_second(self):
        self.assertEqual(self.series((0, "empty", (0, .3, .75))), [])
        self.assertEqual(self.state.observe("empty", 1.0), "pickup")

    def test_two_frames_are_not_enough(self):
        self.assertEqual(self.series((0, "empty", (0, 1.2))), [])

    def test_unknown_interrupts_candidate(self):
        self.assertEqual(self.series((0, "empty", (0, .5)), (.8, "unknown", (0,)),
                                     (1, "empty", (0, .6))), [])

    def test_empty_does_not_repeat(self):
        self.assertEqual(self.series((0, "empty", (0, .5, 1, 2, 3, 4, 5))), ["pickup"])

    def test_return_allows_next_pickup(self):
        frames = (0, .5, 1)
        self.assertEqual(self.series((0, "empty", frames), (2, "present", frames),
                                     (4, "empty", frames)), ["pickup", "return", "pickup"])

    def test_long_gap_requires_new_baseline(self):
        frames = (0, .5, 1)
        self.assertEqual(self.series((0, "present", (0,)), (3, "empty", frames),
                                     (5, "present", frames)), [])
        self.assertEqual(self.series((7, "empty", frames)), ["pickup"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
