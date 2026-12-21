"""Clocks: real time for live/paper runs, a settable one for backtests and tests."""
import time


class LiveClock:
    def now(self) -> int:
        return int(time.time() * 1000)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SimClock:
    def __init__(self, t: int = 0):
        self.t = int(t)

    def now(self) -> int:
        return self.t

    def set(self, t: int) -> None:
        if t < self.t:
            raise ValueError(f"simulated time can't go backwards ({t} < {self.t})")
        self.t = int(t)

    def sleep(self, seconds: float) -> None:
        self.t += int(seconds * 1000)
