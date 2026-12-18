"""Paket 23b testleri: refleks motoru (`direct` + `reasoned`), yetki, dedup ve skill'ler."""

import asyncio
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fakes import FakeClock, FakeErasing
from mayen.adapters.llamacpp.reflexes import parse_decision
from mayen.adapters.storage.sqlite import (
    Database,
    SqliteEventLog,
    SqliteNoteStore,
    SqliteReflexStore,
    SqliteTimerStore,
)
from mayen.app.wiring import ToolCtx
from mayen.core.devices import NO_DEVICE
from mayen.core.events import Recorder
from mayen.core.feed import Feed
from mayen.core.policy import ROLE_TABLE, decide, system_table
from mayen.core.presence import Presence
from mayen.core.reflexes import ReflexConfigError, ReflexEngine, matches, validate_reflex
from mayen.core.registry import ToolRegistry
from mayen.ports.dnd import DndStatus
from mayen.ports.events import Event, EventId, EventKind, Header
from mayen.ports.people import DeviceId
from mayen.ports.reflexes import (
    DedupMode,
    NewReflex,
    Reflex,
    ReflexAction,
    ReflexContext,
    ReflexDecision,
    ReflexEvaluationError,
    ReflexKind,
    ReflexStatus,
)
from mayen.ports.tools import (
    Caller,
    Confirmation,
    Effect,
    Role,
    Sensitivity,
    SkillConfig,
    Status,
    ToolResult,
    ToolSpec,
    TurnFlags,
    Verdict,
)
from mayen.ports.triggers import Priority, Trigger, TriggerSource
from mayen.skills import (
    note_delete,
    reflex_add,
    reflex_delete,
    reflex_list,
    reflex_toggle,
    switch,
)


class FakeEvaluator:
    def __init__(
        self,
        decisions: Sequence[ReflexDecision | Exception] = (),
        *,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self._decisions = list(decisions)
        self._gate = gate
        self._started = started
        self.contexts: list[ReflexContext] = []

    async def evaluate(self, ctx: ReflexContext) -> ReflexDecision:
        self.contexts.append(ctx)
        if self._started is not None:
            self._started.set()
        if self._gate is not None:
            await self._gate.wait()
        if not self._decisions:
            return ReflexDecision(speak=False)
        nxt = self._decisions.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _local_utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    """Yerel saatte verilen anı UTC'ye çevirir (test makinenin saat dilimine göre tutarlı)."""
    return datetime(year, month, day, hour, minute).astimezone().astimezone(UTC)


def _switch_spec() -> ToolSpec[Any]:
    spec = switch.spec(SkillConfig(switches=("gece lambası",)))
    assert spec is not None
    return spec


@pytest.mark.asyncio
async def test_direct_focus_lamp_reflex_respects_span_cooldown_dnd_and_pause(
    tmp_path: Path,
) -> None:
    """İlk canlı senaryo: gece `Game` açılınca Shelly gece lambası kodla (ms) açılır."""
    db = Database(tmp_path / "mayen.db")
    try:
        clock = FakeClock(_local_utc(2026, 12, 18, 22, 30))
        feed = Feed()
        events = SqliteEventLog(db)
        recorder = Recorder(events, clock, feed)
        store = SqliteReflexStore(db)
        registry = ToolRegistry([_switch_spec(), note_delete.SPEC])
        event_table = {**ROLE_TABLE, **system_table({Effect.EXTERNAL: [Sensitivity.GENERAL]})}

        ran_tools: list[tuple[str, dict[str, Any]]] = []

        async def run_tool(
            spec: ToolSpec[Any], args: BaseModel, _session: str | None
        ) -> ToolResult:
            ran_tools.append((spec.name, args.model_dump()))
            return ToolResult(Status.OK, {"switch": "gece lambası", "on": True}, relay=False)

        submitted: list[Trigger] = []

        async def submit(trigger: Trigger) -> None:
            submitted.append(trigger)

        dnd_active = True
        paused = False
        focus_lamp = Reflex(
            id="cfg:1:focus-lamp",
            name="focus-lamp",
            kind=ReflexKind.DIRECT,
            status=ReflexStatus.ACTIVE,
            event_kind=EventKind.TOOL_FINISHED,
            match={"tool": "apps", "result.status": "ok", "result.data.categories": "Game"},
            time_span="19:00-07:00",
            dedup=DedupMode.COOLDOWN,
            cooldown_s=300.0,
            respect_dnd=False,
            action=ReflexAction("switch", {"switch": "gece lambası", "on": True}),
            from_config=True,
        )
        engine = ReflexEngine(
            feed,
            store,
            registry,
            event_table,
            clock,
            recorder,
            run_tool,
            submit,
            lambda _pid, _s: "s1",
            paused=lambda: paused,
            dnd=lambda _now: DndStatus(active=dnd_active),
            config_reflexes=(focus_lamp,),
        )

        game_event = Event(
            Header(
                id=recorder.emit(EventKind.TURN_STARTED, "test").header.id,
                kind=EventKind.TOOL_FINISHED,
                source="test",
                time=clock.now(),
                session="s1",
                status=Status.OK,
            ),
            {
                "tool": "apps",
                "result": {
                    "status": "ok",
                    "data": {"opened": "Counter-Strike 2", "categories": ["Game"]},
                },
            },
        )

        # Gece 22:30 ve DND açıkken bile `direct` (`respect_dnd=False`) çalışır!
        await engine.handle_event(game_event)
        assert ran_tools == [("switch", {"switch": "gece lambası", "on": True})]
        assert submitted == []  # LLM turu açılmaz

        # Cooldown (300 sn) içinde tekrar çalışmaz.
        clock.advance(60)
        await engine.handle_event(game_event)
        assert len(ran_tools) == 1

        # Cooldown geçince ama acil durdurma (paused) açıkken çalışmaz (§10.7).
        clock.advance(300)
        paused = True
        await engine.handle_event(game_event)
        assert len(ran_tools) == 1

        # Pause kalkınca ama gündüz 14:00'te saat aralığı dışında olduğu için çalışmaz.
        paused = False
        clock.wall = _local_utc(2026, 12, 19, 14, 0)
        await engine.handle_event(game_event)
        assert len(ran_tools) == 1

        # Akşam 20:00'de tekrar çalışır.
        clock.wall = _local_utc(2026, 12, 19, 20, 0)
        await engine.handle_event(game_event)
        assert len(ran_tools) == 2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_direct_reflex_blocked_when_system_event_table_forbids_tool(
    tmp_path: Path,
) -> None:
    """§10.2, §10.3: `system` `event` tablosu izin vermiyorsa direct refleks çalışmaz."""
    db = Database(tmp_path / "mayen.db")
    try:
        clock = FakeClock(_local_utc(2026, 12, 18, 22, 0))
        feed = Feed()
        events = SqliteEventLog(db)
        recorder = Recorder(events, clock, feed)
        store = SqliteReflexStore(db)
        registry = ToolRegistry([_switch_spec()])
        # Boş event tablosu: `system` hiçbir tool çağıramaz.
        empty_event_table = {**ROLE_TABLE, **system_table({})}
        called = False

        async def run_tool(
            _spec: ToolSpec[Any], _args: BaseModel, _session: str | None
        ) -> ToolResult:
            nonlocal called
            called = True
            return ToolResult(Status.OK)

        async def submit(_trigger: Trigger) -> None:
            pass

        reflex = Reflex(
            id="cfg:1:lamp",
            name="lamp",
            kind=ReflexKind.DIRECT,
            status=ReflexStatus.ACTIVE,
            event_kind=EventKind.TOOL_FINISHED,
            match={"tool": "apps"},
            respect_dnd=False,
            action=ReflexAction("switch", {"switch": "gece lambası", "on": True}),
            from_config=True,
        )
        engine = ReflexEngine(
            feed,
            store,
            registry,
            empty_event_table,
            clock,
            recorder,
            run_tool,
            submit,
            lambda _pid, _s: "s1",
            config_reflexes=(reflex,),
        )
        ev = recorder.emit(EventKind.TOOL_FINISHED, "test", {"tool": "apps"}, session="s1")
        await engine.handle_event(ev)
        assert not called
        silent = [e for e in events.read() if e.header.kind is EventKind.REFLEX_SILENT]
        assert silent and silent[-1].body["reason"] == "denied"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_reasoned_morning_briefing_silent_then_next_day_speaks_and_cancels_on_turn(
    tmp_path: Path,
) -> None:
    """İkinci canlı senaryo: günün ilk etkileşiminde sabah değerlendirmesi + §7 + §11.3."""
    db = Database(tmp_path / "mayen.db")
    try:
        clock = FakeClock(_local_utc(2026, 12, 18, 8, 30))
        feed = Feed()
        events = SqliteEventLog(db)
        recorder = Recorder(events, clock, feed)
        store = SqliteReflexStore(db)
        presence = Presence()
        presence.connected("s1", DeviceId("dev-1"), "1")
        presence.interacted("1", "s1")

        started = asyncio.Event()
        gate = asyncio.Event()
        gate.set()
        evaluator = FakeEvaluator(
            [
                ReflexDecision(speak=False),  # 1. gün: sessiz kal (§7)
                ReflexDecision(
                    speak=True,
                    message="You have a dentist appointment at 15:00 today.",
                    priority=Priority.NORMAL,
                ),  # 2. gün: iptal edilecek
                ReflexDecision(
                    speak=True,
                    message="You have a dentist appointment at 15:00 today.",
                    priority=Priority.NORMAL,
                ),  # 2. gün: boşta tekrar çalışıp konuşacak
            ],
            gate=gate,
            started=started,
        )
        submitted: list[Trigger] = []

        async def submit(trigger: Trigger) -> None:
            submitted.append(trigger)

        async def run_tool(
            _spec: ToolSpec[Any], _args: BaseModel, _session: str | None
        ) -> ToolResult:
            return ToolResult(Status.OK)

        busy = False
        dnd_active = False
        morning = Reflex(
            id="cfg:1:morning",
            name="morning",
            kind=ReflexKind.REASONED,
            status=ReflexStatus.ACTIVE,
            event_kind=EventKind.PRESENCE_INTERACTED,
            time_span="06:00-12:00",
            dedup=DedupMode.DAILY,
            respect_dnd=True,
            prompt="Brief the owner if anything important is planned today.",
            from_config=True,
        )
        engine = ReflexEngine(
            feed,
            store,
            ToolRegistry([]),
            {**ROLE_TABLE, **system_table({})},
            clock,
            recorder,
            run_tool,
            submit,
            presence.target,
            owner_id=lambda: "1",
            facts=lambda: ["[2026-12-17, Ada] Has a dentist appointment on Dec 19."],
            reminders=lambda: ["Dentist (due 2026-12-19 15:00)"],
            is_busy=lambda: busy,
            dnd=lambda _now: DndStatus(active=dnd_active),
            evaluator=evaluator,
            config_reflexes=(morning,),
        )

        # 1. gün 08:30: model sessiz kalır; hiçbir Trigger açılmaz, `daily` kaydedilir.
        ev1 = recorder.emit(
            EventKind.PRESENCE_INTERACTED, "test", {"person_id": "1"}, session="s1"
        )
        await engine.handle_event(ev1)
        assert submitted == []
        assert len(evaluator.contexts) == 1
        assert "Dentist" in evaluator.contexts[0].reminders[0]
        silent = [e for e in events.read() if e.header.kind is EventKind.REFLEX_SILENT]
        assert silent and silent[-1].body["reason"] == "model_silent"

        # Aynı gün 10:00: `daily` dedup yüzünden model ikinci kez çağrılmaz.
        clock.wall = _local_utc(2026, 12, 18, 10, 0)
        await engine.handle_event(ev1)
        assert len(evaluator.contexts) == 1

        # 2. gün 08:00 ama DND açık → engellenir.
        clock.wall = _local_utc(2026, 12, 19, 8, 0)
        dnd_active = True
        await engine.handle_event(ev1)
        assert len(evaluator.contexts) == 1

        # 2. gün 08:15, DND kapalı: değerlendirme sürerken aktif tur gelir → iptal (§11.3)!
        dnd_active = False
        clock.wall = _local_utc(2026, 12, 19, 8, 15)
        started.clear()
        gate.clear()
        handle_task = asyncio.create_task(engine.handle_event(ev1))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        busy = True
        engine.notify_activity()
        await asyncio.wait_for(handle_task, timeout=2.0)
        assert submitted == []  # iptal edildi, konuşmadı

        # Aktif tur biter → boşta tekrar çalışır ve bu kez konuşur!
        busy = False
        gate.set()
        assert await engine.drain_reasoned_if_idle() == 1
        assert len(submitted) == 1
        assert submitted[0].source is TriggerSource.EVENT
        assert submitted[0].session == "s1"
        assert submitted[0].priority is Priority.NORMAL
        assert "dentist" in submitted[0].content.lower()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_reflex_skills_require_owner_confirmation_and_drafts_stay_inactive(
    tmp_path: Path,
) -> None:
    """§12: ekleme/değiştirme yalnız sahip onayıyla; `system` oluşturamaz; taslak susar."""
    db = Database(tmp_path / "mayen.db")
    try:
        clock = FakeClock(_local_utc(2026, 12, 18, 21, 0))
        feed = Feed()
        events = SqliteEventLog(db)
        recorder = Recorder(events, clock, feed)
        store = SqliteReflexStore(db)
        ran: list[str] = []

        async def run_tool(
            spec: ToolSpec[Any], _args: BaseModel, _session: str | None
        ) -> ToolResult:
            ran.append(spec.name)
            return ToolResult(Status.OK)

        async def submit(_trigger: Trigger) -> None:
            pass

        event_table = {**ROLE_TABLE, **system_table({Effect.EXTERNAL: [Sensitivity.GENERAL]})}
        engine = ReflexEngine(
            feed,
            store,
            ToolRegistry([_switch_spec()]),
            event_table,
            clock,
            recorder,
            run_tool,
            submit,
            lambda _pid, _s: "s1",
        )

        owner = Caller(Role.OWNER, "1", has_personal_device=True)
        guest = Caller(Role.UNKNOWN, None, has_personal_device=False)
        system_caller = Caller(Role.SYSTEM, None, has_personal_device=False)
        # `system` rolü WRITE·PERSONAL izinli olsa bile `requires_confirmation` onu reddeder!
        generous_sys = {
            **ROLE_TABLE,
            **system_table({Effect.WRITE: [Sensitivity.PERSONAL]}),
        }
        for spec in (reflex_add.SPEC, reflex_toggle.SPEC, reflex_delete.SPEC):
            owner_dec = decide(spec, owner, ROLE_TABLE, TurnFlags())
            assert owner_dec.verdict is Verdict.CONFIRM
            assert owner_dec.confirmation is Confirmation.INTENT
            assert decide(spec, guest, ROLE_TABLE, TurnFlags()).verdict is Verdict.DENY
            assert (
                decide(spec, system_caller, generous_sys, TurnFlags()).verdict is Verdict.DENY
            )

        ctx = ToolCtx(
            SqliteNoteStore(db),
            SqliteTimerStore(db),
            clock,
            NO_DEVICE,
            None,
            None,
            owner,
            {},
            FakeErasing(),
            FakeErasing(),
            reflexes=engine,
        )

        # Depoya taslak refleks ekle → olay gelince ÇALIŞMAZ.
        draft = engine.add(
            NewReflex(
                name="draft-lamp",
                kind=ReflexKind.DIRECT,
                status=ReflexStatus.DRAFT,
                event_kind=EventKind.TOOL_FINISHED,
                match={"tool": "apps"},
                respect_dnd=False,
                action=ReflexAction("switch", {"switch": "gece lambası", "on": True}),
            )
        )
        ev = recorder.emit(EventKind.TOOL_FINISHED, "test", {"tool": "apps"}, session="s1")
        await engine.handle_event(ev)
        assert ran == []

        # Sahip `reflex_toggle(active=True)` ile onaylayınca çalışmaya başlar!
        toggled = await reflex_toggle.SPEC.run(
            reflex_toggle.Args(id=draft.id, active=True),
            ctx,
        )
        assert toggled.status is Status.OK
        await engine.handle_event(ev)
        assert ran == ["switch"]

        # `reflex_add` + `reflex_list` + `reflex_delete` akışı.
        added = await reflex_add.SPEC.run(
            reflex_add.Args(
                name="morning-check",
                kind="reasoned",
                event_kind="presence.interacted",
                dedup="daily",
                prompt="Check reminders.",
            ),
            ctx,
        )
        assert added.status is Status.OK
        listed = await reflex_list.SPEC.run(reflex_list.Args(), ctx)
        assert listed.data["count"] == 2

        deleted = await reflex_delete.SPEC.run(
            reflex_delete.Args(id=str(added.data["id"])), ctx
        )
        assert deleted.status is Status.OK
        assert (await reflex_list.SPEC.run(reflex_list.Args(), ctx)).data["count"] == 1
    finally:
        db.close()


def test_matching_validation_and_decision_parser() -> None:
    ev = Event(
        Header(
            id=EventId(uuid.uuid4()),
            kind=EventKind.TOOL_FINISHED,
            source="test",
            time=datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
            status=Status.OK,
        ),
        {
            "tool": "apps",
            "result": {"status": "ok", "data": {"categories": ["Video", "Player"]}},
        },
    )
    assert matches(ev, {"tool": "apps", "result.data.categories": ["Video", "Player"]})
    assert matches(ev, {"tool": "apps", "result.data.categories": "Video"})
    assert not matches(ev, {"tool": "apps", "result.data.categories": "Game"})
    assert matches(ev, {"status": "ok"})

    with pytest.raises(ReflexConfigError):
        validate_reflex(
            NewReflex(
                name="bad-direct",
                kind=ReflexKind.DIRECT,
                status=ReflexStatus.ACTIVE,
                event_kind=EventKind.TOOL_FINISHED,
            )
        )
    with pytest.raises(ReflexConfigError):
        validate_reflex(
            NewReflex(
                name="bad-span",
                kind=ReflexKind.REASONED,
                status=ReflexStatus.ACTIVE,
                event_kind=EventKind.PRESENCE_INTERACTED,
                time_span="25:00-07:00",
                prompt="hi",
            )
        )

    dec = parse_decision(json.dumps({"speak": True, "message": "Hello", "priority": "normal"}))
    assert dec == ReflexDecision(True, "Hello", Priority.NORMAL)
    with pytest.raises(ReflexEvaluationError):
        parse_decision("not json")
