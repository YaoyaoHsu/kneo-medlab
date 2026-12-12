"""One latching pickup counter per fixed bottle position."""
from time import monotonic


class SlotState:
    def __init__(self, hold_seconds=1.0, max_gap=2.5):
        self.hold_seconds = hold_seconds
        self.max_gap = max_gap
        self.stable = "present"  # All three bottles have passed the start check.
        self.candidate = None
        self.frames = 0
        self.since = 0.0
        self.last = None

    def observe(self, label, now=None):
        now = monotonic() if now is None else now
        if self.last is not None and now - self.last > self.max_gap:
            self.stable, self.candidate = None, None
        self.last = now
        if self.stable is None and label != "present":
            self.candidate = None
            return None
        if label not in ("present", "empty") or label == self.stable:
            self.candidate = None
            return None
        if label != self.candidate:
            self.candidate, self.since, self.frames = label, now, 1
            return None
        self.frames += 1
        if self.frames < 3 or now - self.since < self.hold_seconds:
            return None
        old, self.stable, self.candidate = self.stable, label, None
        if old == "present" and label == "empty":
            return "pickup"
        if old == "empty" and label == "present":
            return "return"
        return None
