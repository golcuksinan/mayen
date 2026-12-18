"""Kalıcı hafıza ve arka plan çıkarımı portları (§11.2, §11.3)."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from mayen.ports.tools import Sensitivity
from mayen.ports.transcript import Utterance


@dataclass(frozen=True)
class Fact:
    """Transkriptten damıtılmış tek bir kalıcı olgu (§11.2).

    Her olgu kaynak kayıtlarını (`turn:<kimlik>` veya tur dışı `utterance:<kimlik>`) taşır:
    kaynak unutulduğunda olgu LLM'e girmez, silindiğinde olgu da silinir (§11.4).
    """

    id: str
    text: str
    person_id: str | None
    speaker: str  # kimin söylediği (ad veya rol); bilgi ortak, kaynağı belli
    sensitivity: Sensitivity
    created_at: datetime
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Summary:
    """Bir kayıt grubunun kısa kalıcı özeti (§11.3)."""

    id: str
    text: str
    since: datetime
    until: datetime
    created_at: datetime
    sources: tuple[str, ...]


@dataclass(frozen=True)
class NewFact:
    """Depoya yazılacak yeni bir olgu (kimliği henüz verilmedi)."""

    text: str
    person_id: str | None
    speaker: str
    sensitivity: Sensitivity
    created_at: datetime
    sources: tuple[str, ...]


@dataclass(frozen=True)
class NewSummary:
    """Depoya yazılacak yeni bir dönem özeti."""

    text: str
    since: datetime
    until: datetime
    created_at: datetime
    sources: tuple[str, ...]


@dataclass(frozen=True)
class TranscriptLine:
    """Çıkarıcıya verilen tek transkript satırı; kimlikler kısa 1-bazlı sıra numarasıyla."""

    index: int
    when: str  # haftanın günü ve ay adıyla (§8.3)
    overheard: bool
    speaker: str
    text: str


@dataclass(frozen=True)
class ExistingFact:
    """Tekrarı önlemek ve çelişkiyi güncellemek için çıkarıcıya gösterilen mevcut olgu."""

    id: str
    speaker: str
    text: str


@dataclass(frozen=True)
class ExtractedFact:
    """Çıkarıcının döndürdüğü tek ham olgu."""

    text: str
    sensitivity: Sensitivity
    sources: tuple[int, ...]  # 1-bazlı TranscriptLine indeksleri
    replaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtractionResult:
    """Tek bir arka plan işinin çıkarım çıktısı (§11.3)."""

    summary: str
    facts: tuple[ExtractedFact, ...]


class MemoryExtractionError(Exception):
    """Çıkarıcı geçerli bir çıktı üretemedi; işin sonucu yazılmaz."""


class MemoryExtractor(Protocol):
    """Kayıt grubundan özet ve olgu çıkaran model adaptörü (§11.3)."""

    async def extract(
        self,
        lines: Sequence[TranscriptLine],
        existing: Sequence[ExistingFact],
    ) -> ExtractionResult: ...


class MemoryStore(Protocol):
    """Kalıcı hafıza deposu: olgular, özetler ve tek ilerleme işareti (§11.2, §11.3)."""

    def list_facts(self, *, query: str = "", limit: int | None = None) -> list[Fact]:
        """En yeniden eskiye doğru olgular; `query` boşsa hepsi."""
        ...

    def delete_fact(self, fact_id: str) -> bool: ...

    def list_summaries(self, *, limit: int | None = None) -> list[Summary]: ...

    def cursor(self) -> int:
        """Şimdiye kadar işlenen en son transkript sıra numarası (`utterances.seq`)."""
        ...

    def commit_batch(
        self,
        *,
        new_cursor: int,
        summary: NewSummary | None,
        new_facts: Sequence[NewFact],
        replace_ids: Sequence[str],
    ) -> list[Fact]:
        """Tek bir arka plan işinin bütün sonucunu atomik olarak yazar (§11.3, §11.6).

        LLM çağrısı bu metodun dışındadır; iş yarım kalırsa bu metot hiç çağrılmaz ve
        ilerleme işareti ilerlemez.
        """
        ...


class MemoryView(Protocol):
    """Skill'lerin gördüğü kalıcı hafıza görünümü; unutulan kaynaklı olgular süzülmüştür."""

    def search_facts(self, query: str = "", *, limit: int = 50) -> list[Fact]: ...

    def delete_fact(self, fact_id: str) -> bool: ...


class TranscriptSearch(Protocol):
    """Skill'in gördüğü transkript araması (§11): unutulanları dışlar, tur dışı sözler dahil."""

    def search(
        self,
        query: str = "",
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 20,
    ) -> list[Utterance]: ...
