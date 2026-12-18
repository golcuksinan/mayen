"""Yeni bir refleks kuralı ekler (§12); yalnızca sahip onayıyla (`requires_confirmation`)."""

from typing import Any, Literal

from pydantic import BaseModel, Field

from mayen.ports.events import EventKind
from mayen.ports.reflexes import DedupMode, NewReflex, ReflexAction, ReflexKind, ReflexStatus
from mayen.ports.tools import Effect, Sensitivity, Status, ToolContext, ToolResult, ToolSpec
from mayen.ports.triggers import Priority


class Args(BaseModel):
    name: str = Field(description="Short descriptive name for the reflex")
    kind: Literal["direct", "reasoned"] = Field(
        description="'direct' runs a tool directly in code; 'reasoned' asks the model when idle"
    )
    event_kind: str = Field(
        description="Event kind to listen to (e.g. 'tool.finished', 'presence.interacted')"
    )
    match: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional dotted-path match conditions on the event body",
    )
    time_span: str | None = Field(
        default=None,
        description="Optional local HH:MM-HH:MM window when this reflex applies",
    )
    dedup: Literal["cooldown", "daily"] = Field(
        default="cooldown",
        description="'cooldown' waits cooldown_s; 'daily' fires at most once per calendar day",
    )
    cooldown_s: float = Field(default=60.0, ge=0, description="Cooldown seconds for dedup")
    respect_dnd: bool | None = Field(
        default=None,
        description="Whether DND blocks this reflex (defaults: false direct, true reasoned)",
    )
    tool: str | None = Field(default=None, description="Tool name for 'direct' reflexes")
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="Tool arguments for 'direct' reflexes",
    )
    prompt: str = Field(
        default="", description="Evaluation instruction for 'reasoned' reflexes"
    )
    priority: Literal["low", "normal", "high"] = Field(
        default="low", description="Default priority when a reasoned reflex speaks"
    )


async def run(args: Args, ctx: ToolContext) -> ToolResult:
    if ctx.reflexes is None:
        return ToolResult(Status.ERROR, error="reflex engine is not available")
    try:
        event_kind = EventKind(args.event_kind)
    except ValueError:
        return ToolResult(Status.ERROR, error=f"unknown event_kind: {args.event_kind!r}")
    kind = ReflexKind(args.kind)
    respect_dnd = (
        (kind is ReflexKind.REASONED) if args.respect_dnd is None else args.respect_dnd
    )
    action = None if args.tool is None else ReflexAction(args.tool, args.arguments)
    try:
        created = ctx.reflexes.add(
            NewReflex(
                name=args.name,
                kind=kind,
                status=ReflexStatus.ACTIVE,
                event_kind=event_kind,
                match=args.match,
                time_span=args.time_span,
                dedup=DedupMode(args.dedup),
                cooldown_s=args.cooldown_s,
                respect_dnd=respect_dnd,
                priority=Priority(args.priority),
                action=action,
                prompt=args.prompt,
                person_id=ctx.caller.person_id,
            )
        )
    except ValueError as e:
        return ToolResult(Status.ERROR, error=str(e))
    return ToolResult(
        Status.OK,
        {"id": created.id, "name": created.name, "kind": created.kind.value},
    )


SPEC = ToolSpec(
    name="reflex_add",
    description="Creates a new active proactive reflex rule (requires owner confirmation).",
    args=Args,
    effect=Effect.WRITE,
    sensitivity=Sensitivity.PERSONAL,
    sends_outside=False,
    timeout_s=5.0,
    run=run,
    requires_confirmation=True,
)
