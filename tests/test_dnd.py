"""Paket 22 — Hedef cihaz, rahatsız etme (DND) politikası ve mod bitince özet (§12)."""

import asyncio
import json
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from fakes import FakeClock, MemoryEventLog
from mayen.adapters.storage.sqlite import Database, SqliteDndStore, SqliteTimerStore
from mayen.app.config import load
from mayen.app.screen import Screen
from mayen.app.server import core_app
from mayen.app.wiring import Core, discover_skills
from mayen.core.dnd import DndPolicy, in_schedule, parse_day, parse_span
from mayen.core.events import Recorder
from mayen.core.feed import Feed
from mayen.core.policy import ROLE_TABLE, decide
from mayen.core.presence import Presence
from mayen.core.timers import TimerDispatcher
from mayen.ports.dnd import ScheduleRule
from mayen.ports.events import EventKind
from mayen.ports.people import DeviceId
from mayen.ports.screen import SCHEMA_VERSION
from mayen.ports.timers import TimerState
from mayen.ports.tools import Caller, Role, Sensitivity, Status, TurnFlags, Verdict
from mayen.ports.triggers import Priority, Trigger
from mayen.skills import dnd as dnd_skill
from test_app import FixedIdentity, config_dir, ctx_for, until

OWNER = Caller(Role.OWNER, "1", has_personal_device=True)
GUEST = Caller(Role.ACQUAINTANCE, "2", has_personal_device=True)


def _request(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, method=method, data=data)
    if data is not None:
        req.add_header("Content-Type", "application/json")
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


def test_parse_span_and_schedule_across_midnight() -> None:
    span = parse_span("23:00-07:00")
    assert (span.start_minute, span.end_minute) == (23 * 60, 7 * 60)
    with pytest.raises(ValueError):
        parse_span("10:00-10:00")
    with pytest.raises(ValueError):
        parse_span("25:00-07:00")
    with pytest.raises(ValueError):
        parse_day("funday")

    rule = ScheduleRule((parse_day("mon"),), span, "gece")
    tz = datetime.now().astimezone().tzinfo
    # Pazartesi 23:30 → aktif; Salı 06:30 → aktif; Salı 07:00 → bitti; Salı 23:30 → kapalı
    assert in_schedule(datetime(2026, 12, 14, 23, 30, tzinfo=tz), rule)
    assert in_schedule(datetime(2026, 12, 15, 6, 30, tzinfo=tz), rule)
    assert not in_schedule(datetime(2026, 12, 15, 7, 0, tzinfo=tz), rule)
    assert not in_schedule(datetime(2026, 12, 15, 23, 30, tzinfo=tz), rule)


def test_dnd_store_persists_and_clears_only_active(tmp_path: Path) -> None:
    clock = FakeClock()
    now = clock.now()
    with Database(tmp_path / "m.db") as db:
        store = SqliteDndStore(db)
        store.add(now, now + timedelta(hours=1), "toplantı")
        store.add(now + timedelta(hours=3), now + timedelta(hours=4), "ders")
    with Database(tmp_path / "m.db") as db:
        store = SqliteDndStore(db)
        assert len(store.windows()) == 2
        assert store.clear_active(now + timedelta(minutes=10)) == 1
        [remaining] = store.windows()
        assert remaining.label == "ders"


def test_dnd_policy_rules_and_urgent_bypass(tmp_path: Path) -> None:
    tz = datetime.now().astimezone().tzinfo
    clock = FakeClock(datetime(2026, 12, 14, 23, 30, tzinfo=tz))
    log = MemoryEventLog()
    recorder = Recorder(log, clock)
    with Database(tmp_path / "m.db") as db:
        policy = DndPolicy(
            SqliteDndStore(db),
            clock,
            recorder,
            quiet_hours=parse_span("23:00-07:00"),
            schedules=(ScheduleRule((parse_day("tue"),), parse_span("09:00-12:00"), "ders"),),
        )
        # Sessiz saatler aktif: normal geçemez, urgent geçer (1a).
        st = policy.sync()
        assert st.active and st.reason == "quiet_hours"
        assert not policy.allows(Priority.NORMAL)
        assert policy.allows(Priority.URGENT)
        assert any(e.header.kind is EventKind.DND_CHANGED for e in log.events)

        # 08:00 Salı → sessiz saat bitti, ders henüz başlamadı.
        clock.advance(8.5 * 3600)
        assert not policy.sync().active
        assert policy.allows(Priority.NORMAL)

        # 09:30 Salı → ders programı aktif.
        clock.advance(1.5 * 3600)
        st = policy.sync()
        assert st.active and st.reason == "ders"

        # 12:30 Salı → ders bitti; elle DND aç ve kapat.
        clock.advance(3 * 3600)
        assert not policy.sync().active
        policy.enable(clock.now(), None, "odak")
        assert policy.status().active and policy.status().reason == "odak"
        assert policy.allows(Priority.URGENT)
        assert policy.disable() == 1
        assert not policy.status().active


async def test_timers_defer_during_dnd_and_summarize_when_ended(tmp_path: Path) -> None:
    clock = FakeClock()
    log = MemoryEventLog()
    recorder = Recorder(log, clock)
    with Database(tmp_path / "m.db") as db:
        dnd = DndPolicy(SqliteDndStore(db), clock, recorder)
        timers = SqliteTimerStore(db)
        t1 = timers.add(clock.now(), "ilaç", Priority.NORMAL, 60.0, Sensitivity.PERSONAL, "1")
        t2 = timers.add(clock.now(), "toplantı", Priority.HIGH, 60.0, Sensitivity.PERSONAL, "1")
        t_urgent = timers.add(
            clock.now(), "alarm", Priority.URGENT, 60.0, Sensitivity.PERSONAL, "1"
        )

        sent: list[Trigger] = []

        async def submit(trigger: Trigger) -> None:
            sent.append(trigger)

        dispatcher = TimerDispatcher(timers, clock, submit, lambda _p, _s: "s1", dnd=dnd.sync)
        dnd.enable(clock.now(), clock.now() + timedelta(minutes=30), "ders")
        await dispatcher.dispatch()

        # Yalnız urgent geçti; diğer ikisi DEFERRED oldu.
        assert [t.content for t in sent] == ["alarm"]
        assert timers.get(t_urgent.id).state is TimerState.FIRED  # type: ignore[union-attr]
        assert timers.get(t1.id).state is TimerState.DEFERRED  # type: ignore[union-attr]
        assert timers.get(t2.id).state is TimerState.DEFERRED  # type: ignore[union-attr]

        # DND bitince biriken iki hatırlatma tek bir özet turunda gider (2a).
        sent.clear()
        clock.advance(31 * 60)
        await dispatcher.dispatch()
        assert len(sent) == 1
        [summary] = sent
        assert summary.content == ""
        assert summary.priority is Priority.HIGH
        assert [item["text"] for item in summary.details["deferred"]] == ["ilaç", "toplantı"]
        assert summary.records == (f"timer:{t1.id}", f"timer:{t2.id}")
        assert timers.get(t1.id).state is TimerState.FIRED  # type: ignore[union-attr]
        assert timers.get(t2.id).state is TimerState.FIRED  # type: ignore[union-attr]


async def test_deferred_timers_wait_until_target_session_connects(tmp_path: Path) -> None:
    clock = FakeClock()
    recorder = Recorder(MemoryEventLog(), clock)
    with Database(tmp_path / "m.db") as db:
        dnd = DndPolicy(SqliteDndStore(db), clock, recorder)
        timers = SqliteTimerStore(db)
        timers.add(clock.now(), "su iç", Priority.NORMAL, 60.0, Sensitivity.PERSONAL, "1")
        target: list[str | None] = [None]
        sent: list[Trigger] = []

        async def submit(trigger: Trigger) -> None:
            sent.append(trigger)

        dispatcher = TimerDispatcher(
            timers, clock, submit, lambda _p, _s: target[0], dnd=dnd.sync
        )
        dnd.enable(clock.now(), clock.now() + timedelta(minutes=10))
        await dispatcher.dispatch()
        assert len(timers.deferred()) == 1

        clock.advance(11 * 60)
        await dispatcher.dispatch()
        assert sent == [] and len(timers.deferred()) == 1

        target[0] = "s1"
        await dispatcher.dispatch()
        assert len(sent) == 1 and timers.deferred() == []
        assert sent[0].details["deferred"][0]["text"] == "su iç"


def test_presence_keeps_last_interacted_device_across_reconnect() -> None:
    presence = Presence()
    phone = DeviceId("nPhone")
    pc = DeviceId("nPC")
    presence.connected("s-phone-1", phone, "1")
    presence.connected("s-pc", pc, "1")
    presence.interacted("1", "s-phone-1")
    presence.disconnected("s-phone-1")
    # Kişi telefona dönünce PC daha eski olsa bile hedef yine son cihaz (telefon) olur.
    presence.connected("s-phone-2", phone, "1")
    assert presence.target("1", Sensitivity.PERSONAL) == "s-phone-2"


async def test_dnd_skill_permissions_and_actions(tmp_path: Path) -> None:
    assert "dnd" in {s.name for s in discover_skills()}
    assert decide(dnd_skill.SPEC, OWNER, ROLE_TABLE, TurnFlags()).verdict is Verdict.ALLOW
    assert decide(dnd_skill.SPEC, GUEST, ROLE_TABLE, TurnFlags()).verdict is Verdict.DENY

    clock = FakeClock()
    with Database(tmp_path / "m.db") as db:
        policy = DndPolicy(SqliteDndStore(db), clock, Recorder(MemoryEventLog(), clock))
        ctx = replace(ctx_for(db), clock=clock, dnd=policy)

        r_on = await dnd_skill.SPEC.run(
            dnd_skill.Args(action="on", minutes=45, label="ders"), ctx
        )
        assert r_on.status is Status.OK and r_on.data["active"] is True
        assert r_on.data["label"] == "ders"

        r_status = await dnd_skill.SPEC.run(dnd_skill.Args(action="status"), ctx)
        assert r_status.data["active"] is True and len(r_status.data["windows"]) == 1

        r_off = await dnd_skill.SPEC.run(dnd_skill.Args(action="off"), ctx)
        assert r_off.data["active"] is False and r_off.data["cleared"] == 1

        # Saat aralığı (gece yarısını aşsa da ertesi güne sarar):
        r_span = await dnd_skill.SPEC.run(
            dnd_skill.Args(action="on", start="23:00", end="01:00", label="uyku"), ctx
        )
        assert r_span.status is Status.OK

        # Çelişkili argüman → ERROR
        r_bad = await dnd_skill.SPEC.run(
            dnd_skill.Args(action="on", minutes=10, end="18:00"), ctx
        )
        assert r_bad.status is Status.ERROR


async def test_http_dnd_endpoints_require_owner(tmp_path: Path) -> None:
    async with serving(tmp_path) as (core, identity, base):
        identity.next = DeviceId("nShared")
        code, _ = await asyncio.to_thread(_request, "GET", f"{base}/dnd")
        assert code == 403

        identity.next = DeviceId("nPhone")
        code, _ = await asyncio.to_thread(
            _request,
            "POST",
            f"{base}/dnd",
            body={"action": "on"},
            headers={"Origin": "http://x"},
        )
        assert code == 403

        code, body = await asyncio.to_thread(_request, "GET", f"{base}/dnd")
        assert code == 200 and body["active"] is False

        code, body = await asyncio.to_thread(
            _request,
            "POST",
            f"{base}/dnd",
            body={"action": "on", "minutes": 30, "label": "ders"},
        )
        assert code == 200 and body["active"] is True and body["reason"] == "ders"
        assert core.dnd.status().active

        code, body = await asyncio.to_thread(
            _request, "POST", f"{base}/dnd", body={"action": "off"}
        )
        assert code == 200 and body["active"] is False


async def test_screen_streams_dnd_initial_and_changes(tmp_path: Path) -> None:
    clock = FakeClock()
    feed = Feed()
    recorder = Recorder(MemoryEventLog(), clock, feed)
    sent: list[dict[str, Any]] = []

    async def send(raw: str) -> None:
        sent.append(json.loads(raw))

    with Database(tmp_path / "m.db") as db:
        policy = DndPolicy(SqliteDndStore(db), clock, recorder)
        policy.enable(clock.now(), None, "odak")
        screen = Screen("s1", send, lambda: True, dnd_status=policy.status)
        task = asyncio.create_task(screen.follow(feed))
        await asyncio.sleep(0.01)
        assert sent == [
            {
                "schema_version": SCHEMA_VERSION,
                "type": "dnd",
                "active": True,
                "reason": "odak",
                "until": None,
            }
        ]
        policy.disable()
        await asyncio.sleep(0.01)
        task.cancel()
        assert sent[-1]["type"] == "dnd" and sent[-1]["active"] is False
