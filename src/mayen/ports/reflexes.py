"""Refleks motoru portları (§12, §7, §10.3): doğrudan ve yorumlu proaktif tepkiler."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from mayen.ports.events import EventKind
from mayen.ports.tools import Sensitivity
from mayen.ports.triggers import Priority


class ReflexKind(StrEnum):
    """Refleksin tepki türü; saklanan sözlüktür (§12, §11.6)."""

    DIRECT = "direct"  # modeli uyandırmadan kodla (ms)
    REASONED = "reasoned"  # boşta modele sorulur; gerek yoksa sessiz kalır (§7)


class ReflexStatus(StrEnum):
    """Refleksin yaşam durumu; `system` rolü `active` oluşturamaz, en fazla `draft` (§12)."""

    ACTIVE = "active"
    DRAFT = "draft"
    DISABLED = "disabled"


class DedupMode(StrEnum):
    """Tekrar engelleme kipi (§12)."""

    COOLDOWN = "cooldown"  # son çalışmadan `cooldown_s` saniye geçmeden tekrar etmez
    DAILY = "daily"  # yerel takvim gününde en çok bir kez


@dataclass(frozen=True)
class ReflexAction:
    """`direct` refleksin çağıracağı tool ve argümanları."""

    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Reflex:
    """Tek bir refleks kuralı (YAML config'ten ya da SQLite deposundan)."""

    id: str
    name: str
    kind: ReflexKind
    status: ReflexStatus
    event_kind: EventKind
    match: Mapping[str, Any] = field(default_factory=dict)
    time_span: str | None = None  # `HH:MM-HH:MM` yerel saat aralığı
    dedup: DedupMode = DedupMode.COOLDOWN
    cooldown_s: float = 60.0
    respect_dnd: bool = True
    priority: Priority = Priority.LOW
    action: ReflexAction | None = None
    prompt: str = ""
    person_id: str | None = None
    sensitivity: Sensitivity = Sensitivity.PERSONAL
    from_config: bool = False


@dataclass(frozen=True)
class NewReflex:
    """Depoya eklenecek yeni refleks (kimliği depo verir)."""

    name: str
    kind: ReflexKind
    status: ReflexStatus
    event_kind: EventKind
    match: Mapping[str, Any] = field(default_factory=dict)
    time_span: str | None = None
    dedup: DedupMode = DedupMode.COOLDOWN
    cooldown_s: float = 60.0
    respect_dnd: bool = True
    priority: Priority = Priority.LOW
    action: ReflexAction | None = None
    prompt: str = ""
    person_id: str | None = None
    sensitivity: Sensitivity = Sensitivity.PERSONAL


@dataclass(frozen=True)
class ReflexContext:
    """`reasoned` refleks değerlendiricisine giden bağlam (§12)."""

    when: str
    reflex_name: str
    prompt: str
    event_kind: str
    event_body: Mapping[str, Any]
    facts: Sequence[str] = ()
    reminders: Sequence[str] = ()


@dataclass(frozen=True)
class ReflexDecision:
    """Modelin yorumlu refleks kararı: konuş ya da sessiz kal (§7)."""

    speak: bool
    message: str = ""
    priority: Priority = Priority.LOW


class ReflexEvaluationError(Exception):
    """Yorumlu refleks değerlendiricisi geçerli bir karar üretemedi."""


class ReflexEvaluator(Protocol):
    """`reasoned` refleks için boşta değerlendirme yapan model adaptörü (§12)."""

    async def evaluate(self, ctx: ReflexContext) -> ReflexDecision: ...


class ReflexStore(Protocol):
    """Refleks kurallarının ve tekrar engelleme kayıtlarının kalıcı deposu (§12)."""

    def add(self, reflex: NewReflex) -> Reflex: ...

    def list(self) -> list[Reflex]: ...

    def get(self, reflex_id: str) -> Reflex | None: ...

    def set_status(self, reflex_id: str, status: ReflexStatus) -> bool: ...

    def delete(self, reflex_id: str) -> bool: ...

    def last_run(self, reflex_id: str, dedup_key: str) -> datetime | None: ...

    def record_run(self, reflex_id: str, dedup_key: str, at: datetime) -> None: ...


class ReflexControl(Protocol):
    """Skill'lerin gördüğü refleks yönetimi; config refleksleri okunur, depo refleksleri
    sahibin onayıyla eklenir/değiştirilir/silinir (§12)."""

    def list_all(self) -> list[Reflex]: ...

    def add(self, reflex: NewReflex) -> Reflex: ...

    def set_status(self, reflex_id: str, status: ReflexStatus) -> bool: ...

    def delete(self, reflex_id: str) -> bool: ...
