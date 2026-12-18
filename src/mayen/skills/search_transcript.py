"""Transkriptte arama yapar (§11): unutulanları dışlar, tur dışı sözler dahildir."""

from datetime import datetime

from pydantic import BaseModel, Field

from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec

LOCAL_FORMAT = "%Y-%m-%d %H:%M"
DATE_FORMAT = "%Y-%m-%d"


class Args(BaseModel):
    query: str = Field(
        default="", description="Text to search for in past speech; empty returns recent"
    )
    since: str | None = Field(
        default=None,
        description="Optional local start time as 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD'",
    )
    until: str | None = Field(
        default=None,
        description="Optional local end time as 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD'",
    )
    limit: int = Field(
        default=20, ge=1, le=50, description="Maximum number of utterances to return"
    )


def _parse_local(text: str) -> datetime:
    for fmt in (LOCAL_FORMAT, DATE_FORMAT):
        try:
            return datetime.strptime(text.strip(), fmt).astimezone()
        except ValueError:
            continue
    raise ValueError(text)


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.transcript_search is None:
        return ToolResult(Status.ERROR, error="transcript search is not available")
    try:
        since = None if args.since is None else _parse_local(args.since)
        until = None if args.until is None else _parse_local(args.until)
    except ValueError:
        return ToolResult(
            Status.ERROR, error="times must look like 2026-10-13 15:30 or 2026-10-13"
        )
    if since is not None and until is not None and since >= until:
        return ToolResult(Status.ERROR, error="since must be before until")
    found = ctx.transcript_search.search(args.query, since=since, until=until, limit=args.limit)
    items = [
        {
            "time": u.time.astimezone().strftime(LOCAL_FORMAT),
            "party": u.party.value,
            "role": None if u.role is None else u.role.value,
            "overheard": u.turn_id is None,
            "text": u.text,
        }
        for u in found
    ]
    return ToolResult(Status.OK, {"found": len(items), "utterances": items})


SPEC = ToolSpec(
    name="search_transcript",
    description="Searches past spoken and typed transcripts (including overheard speech) "
    "by text and optional time range.",
    args=Args,
    effect=Effect.READ,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
)
