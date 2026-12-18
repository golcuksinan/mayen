"""Yorumlu refleks değerlendiricisi (§12, §7), OpenAI uyumlu sunucuda.

`ModelRole.REASONER` kaydının ayarlarıyla çalışır; modele göre dallanmaz (§8.9, §8.10).
Model söylemeye değer bir şey görmezse `speak: false` ile sessiz kalır (§7).
"""

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from mayen.adapters.llamacpp.confirmation import client
from mayen.ports.models import Endpoint
from mayen.ports.reflexes import ReflexContext, ReflexDecision, ReflexEvaluationError
from mayen.ports.triggers import Priority

EVALUATOR_SYSTEM = (
    "You evaluate whether a proactive reflex in a home voice assistant should speak to the "
    "owner right now or stay silent.\n\n"
    "Rules:\n"
    '- Default to staying SILENT (`speak: false`, `message: ""`). Only speak when there is '
    "something genuinely useful, timely, or actionable for the owner given the event, current "
    "time, pending reminders, and remembered facts.\n"
    "- Never invent facts, reminders, or events not present in the input.\n"
    "- If `speak` is true, write `message` as a concise, factual instruction/briefing summary "
    "for the speaking assistant (in English, preserving proper names). No pleasantries.\n"
    "- Choose `priority`: `low` for casual briefings, `normal` for timely upcoming plans, "
    "`high` only for urgent/time-critical items."
)

_PRIORITY_MAP: dict[str, Priority] = {
    "low": Priority.LOW,
    "normal": Priority.NORMAL,
    "high": Priority.HIGH,
}


class _RawDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speak: bool
    message: str
    priority: Literal["low", "normal", "high"]


RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["speak", "message", "priority"],
    "properties": {
        "speak": {"type": "boolean"},
        "message": {"type": "string"},
        "priority": {"type": "string", "enum": ["low", "normal", "high"]},
    },
}


def parse_decision(raw: str) -> ReflexDecision:
    try:
        parsed = _RawDecision.model_validate_json(raw)
    except ValidationError as e:
        raise ReflexEvaluationError(f"invalid reflex decision output: {e}") from e
    return ReflexDecision(
        speak=parsed.speak,
        message=parsed.message.strip(),
        priority=_PRIORITY_MAP[parsed.priority],
    )


class LlamaCppReflexEvaluator:
    """`ModelRole.REASONER` üzerinden yorumlu refleks kararı verir (§12)."""

    def __init__(self, endpoint: Endpoint) -> None:
        self._endpoint = endpoint
        self._client = client(endpoint)

    async def evaluate(self, ctx: ReflexContext) -> ReflexDecision:
        payload = {
            "when": ctx.when,
            "reflex": ctx.reflex_name,
            "instruction": ctx.prompt,
            "event": {"kind": ctx.event_kind, "body": dict(ctx.event_body)},
            "remembered_facts": list(ctx.facts),
            "pending_reminders": list(ctx.reminders),
        }
        try:
            response = await self._client.chat.completions.create(
                model=self._endpoint.model,
                messages=[
                    {"role": "system", "content": EVALUATOR_SYSTEM},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "reflex_decision",
                        "strict": True,
                        "schema": RESPONSE_SCHEMA,
                    },
                },
                extra_body=dict(self._endpoint.body),
            )
        except Exception as e:
            raise ReflexEvaluationError(f"reflex evaluation request failed: {e}") from e
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise ReflexEvaluationError("reflex evaluator returned empty output")
        return parse_decision(raw)
