"""Bağlam bloğu (§8.3, §8.6, §11.1): turun değişken içeriği, öneğin sonunda.

Blok her model isteğinde yeniden kurulur ve geçmişe yazılmaz; sistem promptu hiç değişmez.
Modele giden metin İngilizcedir; kişinin verisi (ad, hitap) verildiği dilde kalır.
"""

import json
from collections.abc import Callable, Collection, Sequence
from datetime import datetime

from mayen.core.presence import Presence
from mayen.core.profile import speaker
from mayen.ports.devices import Capability
from mayen.ports.events import Clock
from mayen.ports.memory import Fact
from mayen.ports.people import PersonStore
from mayen.ports.tools import Caller, Role

# Dil kuralı metnindeki yer tutucu; kuralın kendisi sahibin prompt dosyasındadır.
LANGUAGE_SLOT = "{language}"

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def when(moment: datetime) -> str:
    """Ay adıyla (§8.3): gün ve ay sayıyla yazılınca model ikisini karıştırabilir.

    Adlar yerel ayardan alınmaz; modele giden metin her makinede İngilizcedir (§8.6).
    """
    local = moment.astimezone()
    month = _MONTHS[local.month - 1]
    return f"{_WEEKDAYS[local.weekday()]}, {local.day} {month} {local.year}, {local:%H:%M}"


def date_only(moment: datetime) -> str:
    """Yalnız tarih, ay adıyla (§8.3, §11.2 olgu tarihi)."""
    local = moment.astimezone()
    return f"{local.day} {_MONTHS[local.month - 1]} {local.year}"


class ContextBlock:
    """Bir oturumun bağlam bloğu: tarih/saat, konuşan kişi, cihazın yetenekleri (§9.7),
    yetkiden geçmiş kalıcı olgular (§11.2) ve en sonda dil kuralı (§8.6)."""

    def __init__(
        self,
        people: PersonStore,
        presence: Presence,
        clock: Clock,
        language_rule: str,
        default_language: str,
        capabilities: Callable[[str], Collection[Capability]] = lambda _: (),
        memories: Callable[[str, Caller], Sequence[Fact]] = lambda _s, _c: (),
    ) -> None:
        self._people = people
        self._presence = presence
        self._clock = clock
        self._rule = language_rule
        self._default = default_language  # tanınmayan kişinin çıkış dili (§8.6)
        # Model bilmeseydi, yapamayacak bir cihazda boşa çağrı yapardı (§9.7).
        self._capabilities = capabilities
        self._memories = memories

    def language(self, session: str, requester: Caller) -> str:
        """Turu isteyen kişinin dili; kimse istemediyse (zamanlayıcı) oturumun cihazının
        kişisi dinleyendir. Tanınmayan kişiye ve ikisi de yoksa config'teki varsayılan: kişisel
        cihazda da başka biri konuşabilir (§8.6)."""
        person_id = requester.person_id
        if person_id is None and requester.role is Role.SYSTEM:
            person_id = self._presence.personal(session)
        person = None if person_id is None else self._people.get(person_id)
        return self._default if person is None else person.language

    def render(self, session: str, requester: Caller) -> str:
        person = None if requester.person_id is None else self._people.get(requester.person_id)
        # Tanınmayan ya da kimse olmayan (system) çağıranın modele giden tek bilgisi rolüdür.
        facts = {"role": requester.role.value} if person is None else speaker(person)
        rule = self._rule.replace(LANGUAGE_SLOT, self.language(session, requester))
        device = {"capabilities": sorted(self._capabilities(session))}
        lines = [
            "[context]",
            f"date/time: {when(self._clock.now())}",
            f"speaker: {json.dumps(facts, ensure_ascii=False)}",
            f"device: {json.dumps(device)}",
        ]
        remembered = self._memories(session, requester)
        if remembered:
            lines.append(
                "remembered facts (may be outdated; use tools for live or current information):"
            )
            for item in remembered:
                lines.append(f"- [{date_only(item.created_at)}, {item.speaker}] {item.text}")
        lines.append(rule.strip())
        return "\n".join(lines)
