"""Rahatsız etme (DND) politikası ve zaman pencereleri portu (§12)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class ClockSpan:
    """Gün içi zaman aralığı; gece yarısını aşabilir (`start_minute > end_minute`)."""

    start_minute: int
    end_minute: int


@dataclass(frozen=True)
class ScheduleRule:
    """Haftalık tekrarlayan rahatsız etme aralığı (0=mon .. 6=sun)."""

    days: tuple[int, ...]
    span: ClockSpan
    label: str = ""


@dataclass(frozen=True)
class DndWindow:
    """Elle ya da süreli açılmış kalıcı DND penceresi (`ends_at=None` süresiz)."""

    id: str
    starts_at: datetime
    ends_at: datetime | None
    label: str = ""


@dataclass(frozen=True)
class DndStatus:
    """Anlık rahatsız etme durumu."""

    active: bool
    reason: str | None = None
    until: datetime | None = None


class DndStore(Protocol):
    def add(
        self, starts_at: datetime, ends_at: datetime | None, label: str = ""
    ) -> DndWindow: ...

    def windows(self) -> list[DndWindow]: ...

    def clear_active(self, now: datetime) -> int: ...


class DndControl(Protocol):
    """Skill ve sunucunun kullandığı rahatsız etme denetim arayüzü (§12)."""

    def status(self) -> DndStatus: ...

    def enable(
        self, starts_at: datetime, ends_at: datetime | None, label: str = ""
    ) -> DndWindow: ...

    def disable(self) -> int: ...

    def upcoming(self) -> list[DndWindow]: ...
