"""Kalıcı hafıza ve özet çıkarıcısı (§11.2, §11.3), OpenAI uyumlu yerel sunucuda.

Yapılandırılmış JSON şeması ile çalışır ve çıktıyı Pydantic ile doğrular. Örnekleme ve düşünme
ayarları `ModelRole.REASONER` kaydından gelir (§8.10).
"""

import json
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mayen.adapters.llamacpp.confirmation import client
from mayen.ports.memory import (
    ExistingFact,
    ExtractedFact,
    ExtractionResult,
    MemoryExtractionError,
    TranscriptLine,
)
from mayen.ports.models import Endpoint
from mayen.ports.tools import Sensitivity

EXTRACTOR_SYSTEM = (
    "You extract durable long-term memory facts and a brief summary from a home voice "
    "assistant's transcript batch.\n\n"
    "The transcript comes from continuous speech-to-text and includes both direct assistant "
    "turns (`turn`) and overheard background speech (`overheard`). Overheard speech often "
    "contains STT hallucinations (e.g., subtitle credits, 'thank you for watching'), missed "
    "wake words, video/TV audio, or casual game callouts.\n\n"
    "Rules:\n"
    "- Default to extracting NOTHING (`facts: []`). Most batches contain only trivial commands "
    "or noise.\n"
    "- Extract a fact ONLY if it is a clear, durable piece of information worth remembering "
    "in future conversations: stable preferences, habits, personal details, relationships, "
    "ongoing projects, or important upcoming plans.\n"
    "- NEVER extract:\n"
    "  - One-off commands (asking the time, weather, volume, music playback, opening apps, "
    "setting a short timer/reminder).\n"
    "  - STT hallucinations, fragments, wake words, game callouts, or background media.\n"
    "  - Facts already present in `existing_facts` with the same meaning.\n"
    "- Sensitivity:\n"
    "  - `personal`: private details about a person (health, schedule, personal plans, "
    "contacts, private preferences, feelings, finances, home routines).\n"
    "  - `general`: non-sensitive shared/public knowledge or openly shared remarks.\n"
    "  - When unsure, choose `personal`.\n"
    "- Write `text` and `summary` concisely in English, preserving proper names as spoken.\n"
    "- Every fact MUST cite one or more line numbers in `sources` from the transcript where "
    "the speaker actually stated it.\n"
    "- If a new fact updates or contradicts one in `existing_facts`, include that existing "
    "fact's `id` in `replaces`.\n"
    '- If the batch is only noise or trivial commands, set `summary` to `""` and `facts` to '
    "`[]`."
)

_SENSITIVITY_MAP: dict[str, Sensitivity] = {
    "general": Sensitivity.GENERAL,
    "personal": Sensitivity.PERSONAL,
}


class _RawFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    sensitivity: Literal["general", "personal"]
    sources: list[int] = Field(min_length=1)
    replaces: list[str] = Field(default_factory=list)


class _RawExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    facts: list[_RawFact] = Field(default_factory=list)


RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "facts"],
    "properties": {
        "summary": {"type": "string"},
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "sensitivity", "sources", "replaces"],
                "properties": {
                    "text": {"type": "string"},
                    "sensitivity": {"type": "string", "enum": ["general", "personal"]},
                    "sources": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                    "replaces": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}


def format_transcript(lines: Sequence[TranscriptLine]) -> str:
    rendered = []
    for line in lines:
        kind = "overheard" if line.overheard else "turn"
        rendered.append(f"[{line.index}] {line.when} ({kind}, {line.speaker}): {line.text}")
    return "\n".join(rendered)


def parse_extraction(raw: str) -> ExtractionResult:
    """Modelin döndürdüğü JSON metnini doğrular ve port nesnesine çevirir."""
    try:
        parsed = _RawExtraction.model_validate_json(raw)
    except ValidationError as e:
        raise MemoryExtractionError(f"invalid extraction output: {e}") from e
    facts = tuple(
        ExtractedFact(
            text=item.text,
            sensitivity=_SENSITIVITY_MAP[item.sensitivity],
            sources=tuple(item.sources),
            replaces=tuple(item.replaces),
        )
        for item in parsed.facts
    )
    return ExtractionResult(summary=parsed.summary, facts=facts)


class LlamaCppMemoryExtractor:
    """`ModelRole.REASONER` üzerinden tek istekte özet ve olgu çıkarır (§11.3)."""

    def __init__(self, endpoint: Endpoint) -> None:
        self._endpoint = endpoint
        self._client = client(endpoint)

    async def extract(
        self,
        lines: Sequence[TranscriptLine],
        existing: Sequence[ExistingFact],
    ) -> ExtractionResult:
        payload = {
            "existing_facts": [
                {"id": f.id, "speaker": f.speaker, "text": f.text} for f in existing
            ],
            "transcript": format_transcript(lines),
        }
        try:
            response = await self._client.chat.completions.create(
                model=self._endpoint.model,
                messages=[
                    {"role": "system", "content": EXTRACTOR_SYSTEM},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "memory_extraction",
                        "strict": True,
                        "schema": RESPONSE_SCHEMA,
                    },
                },
                extra_body=dict(self._endpoint.body),
            )
        except Exception as e:
            raise MemoryExtractionError(f"memory extraction request failed: {e}") from e
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise MemoryExtractionError("memory extractor returned empty output")
        return parse_extraction(raw)
