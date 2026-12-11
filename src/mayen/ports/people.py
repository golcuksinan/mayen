"""Kişi profili portu (§11.1, §10.2): kişiler, rolleri, cihazları ve ses izleri."""

from dataclasses import dataclass
from typing import NewType, Protocol

from mayen.ports.tools import Role

# Taşımanın doğruladığı cihaz kimliği (§10.1); istemcinin beyanı hiçbir zaman buraya girmez.
DeviceId = NewType("DeviceId", str)

# Çekirdeğin kendi makinesine bağlı ses birimleri; hiçbir bağlantıya verilmez. Geliştirme
# istisnası: mimaride bu cihaz ortaktır (önünde kimin olduğunu kanıtlamaz, §10.1). Sahibe
# eşleştirilmesi yalnızca tailnet'ten bağlanan bir kişisel istemci yokken işi kolaylaştırır.
LOCAL_DEVICE = DeviceId("local")


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    role: Role
    language: str  # çıkış dili tercihi (§8.6)
    address_as: str | None  # hitap tercihi; yoksa model kendi seçer
    devices: tuple[DeviceId, ...]  # kişisel cihazları: her cihaz en çok bir kişiye eşleşir
    # Varsayılan konum (şehir): yer söylenmeyen sorguda kullanılır. Konum kişiseldir (§9.1):
    # bağlama girmez, yalnızca onu isteyen tool kişinin kendisi için okur.
    location: str | None = None


class OwnerExistsError(Exception):
    """Sahip zaten tanımlı; ikinci bir sahip atanamaz (§10.2)."""


class DevicePairedError(Exception):
    """Cihaz başka bir kişiye eşleştirilmiş; iki kişinin cihazı kişisel değildir (§10.1)."""


class PersonStore(Protocol):
    def create_owner(
        self, name: str, language: str, address_as: str | None, devices: tuple[DeviceId, ...]
    ) -> Person:
        """Sahibi kurar; sahip varsa `OwnerExistsError`. Yalnızca kurulum komutu çağırır."""
        ...

    def owner(self) -> Person | None: ...

    def get(self, person_id: str) -> Person | None: ...

    def by_device(self, device: DeviceId) -> Person | None:
        """Cihazın eşleştirildiği kişi; eşleşmemişse ortak cihazdır ve `None` döner."""
        ...

    def set_location(self, person_id: str, location: str | None) -> None:
        """Varsayılan konum; `None` siler. Kişi yoksa `KeyError`."""
        ...

    def pair_device(self, person_id: str, device: DeviceId) -> bool:
        """Cihazı kişiye eşler; yeni eklendiyse `True`, zaten bu kişideyse `False`.
        Boş kimlikte `ValueError`, kişi yoksa `KeyError`, başka kişideyse
        `DevicePairedError`."""
        ...

    def unpair_device(self, person_id: str, device: DeviceId) -> bool:
        """Kişinin cihaz eşleştirmesini kaldırır; kaldırıldıysa `True`, bu kişide değilse
        `False`. Kişi yoksa `KeyError`."""
        ...


@dataclass(frozen=True)
class Voiceprint:
    """Bir kişinin ses izi (§10.4). `Person`'da değil: profilin modele giden kısmına hiç girmez
    (§11.1); onu yalnızca konuşmacıyı tanıyan çekirdek okur."""

    person_id: str
    model: str  # izi çıkaran model; başka modelin iziyle karşılaştırılmaz
    vector: tuple[float, ...]


class VoiceprintStore(Protocol):
    def set(self, person_id: str, model: str, vector: tuple[float, ...]) -> None:
        """Kişinin ses izini yazar; varsa eskisinin yerine. Kişi yoksa `KeyError`."""
        ...

    def all(self) -> list[Voiceprint]: ...
