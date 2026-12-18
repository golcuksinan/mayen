"""İzole kabuk (`bash`) güvenlik çekirdeği (§9.4, §18 madde 23).

Motor (Docker vb.) burada bilinmez; bütün güvenlik sınırları burada kodla zorlanır:
- İzin listesi (`allow_read`): yalnızca izinli köklerin altındaki gerçek yollar kopyalanabilir.
- Sabit sır yasağı: `.ssh`, `.gnupg`, `.env` (`.env.*`) izin listesi ne derse desin reddedilir.
- Symlink kaçışı önlenir: her dosya ve dizin öğesi `realpath` ile çözülüp yeniden denetlenir.
- Gerçek dosyaya asla geri yazılmaz: tüm girdiler geçici `/work/in/` altına kopyalanır.
- Üretilen dosyalar çağrı bitince `/out/` içinden kalıcı `outputs_dir` altına taşınır; sonraki
  çağrılar `outputs_dir`'i yalnızca salt okunur (`/outputs:ro`) görür.
"""

import asyncio
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path

from mayen.ports.sandbox import (
    SandboxError,
    SandboxFailure,
    SandboxLimits,
    SandboxOutput,
    SandboxResult,
    SandboxRunner,
)

# İzin listesi ne derse desin hiçbir zaman kopyalanmayacak dizin ve dosya adları (§18.23).
FORBIDDEN_DIR_NAMES = frozenset({".ssh", ".gnupg"})


def is_forbidden_path(path: Path) -> bool:
    """Yol gizli anahtar dizinlerinden (`.ssh`, `.gnupg`) ya da `.env` dosyalarından biri mi?"""
    for part in path.parts:
        low = part.lower()
        if low in FORBIDDEN_DIR_NAMES:
            return True
    name = path.name.lower()
    return name == ".env" or name.startswith(".env.")


def _under_allowed(resolved: Path, roots: Sequence[Path]) -> bool:
    return any(resolved.is_relative_to(root) for root in roots)


def _check_source(path: Path, roots: Sequence[Path]) -> Path:
    """Tek bir kaynağı çözer; gizli ya da izin dışıysa `SandboxError` yükseltir."""
    if not path.exists() and not path.is_symlink():
        raise SandboxError(SandboxFailure.NOT_FOUND, f"path does not exist: {path}")
    try:
        resolved = path.resolve(strict=True)
    except OSError as e:
        raise SandboxError(SandboxFailure.NOT_FOUND, f"cannot resolve {path}: {e}") from None
    if is_forbidden_path(path) or is_forbidden_path(resolved):
        raise SandboxError(
            SandboxFailure.DENIED,
            f"forbidden secret path cannot be copied: {path.name}",
        )
    if not _under_allowed(resolved, roots):
        raise SandboxError(
            SandboxFailure.DENIED,
            f"path is outside allow_read: {path}",
        )
    return resolved


def _collect_files(
    source: Path,
    roots: Sequence[Path],
    dest_root: Path,
    budget_bytes: int,
    used_bytes: int,
) -> tuple[list[tuple[Path, Path]], int]:
    """Bir dosya ya da dizini kopya planına çevirir; izin, sır ve boyutu denetler."""
    resolved = _check_source(source, roots)
    mode = resolved.stat().st_mode
    if stat.S_ISREG(mode):
        size = resolved.stat().st_size
        used_bytes += size
        if used_bytes > budget_bytes:
            raise SandboxError(
                SandboxFailure.TOO_LARGE, "copied files exceed max_copy_mb limit"
            )
        return [(resolved, dest_root)], used_bytes
    if not stat.S_ISDIR(mode):
        raise SandboxError(SandboxFailure.DENIED, f"unsupported special file: {source.name}")

    plan: list[tuple[Path, Path]] = []
    for root_str, dirnames, filenames in os.walk(resolved, followlinks=False):
        cur = Path(root_str)
        # Yasaklı alt dizinlere hiç girme; ama kullanıcı açıkça istese bile reddet.
        for d in list(dirnames):
            sub = cur / d
            sub_resolved = _check_source(sub, roots)
            if sub.is_symlink() and not stat.S_ISDIR(sub_resolved.stat().st_mode):
                dirnames.remove(d)
        for fname in filenames:
            entry = cur / fname
            entry_resolved = _check_source(entry, roots)
            st = entry_resolved.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            used_bytes += st.st_size
            if used_bytes > budget_bytes:
                raise SandboxError(
                    SandboxFailure.TOO_LARGE, "copied files exceed max_copy_mb limit"
                )
            rel = entry.relative_to(resolved)
            plan.append((entry_resolved, dest_root / rel))
    return plan, used_bytes


def _truncate_pair(stdout: str, stderr: str, limit: int) -> tuple[str, str, bool]:
    """`stdout` + `stderr` toplam uzunluğunu `limit` karakterle sınırlar."""
    if len(stdout) + len(stderr) <= limit:
        return stdout, stderr, False
    # Önce stdout'a öncelik (en çok %75), kalanı stderr'e; ikisi de taşmıyorsa yer paylaşır.
    if not stderr:
        return stdout[:limit], "", True
    if not stdout:
        return "", stderr[:limit], True
    out_cap = max(limit * 3 // 4, limit - len(stderr))
    out_cut = stdout[:out_cap]
    err_cap = max(0, limit - len(out_cut))
    err_cut = stderr[:err_cap]
    return out_cut, err_cut, True


class LocalSandbox:
    """`Sandbox` çekirdek uygulaması: kopyalama, güvenlik denetimi ve çıktı taşıması."""

    def __init__(
        self,
        runner: SandboxRunner,
        outputs_dir: Path,
        allow_read: Sequence[Path] = (),
        limits: SandboxLimits | None = None,
    ) -> None:
        self._runner = runner
        self._outputs_dir = outputs_dir.expanduser().resolve()
        self._allow_read = tuple(p.expanduser().resolve() for p in allow_read)
        self._limits = limits or SandboxLimits()

    @property
    def outputs_dir(self) -> Path:
        return self._outputs_dir

    @property
    def allow_read(self) -> tuple[Path, ...]:
        return self._allow_read

    @property
    def limits(self) -> SandboxLimits:
        return self._limits

    async def run(
        self,
        command: str,
        files: Sequence[str] = (),
        *,
        timeout_s: float | None = None,
    ) -> SandboxResult:
        if not command.strip():
            raise SandboxError(SandboxFailure.DENIED, "command must not be empty")
        eff_timeout = (
            self._limits.timeout_s
            if timeout_s is None
            else min(timeout_s, self._limits.timeout_s)
        )
        self._outputs_dir.mkdir(parents=True, exist_ok=True)
        call_id = uuid.uuid4().hex[:12]

        with tempfile.TemporaryDirectory(prefix="mayen-sbx-") as tmp:
            root = Path(tmp)
            work_dir = root / "work"
            out_dir = root / "out"
            in_dir = work_dir / "in"
            work_dir.mkdir()
            out_dir.mkdir()
            if files:
                in_dir.mkdir()
                await asyncio.to_thread(self._stage_files, files, in_dir)

            execution = await self._runner.execute(
                command,
                work_dir=work_dir,
                out_dir=out_dir,
                outputs_dir=self._outputs_dir,
                timeout_s=eff_timeout,
            )
            outputs = await asyncio.to_thread(self._collect_outputs, out_dir, call_id)

        stdout, stderr, truncated = _truncate_pair(
            execution.stdout, execution.stderr, self._limits.max_output_chars
        )
        return SandboxResult(
            exit_code=execution.exit_code,
            stdout=stdout,
            stderr=stderr,
            outputs=outputs,
            truncated=truncated,
        )

    def _stage_files(self, files: Sequence[str], in_dir: Path) -> None:
        budget = self._limits.max_copy_mb * 1024 * 1024
        used = 0
        used_names: set[str] = set()
        all_copies: list[tuple[Path, Path]] = []
        for raw in files:
            source = Path(raw).expanduser()
            base_name = source.name or "file"
            name = base_name
            idx = 1
            while name in used_names:
                name = f"{idx}_{base_name}"
                idx += 1
            used_names.add(name)
            plan, used = _collect_files(source, self._allow_read, in_dir / name, budget, used)
            all_copies.extend(plan)
        for src, dst in all_copies:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    def _collect_outputs(self, out_dir: Path, call_id: str) -> tuple[SandboxOutput, ...]:
        """`/out` içinde üretilen normal dosyaları kalıcı salt-okunur `outputs_dir`'e taşır."""
        collected: list[SandboxOutput] = []
        dest_base = self._outputs_dir / call_id
        for root_str, _, filenames in os.walk(out_dir, followlinks=False):
            cur = Path(root_str)
            for fname in sorted(filenames):
                entry = cur / fname
                # Konteynerin ürettiği symlink'ler asla host çıktı alanına taşınmaz.
                if entry.is_symlink():
                    continue
                if not stat.S_ISREG(entry.lstat().st_mode):
                    continue
                rel = entry.relative_to(out_dir)
                target = dest_base / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(entry), str(target))
                collected.append(
                    SandboxOutput(
                        path=str(target),
                        sandbox_path=f"/outputs/{call_id}/{rel.as_posix()}",
                    )
                )
        return tuple(collected)
