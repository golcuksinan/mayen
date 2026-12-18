"""Paket 23 testleri: kalıcı hafıza, arka plan işi, yetki, unut/sil yayılımı ve skill'ler."""

import asyncio
import json
import shutil
import uuid
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

import pytest

from fakes import T0, FakeClock, FakeErasing
from mayen.adapters.llamacpp.memory import format_transcript, parse_extraction
from mayen.adapters.storage.recordings import FileRecordings
from mayen.adapters.storage.sqlite import (
    Database,
    SqliteEventLog,
    SqliteMemoryStore,
    SqliteNoteStore,
    SqlitePersonStore,
    SqliteRecordEraser,
    SqliteTimerStore,
    SqliteTranscript,
)
from mayen.adapters.storage.tombstones import FileTombstones, beside
from mayen.app.wiring import ToolCtx
from mayen.core.context import ContextBlock
from mayen.core.devices import NO_DEVICE
from mayen.core.erasure import Erasure
from mayen.core.events import Recorder
from mayen.core.memory import Memory, MemoryWorker
from mayen.core.policy import ROLE_TABLE, decide, filter_records
from mayen.core.presence import Presence
from mayen.core.transcript import Transcript
from mayen.ports.events import EventKind
from mayen.ports.memory import (
    ExistingFact,
    ExtractedFact,
    ExtractionResult,
    MemoryExtractionError,
    TranscriptLine,
)
from mayen.ports.people import DeviceId
from mayen.ports.tools import (
    Caller,
    Confirmation,
    Role,
    Sensitivity,
    Status,
    TurnFlags,
    Verdict,
)
from mayen.ports.triggers import TurnId
from mayen.skills import memory_delete, memory_search, search_transcript


class FakeExtractor:
    """Test çıkarıcısı: gelen satırları kaydeder ve sıradaki sonucu döner."""

    def __init__(
        self,
        results: Sequence[ExtractionResult | Exception] = (),
        *,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self._results = list(results)
        self._gate = gate
        self._started = started
        self.calls: list[tuple[list[TranscriptLine], list[ExistingFact]]] = []

    async def extract(
        self,
        lines: Sequence[TranscriptLine],
        existing: Sequence[ExistingFact],
    ) -> ExtractionResult:
        self.calls.append((list(lines), list(existing)))
        if self._started is not None:
            self._started.set()
        if self._gate is not None:
            await self._gate.wait()
        if not self._results:
            return ExtractionResult("", ())
        nxt = self._results.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _setup(
    tmp_path: Path,
    extractor: FakeExtractor | None = None,
    *,
    max_in_context: int = 20,
    batch_size: int = 40,
) -> tuple[
    Database,
    FakeClock,
    Recorder,
    SqliteEventLog,
    Transcript,
    SqlitePersonStore,
    Erasure,
    SqliteMemoryStore,
    Memory,
    Caller,
]:
    db = Database(tmp_path / "mayen.db")
    clock = FakeClock()
    events = SqliteEventLog(db)
    recorder = Recorder(events, clock)
    utterances = SqliteTranscript(db)
    transcript = Transcript(utterances, clock)
    people = SqlitePersonStore(db)
    owner = people.create_owner("Ada", "English", None, (DeviceId("dev-1"),))
    erasure = Erasure(
        utterances,
        events,
        recorder,
        FileTombstones(beside(db.path)),
        events.related_of,
        SqliteRecordEraser(db),
        FileRecordings(None),
    )
    store = SqliteMemoryStore(db)
    memory = Memory(
        store,
        utterances,
        people,
        erasure,
        clock,
        extractor=extractor,
        recorder=recorder,
        batch_size=batch_size,
        max_in_context=max_in_context,
    )
    caller = Caller(Role.OWNER, owner.id, has_personal_device=True)
    return db, clock, recorder, events, transcript, people, erasure, store, memory, caller


@pytest.mark.asyncio
async def test_extraction_saves_facts_summary_sources_and_replaces(tmp_path: Path) -> None:
    first_result = ExtractionResult(
        summary="Ada mentioned avoiding dairy and drinking coffee.",
        facts=(
            ExtractedFact(
                text="Avoids dairy products.",
                sensitivity=Sensitivity.PERSONAL,
                sources=(1,),
            ),
            ExtractedFact(
                text="Drinks black coffee every morning.",
                sensitivity=Sensitivity.PERSONAL,
                sources=(3,),
            ),
            # Geçersiz satır indeksi sessizce elenir, sahipsiz olgu yazılmaz.
            ExtractedFact(
                text="Hallucinated without valid source.",
                sensitivity=Sensitivity.GENERAL,
                sources=(99,),
            ),
        ),
    )
    second_result = ExtractionResult(
        summary="Ada switched from coffee to green tea.",
        facts=(
            ExtractedFact(
                text="Drinks green tea in the morning instead of coffee.",
                sensitivity=Sensitivity.PERSONAL,
                sources=(1,),
                replaces=("2", "nonexistent"),
            ),
        ),
    )
    extractor = FakeExtractor([first_result, second_result])
    db, clock, _rec, events, transcript, _people, _erasure, store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        t1 = TurnId(uuid.uuid4())
        transcript.heard("s1", t1, owner, "Laktoz intoleransım var, sütlü şeyler yiyemem.")
        transcript.said("s1", t1, "Noted.", interrupted=False)
        clock.advance(60)
        # Tur dışı söz de çıkarıma girer (40a) ve utterance:<id> ile bağlanır.
        overheard = transcript.heard("s1", None, owner, "Her sabah sade kahve içerim.")

        processed = await memory.process_once()
        assert processed == 3
        assert store.cursor() == 3

        facts = memory.visible_facts()
        assert len(facts) == 2
        by_id = {f.id: f for f in facts}
        assert by_id["1"].speaker == "Ada"
        assert by_id["1"].person_id == owner.person_id
        assert by_id["1"].sources == (f"turn:{t1}",)
        assert by_id["2"].sources == (f"utterance:{overheard.id}",)

        summaries = memory.visible_summaries()
        assert len(summaries) == 1
        assert "dairy" in summaries[0].text

        # Olay kaydında içerik yok, yalnızca sayılar var (§5.5).
        mem_events = [e for e in events.read() if e.header.kind is EventKind.MEMORY_UPDATED]
        assert len(mem_events) == 1
        assert mem_events[0].body == {
            "processed": 3,
            "facts_added": 2,
            "facts_replaced": 0,
            "has_summary": True,
        }

        # İkinci grup: eski kahve olgusu `replaces` ile kalkar, yeni yeşil çay olgusu girer.
        clock.advance(3600)
        t2 = TurnId(uuid.uuid4())
        transcript.heard("s1", t2, owner, "Artık sabahları yeşil çay içiyorum.")
        assert await memory.process_once() == 1

        # Çıkarıcıya mevcut olgular iletildi.
        assert {e.id for e in extractor.calls[1][1]} == {"1", "2"}

        after = memory.visible_facts()
        texts = [f.text for f in after]
        assert "Avoids dairy products." in texts
        assert "Drinks green tea in the morning instead of coffee." in texts
        assert "Drinks black coffee every morning." not in texts
    finally:
        db.close()


@pytest.mark.asyncio
async def test_extraction_error_leaves_cursor_and_store_unchanged(tmp_path: Path) -> None:
    extractor = FakeExtractor([MemoryExtractionError("server down")])
    db, _clock, _rec, _events, transcript, _people, _erasure, store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        transcript.heard("s1", TurnId(uuid.uuid4()), owner, "Remember this.")
        with pytest.raises(MemoryExtractionError):
            await memory.process_once()
        assert store.cursor() == 0
        assert memory.visible_facts() == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_worker_cancels_on_active_turn_and_never_writes_partial_result(
    tmp_path: Path,
) -> None:
    """§11.3: aktif tur kuyruğa girdiği anda çalışan iş iptal edilir, sonuç yazılmaz."""
    started = asyncio.Event()
    gate = asyncio.Event()
    result = ExtractionResult(
        summary="Should commit only after retry.",
        facts=(ExtractedFact("Likes classical music.", Sensitivity.GENERAL, (1,)),),
    )
    extractor = FakeExtractor([result, result], gate=gate, started=started)
    db, clock, _rec, _events, transcript, _people, _erasure, store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        transcript.heard("s1", TurnId(uuid.uuid4()), owner, "Klasik müzik dinlemeyi severim.")
        busy = False
        worker = MemoryWorker(memory, clock, lambda: busy, idle_s=10.0, poll_s=0.05)

        # Meşgulken hiç başlamaz.
        busy = True
        assert await worker.run_once_if_idle() == 0
        assert extractor.calls == []

        # Boştayken başlar, LLM beklerken aktif tur gelir → anında iptal, yazma yok.
        busy = False
        run_task = asyncio.create_task(worker.run_once_if_idle())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        busy = True
        worker.notify_activity()
        assert await asyncio.wait_for(run_task, timeout=2.0) == 0
        assert store.cursor() == 0
        assert memory.visible_facts() == []

        # Sonraki boşlukta baştan başlar ve tamamlar.
        busy = False
        gate.set()
        assert await worker.run_once_if_idle() == 1
        assert store.cursor() == 1
        assert len(memory.visible_facts()) == 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_context_block_filters_personal_facts_and_warns_about_staleness(
    tmp_path: Path,
) -> None:
    """§11.2: PERSONAL olgular yetki tablosundan geçer; bağlam bloğu kaynak+tarih taşır."""
    extractor = FakeExtractor(
        [
            ExtractionResult(
                summary="",
                facts=(
                    ExtractedFact(
                        "Has a private medical condition.", Sensitivity.PERSONAL, (1,)
                    ),
                    ExtractedFact("Household prefers metric units.", Sensitivity.GENERAL, (2,)),
                ),
            )
        ]
    )
    db, clock, _rec, _events, transcript, people, _erasure, _store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        t1 = TurnId(uuid.uuid4())
        transcript.heard("s1", t1, owner, "Private info.")
        transcript.heard("s1", None, owner, "Use Celsius and kilometers.")
        await memory.process_once()

        block = ContextBlock(
            people,
            Presence(),
            clock,
            "Reply in {language}.",
            "English",
            memories=lambda _s, c: memory.context_facts(c, ROLE_TABLE),
        )
        owner_ctx = block.render("s1", owner)
        assert "may be outdated; use tools for live or current information" in owner_ctx
        assert "[13 October 2026, Ada] Has a private medical condition." in owner_ctx
        assert "[13 October 2026, Ada] Household prefers metric units." in owner_ctx

        guest = Caller(Role.UNKNOWN, None, has_personal_device=False)
        guest_ctx = block.render("s1", guest)
        assert "Household prefers metric units." in guest_ctx
        assert "private medical condition" not in guest_ctx

        acquaintance = Caller(Role.ACQUAINTANCE, "99", has_personal_device=False)
        acq_ctx = block.render("s1", acquaintance)
        assert "Household prefers metric units." in acq_ctx
        assert "private medical condition" not in acq_ctx
    finally:
        db.close()


@pytest.mark.asyncio
async def test_forget_and_delete_propagate_to_facts_and_tombstones(tmp_path: Path) -> None:
    """§11.4 + 40a: unut olguyu gizler; sil sıfırlar; mezar taşı yeniden siler."""
    secret_text = "Secret pin code is 994422."
    public_text = "Likes sci-fi movies."
    extractor = FakeExtractor(
        [
            ExtractionResult(
                summary="Shared secret pin and movie preference.",
                facts=(
                    ExtractedFact(secret_text, Sensitivity.PERSONAL, (1,)),
                    ExtractedFact(public_text, Sensitivity.GENERAL, (2,)),
                ),
            )
        ]
    )
    db, clock, _rec, _events, transcript, _people, erasure, store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        t_secret = TurnId(uuid.uuid4())
        transcript.heard("s1", t_secret, owner, "My secret pin is 994422.")
        clock.advance(60)
        t_public = TurnId(uuid.uuid4())
        transcript.heard("s1", t_public, owner, "I love sci-fi movies.")

        # Çıkarım: her iki olgu oluşur.
        await memory.process_once()
        assert len(memory.visible_facts()) == 2

        # İlk turu UNUT: olgu veritabanında kalır ama görünür olgulardan ve aramadan çıkar.
        clock.advance(60)
        erasure.forget_period("s1", None, T0, T0 + timedelta(seconds=30))
        assert [f.text for f in memory.visible_facts()] == [public_text]
        assert memory.visible_summaries() == []
        assert len(store.list_facts()) == 2  # unut fiziksel silmez

        # Silmeden önce eski yedek kopyası alalım (mezar taşı geri yükleme testi için).
        backup = tmp_path / "backup.db"
        db.checkpoint()
        shutil.copy2(db.path, backup)

        # Şimdi ilk turu SİL: türeyen olgu ve özet veritabanından baytlarıyla gider.
        erasure.delete_period("s1", None, T0, T0 + timedelta(seconds=30))
        assert [f.text for f in store.list_facts()] == [public_text]
        assert store.list_summaries() == []
        raw_bytes = db.path.read_bytes()
        assert secret_text.encode() not in raw_bytes
    finally:
        db.close()

    # Yedeğe dönüldüğünde açılıştaki mezar taşı uzlaştırması türeyen olguyu tekrar siler.
    shutil.copy2(backup, tmp_path / "mayen.db")
    with Database(tmp_path / "mayen.db") as restored:
        events2 = SqliteEventLog(restored)
        recorder2 = Recorder(events2, FakeClock())
        Erasure(
            SqliteTranscript(restored),
            events2,
            recorder2,
            FileTombstones(beside(restored.path)),
            events2.related_of,
            SqliteRecordEraser(restored),
            FileRecordings(None),
        )
        assert [f.text for f in SqliteMemoryStore(restored).list_facts()] == [public_text]


@pytest.mark.asyncio
async def test_forgotten_utterances_never_reach_extractor(tmp_path: Path) -> None:
    extractor = FakeExtractor([ExtractionResult("", ())])
    db, clock, _rec, _events, transcript, _people, erasure, store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        t1 = TurnId(uuid.uuid4())
        transcript.heard("s1", t1, owner, "Never extract this.")
        clock.advance(1)
        assert erasure.forget_last("s1", None)
        assert await memory.process_once() == 1
        assert store.cursor() == 1
        # Unutulmuş kayıt yüzünden çıkarıcı hiç çağrılmaz.
        assert extractor.calls == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_memory_and_transcript_skills_respect_policy_and_forgetting(
    tmp_path: Path,
) -> None:
    extractor = FakeExtractor(
        [
            ExtractionResult(
                summary="",
                facts=(
                    ExtractedFact("Allergic to peanuts.", Sensitivity.PERSONAL, (1,)),
                    ExtractedFact("Prefers dark mode.", Sensitivity.GENERAL, (2,)),
                ),
            )
        ]
    )
    db, clock, _rec, _events, transcript, _people, erasure, _store, memory, owner = _setup(
        tmp_path, extractor
    )
    try:
        t1 = TurnId(uuid.uuid4())
        transcript.heard("s1", t1, owner, "Fıstığa alerjim var.")
        clock.advance(60)
        transcript.heard("s1", None, owner, "Karanlık temayı seviyorum.")
        clock.advance(60)
        t_secret = TurnId(uuid.uuid4())
        transcript.heard("s1", t_secret, owner, "Gizli şifre 1234.")
        clock.advance(1)
        assert erasure.forget_last("s1", None)

        await memory.process_once()

        def make_ctx(caller: Caller) -> ToolCtx:
            return ToolCtx(
                SqliteNoteStore(db),
                SqliteTimerStore(db),
                clock,
                NO_DEVICE,
                None,
                None,
                caller,
                {},
                FakeErasing(),
                FakeErasing(),
                None,
                None,
                None,
                memory,
                memory,
            )

        # memory_search: OWNER her ikisini, UNKNOWN yalnız GENERAL'i görür (withheld=1).
        raw = await memory_search.SPEC.run(memory_search.Args(), make_ctx(owner))
        assert raw.status is Status.OK
        assert len(filter_records(raw, owner, ROLE_TABLE).records) == 2

        guest = Caller(Role.UNKNOWN, None, has_personal_device=False)
        assert (
            decide(memory_search.SPEC, guest, ROLE_TABLE, TurnFlags()).verdict is Verdict.ALLOW
        )
        filtered = filter_records(raw, guest, ROLE_TABLE)
        assert len(filtered.records) == 1
        assert filtered.withheld == 1
        assert filtered.records[0].data["text"] == "Prefers dark mode."

        # memory_delete: IRREVERSIBLE·PERSONAL → OWNER onay ister, UNKNOWN reddedilir.
        assert (
            decide(memory_delete.SPEC, guest, ROLE_TABLE, TurnFlags()).verdict is Verdict.DENY
        )
        owner_dec = decide(memory_delete.SPEC, owner, ROLE_TABLE, TurnFlags())
        assert owner_dec.verdict is Verdict.CONFIRM
        assert owner_dec.confirmation is Confirmation.INTENT

        del_ok = await memory_delete.SPEC.run(memory_delete.Args(id="1"), make_ctx(owner))
        assert del_ok.status is Status.OK
        del_missing = await memory_delete.SPEC.run(memory_delete.Args(id="1"), make_ctx(owner))
        assert del_missing.status is Status.ERROR

        # search_transcript: READ·PERSONAL → UNKNOWN reddedilir, OWNER tur dışı dahil arar,
        # unutulanı görmez.
        assert (
            decide(search_transcript.SPEC, guest, ROLE_TABLE, TurnFlags()).verdict
            is Verdict.DENY
        )
        res = await search_transcript.SPEC.run(
            search_transcript.Args(query="karanlık"), make_ctx(owner)
        )
        assert res.status is Status.OK
        assert res.data["found"] == 1
        assert res.data["utterances"][0]["overheard"] is True

        res_forgotten = await search_transcript.SPEC.run(
            search_transcript.Args(query="şifre"), make_ctx(owner)
        )
        assert res_forgotten.status is Status.OK
        assert res_forgotten.data["found"] == 0
    finally:
        db.close()


def test_parse_extraction_and_format_transcript() -> None:
    lines = [
        TranscriptLine(1, "Tuesday, 13 October 2026, 15:00", True, "Ada", "Hello"),
        TranscriptLine(2, "Tuesday, 13 October 2026, 15:01", False, "assistant", "Hi"),
    ]
    text = format_transcript(lines)
    assert "[1] Tuesday, 13 October 2026, 15:00 (overheard, Ada): Hello" in text
    assert "[2] Tuesday, 13 October 2026, 15:01 (turn, assistant): Hi" in text

    valid = json.dumps(
        {
            "summary": "Brief chat.",
            "facts": [
                {
                    "text": "Says hello.",
                    "sensitivity": "general",
                    "sources": [1],
                    "replaces": [],
                }
            ],
        }
    )
    parsed = parse_extraction(valid)
    assert parsed.summary == "Brief chat."
    assert len(parsed.facts) == 1
    assert parsed.facts[0].sensitivity is Sensitivity.GENERAL

    with pytest.raises(MemoryExtractionError):
        parse_extraction("not json")

    with pytest.raises(MemoryExtractionError):
        parse_extraction(
            json.dumps(
                {
                    "summary": "",
                    "facts": [
                        {
                            "text": "No sources",
                            "sensitivity": "personal",
                            "sources": [],
                            "replaces": [],
                        }
                    ],
                }
            )
        )
