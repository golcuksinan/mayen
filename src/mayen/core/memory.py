"""Kalıcı hafıza ve arka plan çıkarım işçisi (§11.2, §11.3, §11.4).

- Tek ortak havuz, kişi etiketli ve hassasiyetli: `PERSONAL` olgular yetki tablosundan geçer.
- Kaynak bağı: bir kaynak tur ya da tur dışı söz unutulunca ondan türeyen olgular LLM'e girmez;
  silinince depo adaptörü onları da siler.
- Arka plan işi aktif turla yarışmaz: boşta ya da açılışta çalışır, tur kuyruğa girdiği anda
  iptal edilir, yarım kalan sonuç yazılmaz ve sonraki boşlukta baştan başlar.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from datetime import datetime

from mayen.core.context import when
from mayen.core.events import Recorder
from mayen.core.policy import PolicyTable, permitted
from mayen.ports.events import Clock, EventKind, ref
from mayen.ports.forget import ForgottenRecords
from mayen.ports.memory import (
    ExistingFact,
    Fact,
    MemoryExtractionError,
    MemoryExtractor,
    MemoryStore,
    NewFact,
    NewSummary,
    Summary,
    TranscriptLine,
)
from mayen.ports.people import PersonStore
from mayen.ports.tools import Caller, Effect, Status
from mayen.ports.transcript import Party, SequencedTranscript, Utterance

log = logging.getLogger(__name__)

# Çıkarıcıya tekrarı önlemek ve güncellemeyi görmek için gösterilen en güncel olgu sayısı.
_EXISTING_LIMIT = 50


def _fold(text: str) -> str:
    # Türkçe "İ".casefold() birleşen nokta bırakır; aramada eşleşmesi için kaldırılır.
    return text.casefold().replace("\u0307", "")


class Memory:
    """Kalıcı hafıza görünümü, transkript araması ve tek seferlik çıkarım adımı."""

    def __init__(
        self,
        store: MemoryStore,
        transcript: SequencedTranscript,
        people: PersonStore,
        forgotten: ForgottenRecords,
        clock: Clock,
        *,
        extractor: MemoryExtractor | None = None,
        recorder: Recorder | None = None,
        batch_size: int = 40,
        max_in_context: int = 20,
    ) -> None:
        self._store = store
        self._transcript = transcript
        self._people = people
        self._forgotten = forgotten
        self._clock = clock
        self._extractor = extractor
        self._recorder = recorder
        self._batch_size = max(1, batch_size)
        self._max_in_context = max(0, max_in_context)

    def _sources_forgotten(self, sources: Sequence[str]) -> bool:
        return any(self._forgotten.record_forgotten(s) for s in sources)

    def visible_facts(self, query: str = "", *, limit: int | None = None) -> list[Fact]:
        """Unutulan kaynaklı olguları dışlar; en yeniden eskiye."""
        kept: list[Fact] = []
        for fact in self._store.list_facts(query=query):
            if self._sources_forgotten(fact.sources):
                continue
            kept.append(fact)
            if limit is not None and len(kept) >= limit:
                break
        return kept

    def visible_summaries(self, *, limit: int | None = None) -> list[Summary]:
        kept: list[Summary] = []
        for summary in self._store.list_summaries():
            if self._sources_forgotten(summary.sources):
                continue
            kept.append(summary)
            if limit is not None and len(kept) >= limit:
                break
        return kept

    def context_facts(self, caller: Caller, table: PolicyTable) -> list[Fact]:
        """Bağlam bloğuna girecek en güncel olgular; `PERSONAL` yetki tablosundan geçer."""
        if self._max_in_context <= 0:
            return []
        allowed: list[Fact] = []
        for fact in self.visible_facts():
            if permitted(table, (caller.role, Effect.READ, fact.sensitivity)):
                allowed.append(fact)
                if len(allowed) >= self._max_in_context:
                    break
        return allowed

    # --- `ports.memory.MemoryView` ---

    def search_facts(self, query: str = "", *, limit: int = 50) -> list[Fact]:
        return self.visible_facts(query=query, limit=limit)

    def delete_fact(self, fact_id: str) -> bool:
        return self._store.delete_fact(fact_id)

    # --- `ports.memory.TranscriptSearch` ---

    def search(
        self,
        query: str = "",
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 20,
    ) -> list[Utterance]:
        """Transkriptte arama (§11): unutulanlar dışlanır, tur dışı sözler dahildir."""
        needle = _fold(query.strip())
        matches: list[Utterance] = []
        for u in reversed(self._transcript.read(since=since, until=until)):
            if self._forgotten.utterance_forgotten(u):
                continue
            if needle and needle not in _fold(u.text):
                continue
            matches.append(u)
            if len(matches) >= limit:
                break
        matches.reverse()
        return matches

    # --- arka plan çıkarımı (§11.3) ---

    async def process_once(self) -> int:
        """İlerleme işaretinden sonraki bir kayıt grubunu işler; işlenen söz sayısını döner.

        Özetleme ve olgu çıkarımı tek işte ve tek ilerleme işaretiyle yapılır. İptal edilirse
        hiçbir şey yazılmaz ve işaret ilerlemez.
        """
        if self._extractor is None:
            return 0
        cursor = self._store.cursor()
        batch = self._transcript.read_after(cursor, self._batch_size)
        if not batch:
            return 0
        last_seq = batch[-1][0]
        visible = [u for _, u in batch if not self._forgotten.utterance_forgotten(u)]
        if not visible:
            # Tümü unutulmuşsa boşa model çağırmadan yalnızca ilerleme işaretini geçir.
            self._store.commit_batch(
                new_cursor=last_seq,
                summary=None,
                new_facts=(),
                replace_ids=(),
            )
            return len(batch)

        names: dict[str, str] = {}
        for u in visible:
            if u.person_id is not None and u.person_id not in names:
                person = self._people.get(u.person_id)
                if person is not None:
                    names[u.person_id] = person.name
        lines = [
            TranscriptLine(
                index=idx,
                when=when(u.time),
                overheard=u.turn_id is None,
                speaker=self._speaker_label(u, names),
                text=u.text,
            )
            for idx, u in enumerate(visible, 1)
        ]
        existing_facts = self.visible_facts(limit=_EXISTING_LIMIT)
        existing = [ExistingFact(f.id, f.speaker, f.text) for f in existing_facts]
        existing_ids = {f.id for f in existing_facts}

        # LLM çağrısı herhangi bir veritabanı transaction'ının dışındadır (§11.6).
        result = await self._extractor.extract(lines, existing)

        now = self._clock.now()
        new_facts: list[NewFact] = []
        replace_ids: list[str] = []
        for raw in result.facts:
            text = raw.text.strip()
            if not text:
                continue
            cited = [visible[i - 1] for i in raw.sources if 1 <= i <= len(visible)]
            if not cited:
                continue
            source_refs = tuple(dict.fromkeys(_source_ref(u) for u in cited))
            person_id, speaker = self._attribution(cited, visible, names)
            new_facts.append(
                NewFact(
                    text=text,
                    person_id=person_id,
                    speaker=speaker,
                    sensitivity=raw.sensitivity,
                    created_at=now,
                    sources=source_refs,
                )
            )
            for rid in raw.replaces:
                if rid in existing_ids and rid not in replace_ids:
                    replace_ids.append(rid)

        summary_text = result.summary.strip()
        summary = (
            NewSummary(
                text=summary_text,
                since=visible[0].time,
                until=visible[-1].time,
                created_at=now,
                sources=tuple(dict.fromkeys(_source_ref(u) for u in visible)),
            )
            if summary_text
            else None
        )

        added = self._store.commit_batch(
            new_cursor=last_seq,
            summary=summary,
            new_facts=new_facts,
            replace_ids=replace_ids,
        )
        if self._recorder is not None:
            self._recorder.emit(
                EventKind.MEMORY_UPDATED,
                __name__,
                {
                    "processed": len(batch),
                    "facts_added": len(added),
                    "facts_replaced": len(replace_ids),
                    "has_summary": summary is not None,
                },
                status=Status.OK,
            )
        return len(batch)

    @staticmethod
    def _speaker_label(u: Utterance, names: dict[str, str]) -> str:
        if u.party is Party.ASSISTANT:
            return "assistant"
        if u.person_id is not None and u.person_id in names:
            return names[u.person_id]
        return u.role.value if u.role is not None else "unknown"

    def _attribution(
        self,
        cited: Sequence[Utterance],
        visible: Sequence[Utterance],
        names: dict[str, str],
    ) -> tuple[str | None, str]:
        """Olgunun kimden geldiğini kaynak sözlerden belirler; model kişi kimliği uyduramaz."""
        for u in cited:
            if u.party is Party.PERSON:
                return u.person_id, self._speaker_label(u, names)
        cited_turns = {u.turn_id for u in cited if u.turn_id is not None}
        for u in visible:
            if u.party is Party.PERSON and u.turn_id in cited_turns:
                return u.person_id, self._speaker_label(u, names)
        return None, "unknown"


def _source_ref(u: Utterance) -> str:
    if u.turn_id is not None:
        return ref("turn", u.turn_id)
    return ref("utterance", u.id)


class MemoryWorker:
    """Boşta ya da açılışta çalışan arka plan hafıza işçisi (§11.3).

    Aktif turla asla yarışmaz: tur kuyruğa girdiği anda (`notify_activity`) çalışan iş iptal
    edilir, yarım sonuç yazılmaz ve sonraki boşlukta baştan başlar.
    """

    def __init__(
        self,
        memory: Memory,
        clock: Clock,
        is_busy: Callable[[], bool],
        *,
        enabled: bool = True,
        idle_s: float = 60.0,
        poll_s: float = 5.0,
    ) -> None:
        self._memory = memory
        self._clock = clock
        self._is_busy = is_busy
        self._enabled = enabled
        self._idle_s = idle_s
        self._poll_s = poll_s
        self._last_activity = clock.monotonic()
        self._job: asyncio.Task[int] | None = None

    def notify_activity(self) -> None:
        """Tur kuyruğa girdi ya da konuşma başladı: çalışan arka plan işini anında iptal et."""
        self._last_activity = self._clock.monotonic()
        if self._job is not None and not self._job.done():
            self._job.cancel()

    def notify_utterance(self) -> None:
        """Yeni söz kaydedildi: konuşma sürerken araya girmemek için boşluk sayacını yenile."""
        self._last_activity = self._clock.monotonic()

    async def run_once_if_idle(self) -> int:
        """Boştaysa tek bir kayıt grubunu işler; tur gelip iptal ederse 0 döner."""
        if not self._enabled or self._is_busy():
            return 0
        task = asyncio.create_task(self._memory.process_once())
        self._job = task
        try:
            return await task
        except asyncio.CancelledError:
            # İşçi dışarıdan iptal edildiyse yükselir; yalnız aktif tur _job'u kestiyse yutulur.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            log.info("background memory job cancelled by active turn")
            return 0
        except MemoryExtractionError:
            log.warning("background memory extraction failed; will retry later", exc_info=True)
            return 0
        except Exception:
            log.exception("background memory job error")
            return 0
        finally:
            if self._job is task:
                self._job = None

    async def _drain(self) -> None:
        while self._enabled and not self._is_busy():
            processed = await self.run_once_if_idle()
            if processed <= 0:
                break

    async def run(self) -> None:
        if not self._enabled:
            return
        # Açılışta bekleyen kayıt varsa hemen başla (§11.3); tur gelirse iptal olur.
        await self._drain()
        try:
            while True:
                await asyncio.sleep(self._poll_s)
                if self._is_busy():
                    self._last_activity = self._clock.monotonic()
                    continue
                if self._clock.monotonic() - self._last_activity < self._idle_s:
                    continue
                await self._drain()
        except asyncio.CancelledError:
            if self._job is not None and not self._job.done():
                self._job.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._job
            raise
