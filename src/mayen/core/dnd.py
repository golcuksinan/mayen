"""Rahatsız etme (DND) politikası (§12): tamamen kural tabanlıdır."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from mayen.core.events import Recorder
from mayen.ports.dnd import WEEKDAYS, ClockSpan, DndStatus, DndStore, DndWindow, ScheduleRule
from mayen.ports.events import Clock, EventKind, stamp
from mayen.ports.tools import Status
from mayen.ports.triggers import Priority


def _parse_clock(text: str) -> int:
    parts = text.strip().split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise ValueError(f"invalid time {text!r}, expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid time {text!r}, out of range")
    return hour * 60 + minute


def parse_span(text: str) -> ClockSpan:
    """`HH:MM-HH:MM` biçimindeki saat aralığını çözer."""
    parts = text.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"invalid span {text!r}, expected HH:MM-HH:MM")
    start, end = _parse_clock(parts[0]), _parse_clock(parts[1])
    if start == end:
        raise ValueError(f"invalid span {text!r}, start and end are equal")
    return ClockSpan(start, end)


def parse_day(name: str) -> int:
    """Haftanın günü (`mon`..`sun`) → `0..6`."""
    key = name.strip().lower()
    if key not in WEEKDAYS:
        raise ValueError(f"unknown weekday {name!r}, expected one of {WEEKDAYS}")
    return WEEKDAYS.index(key)


def _minute_of_day(local_dt: datetime) -> int:
    return local_dt.hour * 60 + local_dt.minute


def in_span(local_dt: datetime, span: ClockSpan) -> bool:
    minute = _minute_of_day(local_dt)
    if span.start_minute < span.end_minute:
        return span.start_minute <= minute < span.end_minute
    return minute >= span.start_minute or minute < span.end_minute


def in_schedule(local_dt: datetime, rule: ScheduleRule) -> bool:
    minute = _minute_of_day(local_dt)
    span = rule.span
    if span.start_minute < span.end_minute:
        return local_dt.weekday() in rule.days and span.start_minute <= minute < span.end_minute
    today = local_dt.weekday()
    yesterday = (today - 1) % 7
    return (today in rule.days and minute >= span.start_minute) or (
        yesterday in rule.days and minute < span.end_minute
    )


def _next_end(local_dt: datetime, span: ClockSpan) -> datetime:
    minute = _minute_of_day(local_dt)
    end_h, end_m = divmod(span.end_minute, 60)
    base = local_dt.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    if span.start_minute > span.end_minute and minute >= span.start_minute:
        base += timedelta(days=1)
    return base.astimezone(UTC)


class DndPolicy:
    """Kural tabanlı DND (§12): kalıcı pencereler, sessiz saatler, haftalık program."""

    def __init__(
        self,
        store: DndStore,
        clock: Clock,
        recorder: Recorder,
        quiet_hours: ClockSpan | None = None,
        schedules: Sequence[ScheduleRule] = (),
    ) -> None:
        self._store = store
        self._clock = clock
        self._recorder = recorder
        self._quiet_hours = quiet_hours
        self._schedules = tuple(schedules)
        self._last_active = False

    def status(self, now: datetime | None = None) -> DndStatus:
        moment = now or self._clock.now()
        active_windows = [
            w
            for w in self._store.windows()
            if w.starts_at <= moment and (w.ends_at is None or moment < w.ends_at)
        ]
        if active_windows:
            first = active_windows[0]
            until: datetime | None
            if any(w.ends_at is None for w in active_windows):
                until = None
            else:
                until = max(w.ends_at for w in active_windows if w.ends_at is not None)
            return DndStatus(True, first.label or "manual", until)

        local_dt = moment.astimezone()
        if self._quiet_hours is not None and in_span(local_dt, self._quiet_hours):
            return DndStatus(True, "quiet_hours", _next_end(local_dt, self._quiet_hours))

        for rule in self._schedules:
            if in_schedule(local_dt, rule):
                return DndStatus(True, rule.label or "schedule", _next_end(local_dt, rule.span))

        return DndStatus(False)

    def allows(self, priority: Priority, now: datetime | None = None) -> bool:
        """`urgent` tüm rahatsız etme kurallarını geçer (§12)."""
        return priority is Priority.URGENT or not self.status(now).active

    def enable(
        self, starts_at: datetime, ends_at: datetime | None, label: str = ""
    ) -> DndWindow:
        if ends_at is not None and ends_at <= starts_at:
            raise ValueError("end time must be after start time")
        window = self._store.add(starts_at, ends_at, label)
        self.emit_changed("manual")
        return window

    def disable(self) -> int:
        removed = self._store.clear_active(self._clock.now())
        self.emit_changed("manual")
        return removed

    def upcoming(self) -> list[DndWindow]:
        now = self._clock.now()
        return [w for w in self._store.windows() if w.ends_at is None or w.ends_at > now]

    def sync(self, now: datetime | None = None) -> DndStatus:
        """Zamanlayıcı döngüsünde durum değişimlerini izler ve olay yayınlar."""
        st = self.status(now)
        if st.active != self._last_active:
            self._emit(st, "schedule")
        return st

    def emit_changed(self, source: str, now: datetime | None = None) -> DndStatus:
        st = self.status(now)
        self._emit(st, source)
        return st

    def _emit(self, st: DndStatus, source: str) -> None:
        self._last_active = st.active
        self._recorder.emit(
            EventKind.DND_CHANGED,
            __name__,
            {
                "active": st.active,
                "reason": st.reason,
                "until": None if st.until is None else stamp(st.until),
                "source": source,
            },
            status=Status.OK,
        )
