"""Refleks motoru (§12, §7, §10.3): mevcut `Feed`/`Trigger` üstüne doğrudan ve yorumlu tepkiler.

- `direct`: koşulu ve eylemi net tepkiler modeli uyandırmadan kodla yürütülür (ms); yine de
  `system` rolünün `event` yetki tablosundan geçer.
- `reasoned`: bağlam ve hafıza birleştiren tepkiler boşta iken (§11.3) modele sorulur; aktif
  tur gelince iptal edilir, model gerek görmezse sessiz kalır (§7).
- Acil durdurma (`proactive.is_paused`) tüm refleksleri keser; DND varsayılan olarak
  `reasoned` refleksleri (`URGENT` hariç) engeller, `direct` ortam otomasyonlarını geçirir.
- Tekrar engelleme kalıcıdır (`ReflexStore.record_run`).
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from mayen.core.context import when
from mayen.core.dnd import in_span, parse_span
from mayen.core.events import Recorder
from mayen.core.feed import Feed
from mayen.core.policy import PolicyTable, decide
from mayen.core.registry import ToolRegistry
from mayen.core.timers import SYSTEM
from mayen.ports.dnd import DndStatus
from mayen.ports.events import Clock, Event, EventKind
from mayen.ports.reflexes import (
    DedupMode,
    NewReflex,
    Reflex,
    ReflexContext,
    ReflexEvaluationError,
    ReflexEvaluator,
    ReflexKind,
    ReflexStatus,
    ReflexStore,
)
from mayen.ports.tools import Sensitivity, Status, ToolResult, ToolSpec, TurnFlags, Verdict
from mayen.ports.triggers import Priority, Trigger, TriggerSource

log = logging.getLogger(__name__)

_REFLEX_OWN_EVENTS = frozenset({EventKind.REFLEX_FIRED, EventKind.REFLEX_SILENT})
_MISSING = object()


class ReflexConfigError(ValueError):
    """Refleks tanımı tutarsız (geçersiz saat aralığı, eksik eylem veya talimat)."""


def validate_reflex(reflex: Reflex | NewReflex) -> None:
    """Refleks alanlarını açılışta ve eklemede doğrular."""
    if not reflex.name.strip():
        raise ReflexConfigError("reflex name cannot be empty")
    if reflex.cooldown_s < 0:
        raise ReflexConfigError("cooldown_s must be non-negative")
    if reflex.time_span is not None:
        try:
            parse_span(reflex.time_span)
        except ValueError as e:
            raise ReflexConfigError(str(e)) from e
    if reflex.kind is ReflexKind.DIRECT:
        if reflex.action is None or not reflex.action.tool.strip():
            raise ReflexConfigError("direct reflex requires an action with a tool name")
    elif not reflex.prompt.strip():
        raise ReflexConfigError("reasoned reflex requires a non-empty prompt")


def _lookup(event: Event, path: str) -> object:
    """Olay gövdesinde (ve yoksa üstbilgide) noktalı yolu okur."""
    if path == "status":
        if "status" in event.body:
            return event.body["status"]
        return None if event.header.status is None else event.header.status.value
    if path == "session":
        return event.body.get("session", event.header.session)
    cur: object = event.body
    for part in path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def _value_matches(actual: object, expected: object) -> bool:
    if actual is _MISSING:
        return False
    if isinstance(actual, (list, tuple)):
        if isinstance(expected, (list, tuple)):
            return all(item in actual for item in expected)
        return expected in actual
    if isinstance(expected, (list, tuple)):
        return actual in expected
    return bool(actual == expected)


def matches(event: Event, rule: Mapping[str, Any]) -> bool:
    """Olayın gövdesi verilen tüm noktalı yol koşullarına uyuyor mu."""
    return all(
        _value_matches(_lookup(event, path), expected) for path, expected in rule.items()
    )


def is_duplicate(reflex: Reflex, last: datetime | None, now: datetime) -> bool:
    """Aynı refleks bu pencerede zaten çalıştı mı (§12 tekrar engelleme)."""
    if last is None:
        return False
    if reflex.dedup is DedupMode.DAILY:
        return last.astimezone().date() == now.astimezone().date()
    return (now - last).total_seconds() < reflex.cooldown_s


def _dedup_key(reflex: Reflex, event: Event) -> str:
    custom = event.body.get("dedup_key")
    if isinstance(custom, str) and custom:
        return custom
    if reflex.dedup is DedupMode.DAILY:
        return "daily"
    return "default"


type DirectRunner = Callable[[ToolSpec[Any], BaseModel, str | None], Awaitable[ToolResult]]


class ReflexEngine:
    """Olay akışından refleksleri değerlendirir ve `ReflexControl` yönetimini sunar (§12)."""

    def __init__(
        self,
        feed: Feed,
        store: ReflexStore,
        registry: ToolRegistry,
        event_table: PolicyTable,
        clock: Clock,
        recorder: Recorder,
        run_tool: DirectRunner,
        submit: Callable[[Trigger], Awaitable[None]],
        target: Callable[[str | None, Sensitivity], str | None],
        *,
        owner_id: Callable[[], str | None] = lambda: None,
        facts: Callable[[], Sequence[str]] = lambda: (),
        reminders: Callable[[], Sequence[str]] = lambda: (),
        is_busy: Callable[[], bool] = lambda: False,
        paused: Callable[[], bool] = lambda: False,
        dnd: Callable[[datetime], DndStatus] | None = None,
        evaluator: ReflexEvaluator | None = None,
        config_reflexes: Sequence[Reflex] = (),
        poll_s: float = 1.0,
    ) -> None:
        for r in config_reflexes:
            validate_reflex(r)
        self._feed = feed
        self._store = store
        self._registry = registry
        self._event_table = event_table
        self._clock = clock
        self._recorder = recorder
        self._run_tool = run_tool
        self._submit = submit
        self._target = target
        self._owner_id = owner_id
        self._facts = facts
        self._reminders = reminders
        self._is_busy = is_busy
        self._paused = paused
        self._dnd = dnd
        self._evaluator = evaluator
        self._config_reflexes = tuple(config_reflexes)
        self._poll_s = poll_s
        self._pending: list[tuple[Reflex, Event, str]] = []
        self._job: asyncio.Task[bool] | None = None

    # --- `ports.reflexes.ReflexControl` ---

    def list_all(self) -> list[Reflex]:
        return [*self._config_reflexes, *self._store.list()]

    def add(self, reflex: NewReflex) -> Reflex:
        validate_reflex(reflex)
        return self._store.add(reflex)

    def set_status(self, reflex_id: str, status: ReflexStatus) -> bool:
        return self._store.set_status(reflex_id, status)

    def delete(self, reflex_id: str) -> bool:
        return self._store.delete(reflex_id)

    # --- çalışma zamanı (§12, §11.3) ---

    def notify_activity(self) -> None:
        """Aktif tur kuyruğa girdi: çalışan yorumlu refleks değerlendirmesini iptal et."""
        if self._job is not None and not self._job.done():
            self._job.cancel()

    async def handle_event(self, event: Event) -> None:
        """Tek bir olayı bütün etkin reflekslerle eşleştirir."""
        if event.header.kind in _REFLEX_OWN_EVENTS:
            return
        if self._paused():
            return
        now = self._clock.now()
        dnd_active = False if self._dnd is None else self._dnd(now).active

        for reflex in self.list_all():
            if reflex.status is not ReflexStatus.ACTIVE:
                continue
            if reflex.event_kind is not event.header.kind:
                continue
            if not matches(event, reflex.match):
                continue
            if reflex.time_span is not None and not in_span(
                now.astimezone(), parse_span(reflex.time_span)
            ):
                continue
            if dnd_active and reflex.respect_dnd and reflex.priority is not Priority.URGENT:
                self._emit_silent(reflex, "dnd", event.header.session)
                continue
            key = _dedup_key(reflex, event)
            if is_duplicate(reflex, self._store.last_run(reflex.id, key), now):
                continue

            if reflex.kind is ReflexKind.DIRECT:
                await self._run_direct(reflex, event, key, now)
            else:
                self._queue_reasoned(reflex, event, key)

        if not self._is_busy():
            await self.drain_reasoned_if_idle()

    async def _run_direct(self, reflex: Reflex, event: Event, key: str, now: datetime) -> None:
        assert reflex.action is not None
        spec = self._registry.get(reflex.action.tool)
        if spec is None:
            self._emit_silent(reflex, "unknown_tool", event.header.session)
            return
        # Her refleks eylemi `system` rolünün `event` yetki tablosundan geçer (§10.2, §10.3).
        decision = decide(spec, SYSTEM, self._event_table, TurnFlags())
        if decision.verdict is not Verdict.ALLOW:
            self._emit_silent(reflex, "denied", event.header.session)
            return
        try:
            args = spec.args.model_validate(dict(reflex.action.arguments))
        except ValidationError:
            self._emit_silent(reflex, "invalid_args", event.header.session)
            return
        try:
            result = await asyncio.wait_for(
                self._run_tool(spec, args, event.header.session),
                timeout=spec.timeout_s,
            )
        except Exception:
            log.exception("direct reflex %s failed", reflex.name)
            self._emit_silent(reflex, "error", event.header.session)
            return
        if result.status is Status.OK:
            self._store.record_run(reflex.id, key, now)
            self._recorder.emit(
                EventKind.REFLEX_FIRED,
                __name__,
                {
                    "reflex_id": reflex.id,
                    "name": reflex.name,
                    "kind": reflex.kind.value,
                    "tool": spec.name,
                },
                session=event.header.session,
                status=Status.OK,
            )
        else:
            self._emit_silent(reflex, f"tool_{result.status.value}", event.header.session)

    def _queue_reasoned(self, reflex: Reflex, event: Event, key: str) -> None:
        if any(r.id == reflex.id and k == key for r, _, k in self._pending):
            return
        self._pending.append((reflex, event, key))

    async def drain_reasoned_if_idle(self) -> int:
        """Boştayken bekleyen yorumlu refleksleri değerlendirir; işlenen sayıyı döner."""
        handled = 0
        while self._pending and not self._is_busy() and not self._paused():
            reflex, event, key = self._pending[0]
            task = asyncio.create_task(self._evaluate_reasoned(reflex, event, key))
            self._job = task
            try:
                completed = await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                log.info("reasoned reflex %s cancelled by active turn", reflex.name)
                break
            finally:
                if self._job is task:
                    self._job = None
            if completed:
                self._pending.pop(0)
                handled += 1
            else:
                # Hata veya hedef yok: kuyruğu tıkamasın diye düşür, sonraki olayda dener.
                self._pending.pop(0)
        return handled

    async def _evaluate_reasoned(self, reflex: Reflex, event: Event, key: str) -> bool:
        if self._evaluator is None:
            self._emit_silent(reflex, "no_evaluator", event.header.session)
            return False
        now = self._clock.now()
        if (
            self._dnd is not None
            and self._dnd(now).active
            and reflex.respect_dnd
            and reflex.priority is not Priority.URGENT
        ):
            self._emit_silent(reflex, "dnd", event.header.session)
            return False
        if is_duplicate(reflex, self._store.last_run(reflex.id, key), now):
            return True

        ctx = ReflexContext(
            when=when(now),
            reflex_name=reflex.name,
            prompt=reflex.prompt,
            event_kind=event.header.kind.value,
            event_body=dict(event.body),
            facts=tuple(self._facts()),
            reminders=tuple(self._reminders()),
        )
        try:
            decision = await self._evaluator.evaluate(ctx)
        except ReflexEvaluationError:
            log.warning("reasoned reflex %s evaluation failed", reflex.name, exc_info=True)
            self._emit_silent(reflex, "evaluation_error", event.header.session)
            return False

        if not decision.speak or not decision.message.strip():
            # §7 sessiz kal: model gerek görmedi; dedup'a yaz ki tekrar sormasın.
            self._store.record_run(reflex.id, key, now)
            self._emit_silent(reflex, "model_silent", event.header.session)
            return True

        person_id = reflex.person_id or self._owner_id()
        session = self._target(person_id, reflex.sensitivity)
        if session is None:
            self._emit_silent(reflex, "no_target", event.header.session)
            return False

        await self._submit(
            Trigger(
                session=session,
                priority=decision.priority,
                source=TriggerSource.EVENT,
                content=decision.message.strip(),
                requester=SYSTEM,
                details={
                    "reflex": reflex.name,
                    "event": event.header.kind.value,
                },
            )
        )
        self._store.record_run(reflex.id, key, now)
        self._recorder.emit(
            EventKind.REFLEX_FIRED,
            __name__,
            {
                "reflex_id": reflex.id,
                "name": reflex.name,
                "kind": reflex.kind.value,
                "priority": decision.priority.value,
            },
            session=session,
            status=Status.OK,
        )
        return True

    def _emit_silent(self, reflex: Reflex, reason: str, session: str | None) -> None:
        self._recorder.emit(
            EventKind.REFLEX_SILENT,
            __name__,
            {
                "reflex_id": reflex.id,
                "name": reflex.name,
                "kind": reflex.kind.value,
                "reason": reason,
            },
            session=session,
            status=Status.OK,
        )

    async def run(self) -> None:
        """`Feed` dinleyicisinden olayları alır; boşta iken yorumlu refleksleri yürütür."""
        queue: asyncio.Queue[Event] = asyncio.Queue()

        def _on_item(item: object) -> None:
            if isinstance(item, Event):
                queue.put_nowait(item)

        self._feed.add_listener(_on_item)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=self._poll_s)
                except TimeoutError:
                    if not self._is_busy():
                        await self.drain_reasoned_if_idle()
                    continue
                await self.handle_event(event)
        except asyncio.CancelledError:
            if self._job is not None and not self._job.done():
                self._job.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._job
            raise
        finally:
            self._feed.remove_listener(_on_item)
