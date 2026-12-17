"""Proaktif ve otonom davranışları elle geri açılana kadar durdurur (§10.7)."""

from pydantic import BaseModel

from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec


class NoArgs(BaseModel):
    pass


async def run(_: NoArgs, ctx: ToolContext) -> ToolResult:
    assert ctx.proactive is not None
    changed = ctx.proactive.pause()
    return ToolResult(Status.OK, {"paused": True, "already_paused": not changed})


SPEC = ToolSpec(
    name="proactive_pause",
    description="Stops all proactive and autonomous actions such as scheduled reminders and "
    "background triggers until the owner manually re-enables them. Does not pause media "
    "playback or delete reminders. Use only when the user asks to stop or pause proactive "
    "behavior.",
    args=NoArgs,
    effect=Effect.WRITE,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
