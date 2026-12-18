"""Kalıcı hafızadaki olgularda arama yapar; boş sorguda bütün olguları listeler (§11.2)."""

from pydantic import BaseModel, Field

from mayen.ports.tools import (
    Effect,
    Record,
    Sensitivity,
    Status,
    ToolContext,
    ToolResult,
    ToolSpec,
)


class Args(BaseModel):
    query: str = Field(
        default="", description="Text to search for; empty lists all remembered facts"
    )
    limit: int = Field(
        default=50, ge=1, le=100, description="Maximum number of facts to return"
    )


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(Status.ERROR, error="memory store is not available")
    # Her olgu kendi hassasiyetini taşır; `PERSONAL` olanları yetki süzgeci ayırır (§11.2).
    facts = ctx.memory.search_facts(args.query, limit=args.limit)
    records = [
        Record(
            f.sensitivity,
            {
                "id": f.id,
                "text": f.text,
                "speaker": f.speaker,
                "date": f.created_at.astimezone().date().isoformat(),
            },
        )
        for f in facts
    ]
    return ToolResult(Status.OK, {"found": len(records)}, records=records)


SPEC = ToolSpec(
    name="memory_search",
    description="Searches or lists remembered long-term facts; returns all visible facts when "
    "query is empty.",
    args=Args,
    effect=Effect.READ,
    sensitivity=Sensitivity.GENERAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
