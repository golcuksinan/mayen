"""Bir refleksi etkinleştirir ya da kapatır (§12); sahip onayı gerektirir."""

from pydantic import BaseModel, Field

from mayen.ports.reflexes import ReflexStatus
from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec


class Args(BaseModel):
    id: str = Field(description="The numeric id of the stored reflex")
    active: bool = Field(description="true to activate/approve the reflex, false to disable it")


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.reflexes is None:
        return ToolResult(Status.ERROR, error="reflex engine is not available")
    status = ReflexStatus.ACTIVE if args.active else ReflexStatus.DISABLED
    if not ctx.reflexes.set_status(args.id, status):
        return ToolResult(
            Status.ERROR,
            error=f"stored reflex {args.id} does not exist (config reflexes are read-only)",
        )
    return ToolResult(Status.OK, {"id": args.id, "status": status.value})


SPEC = ToolSpec(
    name="reflex_toggle",
    description="Activates (including approving a draft) or disables a stored reflex by id.",
    args=Args,
    effect=Effect.WRITE,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
    requires_confirmation=True,
)
