"""Depodaki bir refleks kuralını kalıcı olarak siler (§12)."""

from pydantic import BaseModel, Field

from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec


class Args(BaseModel):
    id: str = Field(description="The numeric id of the stored reflex to delete")


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.reflexes is None:
        return ToolResult(Status.ERROR, error="reflex engine is not available")
    if not ctx.reflexes.delete(args.id):
        return ToolResult(
            Status.ERROR,
            error=f"stored reflex {args.id} does not exist (config reflexes are read-only)",
        )
    return ToolResult(Status.OK, {"deleted": args.id})


SPEC = ToolSpec(
    name="reflex_delete",
    description="Permanently deletes a stored proactive reflex rule by its id.",
    args=Args,
    effect=Effect.IRREVERSIBLE,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
