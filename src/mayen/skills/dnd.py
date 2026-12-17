"""Rahatsız etme (DND) modunu açar, kapatır veya durumunu bildirir (§12)."""

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec

_FULL_FORMAT = "%Y-%m-%d %H:%M"
_TIME_FORMAT = "%H:%M"


class Args(BaseModel):
    action: Literal["on", "off", "status"]
    minutes: float | None = Field(
        default=None,
        gt=0,
        description="Minutes from now to stay in do-not-disturb (for action='on')",
    )
    start: str | None = Field(
        default=None,
        description="Local start time 'YYYY-MM-DD HH:MM' or 'HH:MM' (for action='on')",
    )
    end: str | None = Field(
        default=None,
        description="Local end time 'YYYY-MM-DD HH:MM' or 'HH:MM' (for action='on')",
    )
    label: str = Field(
        default="",
        description="Optional short reason such as 'class' or 'meeting'",
    )


def _fmt(moment: datetime) -> str:
    return moment.astimezone().strftime(_FULL_FORMAT)


def _parse_moment(text: str, now: datetime) -> tuple[datetime, bool]:
    raw = text.strip()
    try:
        return datetime.strptime(raw, _FULL_FORMAT).astimezone(), True
    except ValueError:
        pass
    clock = datetime.strptime(raw, _TIME_FORMAT)
    local_now = now.astimezone()
    return (
        local_now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0),
        False,
    )


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    assert ctx.dnd is not None
    if args.action == "status":
        st = ctx.dnd.status()
        windows = [
            {
                "start": _fmt(w.starts_at),
                "end": None if w.ends_at is None else _fmt(w.ends_at),
                "label": w.label,
            }
            for w in ctx.dnd.upcoming()
        ]
        return ToolResult(
            Status.OK,
            {
                "active": st.active,
                "reason": st.reason,
                "until": None if st.until is None else _fmt(st.until),
                "windows": windows,
            },
        )
    if args.action == "off":
        cleared = ctx.dnd.disable()
        st = ctx.dnd.status()
        return ToolResult(
            Status.OK,
            {"active": st.active, "reason": st.reason, "cleared": cleared},
        )

    if args.minutes is not None and (args.start is not None or args.end is not None):
        return ToolResult(Status.ERROR, error="give minutes or start/end, not both")
    if args.start is not None and args.end is None:
        return ToolResult(Status.ERROR, error="give end time together with start")

    now = ctx.clock.now()
    if args.minutes is not None:
        starts = now
        ends: datetime | None = now + timedelta(minutes=args.minutes)
    elif args.end is not None:
        try:
            ends, end_dated = _parse_moment(args.end, now)
            starts = now if args.start is None else _parse_moment(args.start, now)[0]
        except ValueError:
            return ToolResult(
                Status.ERROR, error="times must look like 2026-12-17 15:30 or 15:30"
            )
        if not end_dated and ends <= starts:
            ends += timedelta(days=1)
        if ends <= starts:
            return ToolResult(Status.ERROR, error="end time must be after start time")
    else:
        starts = now
        ends = None

    window = ctx.dnd.enable(starts, ends, args.label)
    st = ctx.dnd.status()
    return ToolResult(
        Status.OK,
        {
            "active": st.active,
            "reason": st.reason,
            "start": _fmt(window.starts_at),
            "end": None if window.ends_at is None else _fmt(window.ends_at),
            "label": window.label,
        },
    )


SPEC = ToolSpec(
    name="dnd",
    description="Controls do-not-disturb mode (status, turn on indefinitely / for minutes / "
    "for a time range, or turn off). Urgent reminders still get through.",
    args=Args,
    effect=Effect.WRITE,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
