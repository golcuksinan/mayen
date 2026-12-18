"""İzole kabuk (`bash`) portu (§9.4): sözleşme veri tipleri ve çalıştırıcı arayüzü.

`core/sandbox.py` tüm güvenlik kurallarını (izin listesi, sabit sır yasağı, kopyalama, çıktı
alanına taşıma) motor bağımsız uygular; `adapters/sandbox/` yalnızca yalıtılmış komutu koşar.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class SandboxFailure(StrEnum):
    DENIED = "denied"
    NOT_FOUND = "not_found"
    TOO_LARGE = "too_large"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"


class SandboxError(Exception):
    def __init__(self, failure: SandboxFailure, message: str) -> None:
        super().__init__(message)
        self.failure = failure


@dataclass(frozen=True)
class SandboxLimits:
    """İzole alan kaynak ve çıktı sınırları (§9.4)."""

    timeout_s: float = 30.0
    memory_mb: int = 512
    cpus: float = 2.0
    pids_limit: int = 64
    max_output_chars: int = 8_000
    max_copy_mb: int = 100


@dataclass(frozen=True)
class SandboxOutput:
    """Kalıcı salt-okunur çıktı alanına taşınmış tek bir üretilen dosya (§9.4)."""

    path: str  # host'taki kalıcı çıktı yolu (diğer tool'lar için)
    sandbox_path: str  # izole alanın sonraki çağrılarında gördüğü salt-okunur yol (/outputs/)


@dataclass(frozen=True)
class SandboxExecution:
    """Motor adaptörünün döndürdüğü ham süreç sonucu."""

    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SandboxResult:
    """`bash` skill'inin modele ve olay kaydına döneceği temiz sonuç."""

    exit_code: int
    stdout: str
    stderr: str
    outputs: tuple[SandboxOutput, ...] = ()
    truncated: bool = False


class SandboxRunner(Protocol):
    """İzole konteyneri başlatan motor adaptörü (ör. Docker)."""

    async def execute(
        self,
        command: str,
        *,
        work_dir: Path,
        out_dir: Path,
        outputs_dir: Path,
        timeout_s: float,
    ) -> SandboxExecution: ...


class Sandbox(Protocol):
    """`bash` skill'inin gördüğü tek arayüz (§4, §9.4)."""

    async def run(
        self,
        command: str,
        files: Sequence[str] = (),
        *,
        timeout_s: float | None = None,
    ) -> SandboxResult: ...
