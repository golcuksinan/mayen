"""Tanımlı refleks kurallarını listeler (§12): config'tekiler ve depodakiler."""

from pydantic import BaseModel

from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec


class Args(BaseModel):
    pass


async def run(_args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.reflexes is None:
        return ToolResult(Status.ERROR, error="reflex engine is not available")
    items = [
        {
            "id": r.id,
            "name": r.name,
            "kind": r.kind.value,
            "status": r.status.value,
            "event_kind": r.event_kind.value,
            "time_span": r.time_span,
            "dedup": r.dedup.value,
            "from_config": r.from_config,
        }
        for r in ctx.reflexes.list_all()
    ]
    return ToolResult(Status.OK, {"count": len(items), "reflexes": items})


SPEC = ToolSpec(
    name="reflex_list",
    description="Lists all configured and stored proactive reflex rules and their statuses.",
    args=Args,
    effect=Effect.READ,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
