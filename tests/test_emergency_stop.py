"""Paket 20 — Acil durdurma ve proaktif duraklatma (§10.7)."""

import asyncio
import json
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn
from pipecat.frames.frames import Frame, InputTransportMessageFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test
from pydantic import BaseModel

from fakes import FakeClock, MemoryEventLog, session_transcript
from mayen.adapters.storage.sqlite import Database, SqliteProactiveStore, SqliteTimerStore
from mayen.app.config import load
from mayen.app.main import main
from mayen.app.screen import Screen
from mayen.app.server import core_app
from mayen.app.wiring import Core, discover_skills
from mayen.core.events import Recorder, SystemClock
from mayen.core.feed import Feed
from mayen.core.policy import ROLE_TABLE, decide
from mayen.core.proactive import Proactive
from mayen.core.registry import ToolRegistry
from mayen.core.timers import TimerDispatcher
from mayen.core.turns import Turns
from mayen.pipeline.events import SessionEvents
from mayen.pipeline.session import Sessions, TriggerGate
from mayen.pipeline.text import TextInput
from mayen.pipeline.tools import AuthorizedTools
from mayen.ports.channels import (
    CLIENT_RESUME_PROACTIVE,
    CLIENT_STOP,
    MessageKind,
    WireMessage,
    decode_control,
    encode_control,
)
from mayen.ports.events import EventKind
from mayen.ports.people import DeviceId
from mayen.ports.proactive import StopScope
from mayen.ports.screen import SCHEMA_VERSION
from mayen.ports.timers import TimerState
from mayen.ports.tools import (
    Caller,
    Confirmation,
    Effect,
    Role,
    Sensitivity,
    Status,
    ToolContext,
    ToolResult,
    ToolSpec,
    TurnFlags,
    Verdict,
)
from mayen.ports.triggers import Fate, Priority, Trigger, TriggerSource
from mayen.skills import proactive_pause
from test_app import FixedIdentity, config_dir, ctx_for, until

OWNER = Caller(Role.OWNER, "1", has_personal_device=True)
GUEST = Caller(Role.ACQUAINTANCE, "2", has_personal_device=True)
SYSTEM = Caller(Role.SYSTEM, None, has_personal_device=False)


def _request(
    method: str, url: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


@asynccontextmanager
async def serving(tmp_path: Path) -> AsyncIterator[tuple[Core, FixedIdentity, str]]:
    config = load(config_dir(tmp_path), {"MAYEN_MODEL": "local"})
    config.storage_path.parent.mkdir(parents=True)
    with Database(config.storage_path) as db:
        core = Core(config, db)
        core.people.create_owner("Sinan", "tr", None, (DeviceId("nPhone"),))
        identity = FixedIdentity()
        server = uvicorn.Server(
            uvicorn.Config(core_app(core, identity), host="127.0.0.1", port=0, log_config=None)
        )
        task = asyncio.create_task(server.serve())
        await until(lambda: server.started)
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            yield core, identity, f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await task


def test_proactive_store_persists_across_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "m.db"
    with Database(db_path) as db:
        store = SqliteProactiveStore(db)
        assert not store.is_paused()
        store.set_paused(True)
        assert store.is_paused()
    with Database(db_path) as db:
        store = SqliteProactiveStore(db)
        assert store.is_paused()
        store.set_paused(False)
        assert not store.is_paused()


async def test_timers_do_not_fire_while_proactive_is_paused(tmp_path: Path) -> None:
    clock = FakeClock()
    log = MemoryEventLog()
    recorder = Recorder(log, clock)
    with Database(tmp_path / "m.db") as db:
        proactive = Proactive(SqliteProactiveStore(db), recorder)
        timers = SqliteTimerStore(db)
        timer = timers.add(
            clock.now(), "su iç", Priority.NORMAL, 120.0, Sensitivity.GENERAL, "1"
        )
        sent: list[Trigger] = []

        async def submit(trigger: Trigger) -> None:
            sent.append(trigger)

        dispatcher = TimerDispatcher(
            timers, clock, submit, lambda _p, _s: "s1", paused=proactive.is_paused
        )
        proactive.pause()
        await dispatcher.dispatch()
        assert sent == []
        assert timers.get(timer.id) is not None
        assert timers.get(timer.id).state is TimerState.PENDING  # type: ignore[union-attr]

        assert proactive.resume("http") is True
        clock.advance(30.0)
        await dispatcher.dispatch()
        assert len(sent) == 1
        assert timers.get(timer.id).state is TimerState.FIRED  # type: ignore[union-attr]


class _NoArgs(BaseModel):
    pass


async def _slow_body(_: BaseModel, __: ToolContext) -> ToolResult:
    await asyncio.sleep(5)
    return ToolResult(Status.OK)


class _FakeGate:
    async def request(
        self,
        spec: ToolSpec[Any],
        args: BaseModel,
        kind: Confirmation,
        execute: Callable[[], Awaitable[ToolResult]],
        requester: Caller,
    ) -> None:
        pass


async def test_authorized_tools_cancel_running_records_cancelled() -> None:
    log = MemoryEventLog()
    events = SessionEvents(Recorder(log, FakeClock()), "s1", lambda: None)
    slow = ToolSpec(
        name="slow",
        description="slow",
        args=_NoArgs,
        effect=Effect.READ,
        sensitivity=Sensitivity.GENERAL,
        sends_outside=False,
        timeout_s=10.0,
        run=_slow_body,
    )
    tools = AuthorizedTools(
        ToolRegistry([slow]),
        lambda: ROLE_TABLE,
        lambda _s, _c: cast(ToolContext, None),
        _FakeGate(),
        lambda: OWNER,
        TurnFlags,
        events,
    )
    task = asyncio.create_task(tools.call(slow, {}))
    await asyncio.sleep(0.02)
    await tools.cancel_running()
    with pytest.raises(asyncio.CancelledError):
        await task
    finished = [e for e in log.events if e.header.kind is EventKind.TOOL_FINISHED]
    assert len(finished) == 1
    assert finished[0].header.status is Status.CANCELLED


class _Step(FrameProcessor):
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, SleepFrame):
            await super().push_frame(frame, direction)
            return
        await self.push_frame(frame, direction)


def _make_sessions(tmp_path: Path) -> tuple[Sessions, Proactive, MemoryEventLog]:
    log = MemoryEventLog()
    recorder = Recorder(log, SystemClock())
    turns = Turns({**dict.fromkeys(TriggerSource, Fate.RESTART)})
    paused = [False]

    def pause() -> bool:
        if paused[0]:
            return False
        paused[0] = True
        return True

    sessions = Sessions(turns, Priority.NORMAL, recorder=recorder, pause_proactive=pause)

    # Testlerde `pause()` durumunu doğrudan Proactive olmadan izlemek yeterli.
    class _Store:
        def is_paused(self) -> bool:
            return paused[0]

        def set_paused(self, v: bool) -> None:
            paused[0] = v

    return sessions, Proactive(_Store(), recorder), log


async def test_emergency_stop_scopes(tmp_path: Path) -> None:
    # 1. Kişi turu sürerken oturum içi durdurma: yalnız o tur kesilir, proaktif açık kalır.
    sessions, proactive, log = _make_sessions(tmp_path)
    heard, _ = session_transcript(sessions)
    dropped: list[str] = []

    async def drop_fn() -> None:
        dropped.append("dropped")

    TriggerGate(
        "s1",
        sessions,
        lambda _: OWNER,
        Recorder(log, SystemClock()),
        heard,
        settle_s=0.1,
        response_timeout_s=0.5,
        drops=[drop_fn],
    )
    gate2 = TriggerGate(
        "s2",
        sessions,
        lambda _: OWNER,
        Recorder(log, SystemClock()),
        heard,
        settle_s=0.1,
        response_timeout_s=0.5,
    )
    # s1 kişi turu, s2 bekleyebilen ayrı oturum yok (max_running=1)
    await sessions.submit(Trigger("s1", Priority.NORMAL, TriggerSource.TEXT, "selam", OWNER))
    res1 = await sessions.emergency_stop("text", session="s1")
    assert res1.scope is StopScope.TURN
    assert not res1.proactive_paused
    assert not proactive.is_paused()
    assert len(res1.stopped_turns) == 1
    assert dropped == ["dropped"]
    assert sessions.running("s1") is None

    # 2. System turu sürerken oturum içi durdurma: tümü + bekleyen system düşer + proaktif.
    await sessions.submit(Trigger("s1", Priority.LOW, TriggerSource.TIMER, "hatırlat", SYSTEM))
    await sessions.submit(Trigger("s2", Priority.LOW, TriggerSource.TIMER, "bekleyen", SYSTEM))
    res2 = await sessions.emergency_stop("text", session="s1")
    assert res2.scope is StopScope.ALL
    assert res2.proactive_paused
    assert proactive.is_paused()
    assert sessions.running("s1") is None
    assert sessions._turns.waiting("s2") == []

    # 3. Oturumsuz genel durdurma her zaman ALL + proaktif kapatır (boşta bile).
    proactive.resume("http")
    assert not proactive.is_paused()
    res3 = await sessions.emergency_stop("http")
    assert res3.scope is StopScope.ALL
    assert res3.proactive_paused
    assert proactive.is_paused()
    assert gate2.session == "s2"


def test_proactive_pause_skill_is_owner_only_and_no_resume_skill() -> None:
    specs = discover_skills()
    names = {s.name for s in specs}
    assert "proactive_pause" in names
    assert all("resume" not in n for n in names)

    spec = proactive_pause.SPEC
    assert decide(spec, OWNER, ROLE_TABLE, TurnFlags()).verdict is Verdict.ALLOW
    assert decide(spec, GUEST, ROLE_TABLE, TurnFlags()).verdict is Verdict.DENY


async def test_proactive_pause_skill_pauses_and_logs(tmp_path: Path) -> None:
    with Database(tmp_path / "m.db") as db:
        ctx = ctx_for(db)
        log = MemoryEventLog()
        recorder = Recorder(log, SystemClock())
        proactive = Proactive(SqliteProactiveStore(db), recorder)
        sessions = Sessions(
            Turns(dict.fromkeys(TriggerSource, Fate.CANCEL)),
            Priority.NORMAL,
            recorder=recorder,
            pause_proactive=proactive.pause,
        )

        class _Handle:
            def pause(self) -> bool:
                return sessions.pause_proactive("tool", session="s1")

        from dataclasses import replace

        tool_ctx = replace(ctx, proactive=_Handle())
        r1 = await proactive_pause.SPEC.run(proactive_pause.NoArgs(), tool_ctx)
        assert r1.status is Status.OK
        assert r1.data == {"paused": True, "already_paused": False}
        assert proactive.is_paused()

        r2 = await proactive_pause.SPEC.run(proactive_pause.NoArgs(), tool_ctx)
        assert r2.data == {"paused": True, "already_paused": True}
        stops = [e for e in log.events if e.header.kind is EventKind.EMERGENCY_STOP]
        assert len(stops) == 2


async def test_http_endpoints_require_owner_and_reject_origin(tmp_path: Path) -> None:
    async with serving(tmp_path) as (core, identity, base):
        # Doğrulanmamış cihaz → 403
        identity.next = None
        code, _ = await asyncio.to_thread(_request, "POST", f"{base}/stop")
        assert code == 403

        # Ortak cihaz → 403
        identity.next = DeviceId("nShared")
        code, _ = await asyncio.to_thread(_request, "GET", f"{base}/proactive")
        assert code == 403

        # Tarayıcı Origin başlığı → 403 (sahip cihazından bile)
        identity.next = DeviceId("nPhone")
        code, _ = await asyncio.to_thread(
            _request, "POST", f"{base}/stop", {"Origin": "http://localhost:5173"}
        )
        assert code == 403

        # Sahip cihazı → 200
        code, body = await asyncio.to_thread(_request, "GET", f"{base}/proactive")
        assert code == 200 and body == {"paused": False}

        code, body = await asyncio.to_thread(_request, "POST", f"{base}/stop")
        assert code == 200 and body["scope"] == "all" and body["proactive_paused"] is True
        assert core.proactive.is_paused()

        code, body = await asyncio.to_thread(_request, "GET", f"{base}/proactive")
        assert code == 200 and body == {"paused": True}

        code, body = await asyncio.to_thread(_request, "POST", f"{base}/proactive/resume")
        assert code == 200 and body == {"paused": False, "was_paused": True}
        assert not core.proactive.is_paused()


class _Conf:
    def __init__(self, awaiting: bool) -> None:
        self.awaiting = awaiting

    def answer(self, _: Any) -> None:  # noqa: ANN401
        pass


class _Call(FrameProcessor):
    def __init__(self, session: str, sessions: Sessions) -> None:
        super().__init__()
        self._session = session
        self._sessions = sessions


async def test_text_channel_stop_works_while_awaiting_and_resume_is_owner_only(
    tmp_path: Path,
) -> None:
    log = MemoryEventLog()
    recorder = Recorder(log, SystemClock())
    turns = Turns(dict.fromkeys(TriggerSource, Fate.CANCEL))
    with Database(tmp_path / "m.db") as db:
        proactive = Proactive(SqliteProactiveStore(db), recorder)
        sessions = Sessions(
            turns, Priority.NORMAL, recorder=recorder, pause_proactive=proactive.pause
        )
        heard, _ = session_transcript(sessions)
        gate = TriggerGate(
            "s1",
            sessions,
            lambda _: OWNER,
            recorder,
            heard,
            settle_s=0.1,
            response_timeout_s=0.3,
        )
        # Yazılı kanal: ortak cihaz durdurabilir ama geri açamaz.
        shared = Caller(Role.UNKNOWN, None, has_personal_device=False)
        resumed: list[str] = []

        def resume(src: str) -> bool:
            resumed.append(src)
            return proactive.resume(src)

        text_shared = TextInput(
            "s1",
            sessions,
            _Conf(awaiting=True),
            shared,
            Priority.NORMAL,
            heard._transcript,
            resume,
        )
        text_owner = TextInput(
            "s1",
            sessions,
            _Conf(awaiting=False),
            OWNER,
            Priority.NORMAL,
            heard._transcript,
            resume,
        )
        # Onay bekleyen system turunu durdur:
        await sessions.submit(Trigger("s1", Priority.LOW, TriggerSource.TIMER, "x", SYSTEM))
        sessions.set_closed("s1", True)
        await run_test(
            Pipeline([text_shared, gate]),
            frames_to_send=[
                InputTransportMessageFrame(message=WireMessage(MessageKind.STOP)),
                InputTransportMessageFrame(message=WireMessage(MessageKind.RESUME_PROACTIVE)),
            ],
        )
        assert proactive.is_paused()
        assert resumed == []

        # Sahip yazılı kanaldan proaktifi geri açar:
        await run_test(
            Pipeline([text_owner, gate]),
            frames_to_send=[
                InputTransportMessageFrame(message=WireMessage(MessageKind.RESUME_PROACTIVE)),
            ],
        )
        assert not proactive.is_paused()
        assert resumed == ["text"]


async def test_screen_sends_initial_and_live_proactive_messages() -> None:
    feed = Feed()
    sent: list[dict[str, Any]] = []

    async def send(raw: str) -> None:
        sent.append(json.loads(raw))

    paused = [True]
    screen = Screen("s1", send, lambda: True, proactive_paused=lambda: paused[0])
    task = asyncio.create_task(screen.follow(feed))
    await asyncio.sleep(0.01)
    assert sent == [{"schema_version": SCHEMA_VERSION, "type": "proactive", "paused": True}]

    recorder = Recorder(MemoryEventLog(), SystemClock(), feed)
    recorder.emit(
        EventKind.PROACTIVE_RESUMED,
        "test",
        {"source": "http", "was_paused": True},
        status=Status.OK,
    )
    recorder.emit(
        EventKind.EMERGENCY_STOP,
        "test",
        {"scope": "all", "source": "http", "stopped_turns": [], "proactive_paused": True},
        status=Status.OK,
    )
    await asyncio.sleep(0.01)
    task.cancel()
    assert [m["paused"] for m in sent] == [True, False, True]


def test_control_message_roundtrip_and_cli_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = encode_control(CLIENT_STOP)
    assert decode_control(raw) == CLIENT_STOP
    assert decode_control(encode_control(CLIENT_RESUME_PROACTIVE)) == CLIENT_RESUME_PROACTIVE
    assert decode_control('{"type": "audio_input"}') is None

    cfg = config_dir(tmp_path)
    # Sunucu kapalıyken port'u kapalı seç: yerel SQLite üzerinden çalışır.
    closed_cfg = cfg.read_text(encoding="utf-8").replace("port: 8765", "port: 1")
    cfg.write_text(closed_cfg, encoding="utf-8")
    (tmp_path / "data").mkdir()
    with Database(tmp_path / "data" / "mayen.db"):
        pass

    assert main(["--config", str(cfg), "stop"]) == 0
    assert json.loads(capsys.readouterr().out)["proactive_paused"] is True

    assert main(["--config", str(cfg), "proactive", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"paused": True}

    assert main(["--config", str(cfg), "proactive", "resume"]) == 0
    assert json.loads(capsys.readouterr().out) == {"paused": False, "was_paused": True}
