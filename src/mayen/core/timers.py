"""Vadesi gelen zamanlayıcılar ve gecikme toleransı (§12).

Kural tektir, açılışta da çalışırken de: vadesi geçen bir zamanlayıcı toleransı içindeyse bir
kez çalar, aştıysa "kaçırılanlar" özetine girer. Mayen kapalıyken, makine uykudayken ya da
hiçbir cihaz bağlı değilken geçen süre aynı şekilde sayılır; üçü için ayrı bir yol olsaydı
biri unutulurdu.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from mayen.ports.dnd import DndStatus
from mayen.ports.events import Clock, ref
from mayen.ports.timers import Timer, TimerState, TimerStore
from mayen.ports.tools import Caller, Role, Sensitivity
from mayen.ports.triggers import Priority, Trigger, TriggerSource

# Kimse konuşmadan açılan tur (§10.2); yetkisi tetikleyici kaynağına göre config'tedir.
SYSTEM = Caller(Role.SYSTEM, None, has_personal_device=False)

# Modele giden yerel zaman; `time` skill'inin biçimiyle aynı, model ikisini karşılaştırır.
LOCAL_FORMAT = "%Y-%m-%d %H:%M"


@dataclass(frozen=True)
class Due:
    fire: list[Timer]
    missed: list[Timer]


def sort_due(pending: Sequence[Timer], now: datetime) -> Due:
    """Vadesi gelenleri çalacaklar ve kaçırılanlar diye ayırır; vadesi gelmeyen dışarıda."""
    fire: list[Timer] = []
    missed: list[Timer] = []
    for timer in pending:
        if timer.due > now:
            continue
        late = now - timer.due
        (fire if late <= timedelta(seconds=timer.tolerance_s) else missed).append(timer)
    return Due(fire, missed)


def local(moment: datetime) -> str:
    """Makinenin saat dilimiyle: ayrı bir ayar, sistem saatiyle ayrışan ikinci gerçek olurdu."""
    return moment.astimezone().strftime(LOCAL_FORMAT)


class TimerDispatcher:
    """Vadesi gelenleri tetikleyici olarak gönderir ve akıbetlerini depoya yazar.

    Akıbet gönderimden sonra yazılır: gönderilemeyen zamanlayıcı beklemede kalır ve bir
    sonraki bakışta yeniden denenir. Hedef, zamanlayıcının kişisine ve hassasiyetine göre
    seçilir (§12, §7); hedefi olmayan zamanlayıcı beklemede kalır (§12: kuyruklanır) ve
    süresi o arada dolarsa bağlanılınca "kaçırılanlar" özetine girer.
    """

    def __init__(
        self,
        store: TimerStore,
        clock: Clock,
        submit: Callable[[Trigger], Awaitable[None]],
        target: Callable[[str | None, Sensitivity], str | None],
        paused: Callable[[], bool] = lambda: False,
        dnd: Callable[[datetime], DndStatus] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._submit = submit
        self._target = target
        self._paused = paused
        self._dnd = dnd

    async def dispatch(self) -> None:
        if self._paused():
            # Proaktif davranış kapalıysa hatırlatmalar depoda bekler; açılınca §12 işler.
            return
        now = self._clock.now()
        dnd_active = False if self._dnd is None else self._dnd(now).active
        due = sort_due(self._store.pending(), now)
        if dnd_active:
            fire = [t for t in due.fire if t.priority is Priority.URGENT]
            missed = [t for t in due.missed if t.priority is Priority.URGENT]
            for timer in (*due.fire, *due.missed):
                if timer.priority is not Priority.URGENT:
                    self._store.defer(timer.id)
        else:
            deferred = self._store.deferred()
            if deferred:
                await self._emit_grouped(deferred, "deferred", TimerState.FIRED)
            fire, missed = due.fire, due.missed

        for timer in fire:
            session = self._target(timer.person_id, timer.sensitivity)
            if session is None:
                continue
            await self._submit(
                Trigger(
                    session,
                    timer.priority,
                    TriggerSource.TIMER,
                    timer.text,
                    SYSTEM,
                    {"due": local(timer.due)},
                    (ref("timer", timer.id),),
                )
            )
            self._store.close(timer.id, TimerState.FIRED)

        if missed:
            await self._emit_grouped(missed, "missed", TimerState.MISSED)

    async def _emit_grouped(
        self, timers: Sequence[Timer], detail_key: str, close_state: TimerState
    ) -> None:
        """Oturum başına tek bir özet turu gönderir ve verilen durumla kapatır (§12)."""
        by_session: dict[str, list[Timer]] = {}
        for timer in timers:
            session = self._target(timer.person_id, timer.sensitivity)
            if session is not None:
                by_session.setdefault(session, []).append(timer)
        for session, group in by_session.items():
            summary: list[dict[str, Any]] = [
                {"text": t.text, "due": local(t.due)} for t in group
            ]
            priority = max((t.priority for t in group), key=lambda p: p.rank)
            await self._submit(
                Trigger(
                    session,
                    priority,
                    TriggerSource.TIMER,
                    "",
                    SYSTEM,
                    {detail_key: summary},
                    tuple(ref("timer", t.id) for t in group),
                )
            )
            for timer in group:
                self._store.close(timer.id, close_state)
