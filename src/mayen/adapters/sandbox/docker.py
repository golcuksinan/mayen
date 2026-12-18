"""Docker tabanlı izole kabuk çalıştırıcısı (§9.4).

Tüm kısıtlar konteyner düzeyinde zorlanır:
- Ağ kapalı (`--network=none`)
- Kök dosya sistemi salt okunur (`--read-only`)
- Tüm Linux yetenekleri düşürülür (`--cap-drop=ALL`, `--security-opt=no-new-privileges`)
- Root yoktur (`--user <non-root>`)
- RAM, CPU ve süreç sayısı (`--pids-limit`) sınırlıdır
- Önceki çıktılar yalnızca salt okunurdur (`/outputs:ro`)
- Host tarafında kabuk (`shell=True`) asla kullanılmaz: argv dizisi.
"""

import asyncio
import contextlib
import os
import uuid
from pathlib import Path

from mayen.ports.sandbox import (
    SandboxError,
    SandboxExecution,
    SandboxFailure,
    SandboxLimits,
)


def _container_user() -> str:
    """Host kullanıcısı non-root ise onun UID:GID'si (geçici dizin izinleri ve temizlik temiz
    kalır); root ise `nobody` (`65534:65534`). Konteyner içinde asla root çalışmaz (§9.4)."""
    uid, gid = os.getuid(), os.getgid()
    return "65534:65534" if uid == 0 else f"{uid}:{gid}"


def build_docker_argv(
    image: str,
    command: str,
    *,
    container_name: str,
    work_dir: Path,
    out_dir: Path,
    outputs_dir: Path,
    limits: SandboxLimits,
    user: str | None = None,
) -> list[str]:
    """Docker çalıştırma komutunu düz `argv` dizisi olarak kurar (§9.4 son paragraf)."""
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        user or _container_user(),
        f"--memory={limits.memory_mb}m",
        f"--cpus={limits.cpus}",
        f"--pids-limit={limits.pids_limit}",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "-v",
        f"{work_dir}:/work:rw",
        "-v",
        f"{out_dir}:/out:rw",
        "-v",
        f"{outputs_dir}:/outputs:ro",
        "-w",
        "/work",
        "-e",
        "OUTPUT_DIR=/out",
        "-e",
        "HOME=/work",
        image,
        "bash",
        "-c",
        command,
    ]


class DockerSandboxRunner:
    def __init__(self, image: str, limits: SandboxLimits | None = None) -> None:
        self._image = image
        self._limits = limits or SandboxLimits()

    async def execute(
        self,
        command: str,
        *,
        work_dir: Path,
        out_dir: Path,
        outputs_dir: Path,
        timeout_s: float,
    ) -> SandboxExecution:
        name = f"mayen-sbx-{uuid.uuid4().hex[:12]}"
        argv = build_docker_argv(
            self._image,
            command,
            container_name=name,
            work_dir=work_dir,
            out_dir=out_dir,
            outputs_dir=outputs_dir,
            limits=self._limits,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            raise SandboxError(
                SandboxFailure.UNAVAILABLE, "docker CLI is not installed"
            ) from None
        except OSError as e:
            raise SandboxError(
                SandboxFailure.UNAVAILABLE, f"cannot start docker: {e}"
            ) from None

        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            await self._force_stop(proc, name)
            raise SandboxError(
                SandboxFailure.TIMEOUT, f"command timed out after {timeout_s:.0f}s"
            ) from None
        except asyncio.CancelledError:
            await self._force_stop(proc, name)
            raise

        stdout = raw_out.decode("utf-8", errors="replace")
        stderr = raw_err.decode("utf-8", errors="replace")
        code = proc.returncode if proc.returncode is not None else -1
        # 125: Docker CLI'ın kendi motor/imaj/daemon hata çıkış kodu.
        if code == 125:
            detail = stderr.strip().splitlines()[-1] if stderr.strip() else "docker run failed"
            raise SandboxError(SandboxFailure.UNAVAILABLE, detail)
        return SandboxExecution(exit_code=code, stdout=stdout, stderr=stderr)

    @staticmethod
    async def _force_stop(proc: asyncio.subprocess.Process, container_name: str) -> None:
        if proc.returncode is None:
            proc.kill()
        with contextlib.suppress(OSError, TimeoutError):
            killer = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "-f",
                container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
