"""Acil durdurma ve proaktif davranış portu (§10.7)."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from mayen.ports.triggers import TurnId


class StopScope(StrEnum):
    """Acil durdurmanın kapsamı (§10.7): neyin kesildiği."""

    ALL = "all"
    TURN = "turn"
    NONE = "none"


@dataclass(frozen=True)
class StopResult:
    """Acil durdurmanın sonucu: kesilen kapsam, turlar ve proaktifin durup durmadığı."""

    scope: StopScope
    stopped_turns: tuple[TurnId, ...]
    proactive_paused: bool


class ProactiveStore(Protocol):
    """Proaktif davranışın kapalı kalma durumu (§10.7: sahip elle açana kadar kapalı)."""

    def is_paused(self) -> bool: ...

    def set_paused(self, paused: bool) -> None: ...


class ProactivePause(Protocol):
    """Skill'e verilen tek yönlü duraklatma arayüzü: model yalnızca durdurabilir (§10.7)."""

    def pause(self) -> bool: ...
