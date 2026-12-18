"""Kalıcı hafızadaki bir olguyu numarasıyla siler (§11.2)."""

from pydantic import BaseModel, Field

from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec


class Args(BaseModel):
    id: str = Field(description="The number of the remembered fact to delete")


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(Status.ERROR, error="memory store is not available")
    if not ctx.memory.delete_fact(args.id):
        return ToolResult(Status.ERROR, error=f"fact {args.id} does not exist")
    return ToolResult(Status.OK, {"deleted": args.id})


SPEC = ToolSpec(
    name="memory_delete",
    description="Permanently deletes a remembered long-term fact by its id.",
    args=Args,
    effect=Effect.IRREVERSIBLE,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
