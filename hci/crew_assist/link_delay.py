"""One-way delay between the phone page and the sim.

The ISS is close enough that the speed of light is about a millisecond. The
delay crew actually notice is the TDRSS relay and the ground route. That loop
is commonly described as roughly 1–3 seconds one way, and it wanders. These
presets sit on that scale and add a little jitter. Command packets and
telemetry samples each draw their own delay, so a round trip is about twice
the preset.

The default is off: the sim is on the same machine as the page. The dead-man
heartbeat is not delayed. It watches the phone's LAN poll of this server, and
a lost phone must still stop the robot inside HCI_HEARTBEAT_S.
"""
from __future__ import annotations

import os
import random
import threading
from typing import Callable, Optional

# name -> (one-way seconds, jitter seconds, label)
PRESETS = {
    "off": (0.0, 0.0, "Off"),
    "iss-short": (1.0, 0.15, "ISS short · 1s"),
    "iss-typical": (2.0, 0.25, "ISS typical · 2s"),
    "iss-long": (3.0, 0.40, "ISS long · 3s"),
}


class LinkModel:
    def __init__(self, mean_s: float, jitter_s: float, name: str = "custom", rng=None):
        if mean_s < 0 or jitter_s < 0:
            raise ValueError("delay must be >= 0")
        if jitter_s > mean_s:
            raise ValueError("jitter must not exceed the delay")
        self.mean_s = float(mean_s)
        self.jitter_s = float(jitter_s)
        self.name = name
        self._rng = rng or random.Random()

    @property
    def enabled(self) -> bool:
        return self.mean_s > 0

    @property
    def label(self) -> str:
        spec = PRESETS.get(self.name)
        if spec is not None:
            return spec[2]
        return "Custom · %.1fs" % self.mean_s

    def sample(self) -> float:
        if self.mean_s <= 0:
            return 0.0
        if self.jitter_s <= 0:
            return self.mean_s
        draw = self.mean_s + self._rng.uniform(-self.jitter_s, self.jitter_s)
        return max(0.0, draw)

    def public(self) -> dict:
        return {
            "preset": self.name,
            "mean_s": self.mean_s,
            "jitter_s": self.jitter_s,
            "label": self.label,
            "one_way": True,
        }

    @classmethod
    def from_preset(cls, name: str) -> "LinkModel":
        try:
            mean_s, jitter_s, _label = PRESETS[name]
        except KeyError:
            raise ValueError("unknown link preset %s" % name) from None
        return cls(mean_s, jitter_s, name=name)

    @classmethod
    def from_env(cls) -> "LinkModel":
        raw = os.environ.get("HCI_LINK_DELAY_S")
        if raw is not None and raw.strip() != "":
            mean_s = float(raw)
            jitter_raw = os.environ.get("HCI_LINK_JITTER_S")
            jitter_s = float(jitter_raw) if jitter_raw else 0.0
            return cls(mean_s, jitter_s, name="custom")
        name = (os.environ.get("HCI_LINK_PRESET") or "off").strip() or "off"
        return cls.from_preset(name)


class DelayBuffer:
    """Hold samples until their own one-way delay has elapsed."""

    def __init__(self, link: LinkModel, clock: Callable[[], float]):
        self.link = link
        self.clock = clock
        self._items = []
        self._current = None
        self._lock = threading.Lock()

    def push(self, value, now: Optional[float] = None) -> None:
        now = self.clock() if now is None else now
        ready = now + self.link.sample()
        with self._lock:
            self._items.append((ready, now, value))
            if len(self._items) > 64:
                self._items = self._items[-64:]
            self._release(now)

    def latest(self):
        """Return (age_s, value) for the newest sample that is due, or (None, None)."""
        now = self.clock()
        with self._lock:
            self._release(now)
            if self._current is None:
                return None, None
            taken, value = self._current
            return now - taken, value

    def _release(self, now: float) -> None:
        due = [item for item in self._items if item[0] <= now]
        if not due:
            return
        self._items = [item for item in self._items if item[0] > now]
        _ready, taken, value = due[-1]
        self._current = (taken, value)


class Uplink:
    """Delay command packets. STOP cancels packets that have not been delivered."""

    def __init__(
        self,
        link: LinkModel,
        deliver: Callable[[dict], None],
        clock: Callable[[], float],
    ):
        self.link = link
        self._deliver = deliver
        self.clock = clock
        self._pending = []
        self._epoch = 0
        self._lock = threading.Lock()

    def schedule(self, kind: str, payload, label: str) -> dict:
        delay = 0.0 if not self.link.enabled else self.link.sample()
        now = self.clock()
        with self._lock:
            item = {
                "kind": kind,
                "payload": payload,
                "label": label,
                "delay_s": delay,
                "ready_at": now + delay,
                "sent_at": now,
                "epoch": self._epoch,
            }
            if delay <= 0:
                deliver_now = True
            else:
                if kind == "stop":
                    self._pending = [p for p in self._pending if p["kind"] != "stop"]
                self._pending.append(item)
                deliver_now = False
        item["delivered"] = False
        if deliver_now and self._current(item):
            self._deliver(item)
            item["delivered"] = True
        return item

    def _current(self, item) -> bool:
        with self._lock:
            return item["epoch"] == self._epoch

    def cancel_commands(self) -> int:
        """Drop commands that have not reached the sim. In-flight deliveries are ignored."""
        with self._lock:
            self._epoch += 1
            before = len(self._pending)
            self._pending = [p for p in self._pending if p["kind"] == "stop"]
            # Stops queued under the old epoch must not survive a local cancel.
            for item in self._pending:
                item["epoch"] = self._epoch
            return before - len(self._pending)

    def cancel_all(self) -> int:
        with self._lock:
            self._epoch += 1
            count = len(self._pending)
            self._pending = []
            return count

    def poll(self) -> None:
        now = self.clock()
        with self._lock:
            due = [p for p in self._pending if p["ready_at"] <= now]
            self._pending = [p for p in self._pending if p["ready_at"] > now]
            epoch = self._epoch
        for item in due:
            if item["epoch"] != epoch or not self._current(item):
                continue
            self._deliver(item)

    def has_stop(self) -> bool:
        with self._lock:
            return any(p["kind"] == "stop" for p in self._pending)

    def snapshot(self):
        now = self.clock()
        with self._lock:
            if not self._pending:
                return None
            item = min(self._pending, key=lambda p: p["ready_at"])
            return {
                "label": item["label"],
                "kind": item["kind"],
                "remaining_s": max(0.0, item["ready_at"] - now),
                "delay_s": item["delay_s"],
            }
