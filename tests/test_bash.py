"""İzole kabuk (`bash`, §9.4, §18.23): güvenlik çekirdeği, Docker argv, skill ve config."""

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from mayen.adapters.sandbox.docker import DockerSandboxRunner, build_docker_argv
from mayen.adapters.storage.sqlite import Database
from mayen.app.config import ConfigError, load
from mayen.app.wiring import Core, ToolCtx
from mayen.core.policy import ROLE_TABLE, decide
from mayen.core.sandbox import LocalSandbox, is_forbidden_path
from mayen.ports.sandbox import (
    SandboxError,
    SandboxExecution,
    SandboxFailure,
    SandboxLimits,
    SandboxOutput,
    SandboxResult,
)
from mayen.ports.tools import (
    Caller,
    Effect,
    Role,
    Sensitivity,
    SkillConfig,
    Status,
    TurnFlags,
    Verdict,
)
from mayen.skills import bash as bash_skill


class FakeRunner:
    """Konteyner başlatmadan `LocalSandbox`'ın hazırladığı dizinleri ve akışı sınar."""

    def __init__(self, fn: Callable[[str, Path, Path, Path, float], SandboxExecution]) -> None:
        self._fn = fn
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        command: str,
        *,
        work_dir: Path,
        out_dir: Path,
        outputs_dir: Path,
        timeout_s: float,
    ) -> SandboxExecution:
        self.calls.append(
            {
                "command": command,
                "work_dir": work_dir,
                "out_dir": out_dir,
                "outputs_dir": outputs_dir,
                "timeout_s": timeout_s,
            }
        )
        return self._fn(command, work_dir, out_dir, outputs_dir, timeout_s)


# --- güvenlik çekirdeği (core/sandbox.py) ----------------------------------


def test_forbidden_paths() -> None:
    assert is_forbidden_path(Path("/home/u/.ssh/id_ed25519"))
    assert is_forbidden_path(Path("/home/u/.gnupg/private-keys-v1.d"))
    assert is_forbidden_path(Path("/proj/.env"))
    assert is_forbidden_path(Path("/proj/.env.production"))
    assert not is_forbidden_path(Path("/proj/env_example.txt"))
    assert not is_forbidden_path(Path("/proj/notes.md"))


async def test_copy_on_write_and_outputs(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    src_file = allowed / "data.txt"
    src_file.write_text("original-content", encoding="utf-8")
    outputs_dir = tmp_path / "outputs"

    def fake_exec(
        cmd: str, work: Path, out: Path, outputs: Path, timeout_s: float
    ) -> SandboxExecution:
        copied = work / "in" / "data.txt"
        assert copied.read_text(encoding="utf-8") == "original-content"
        # Konteyner kopyayı bozsa bile host dosyası değişmemeli.
        copied.write_text("mutated-inside-sandbox", encoding="utf-8")
        (out / "report.txt").write_text("result-42", encoding="utf-8")
        # Konteynerin ürettiği symlink host çıktı alanına taşınmamalı.
        (out / "evil_link").symlink_to("/etc/passwd")
        return SandboxExecution(exit_code=0, stdout="42\n", stderr="")

    sandbox = LocalSandbox(FakeRunner(fake_exec), outputs_dir, allow_read=[allowed])
    res = await sandbox.run("cat /work/in/data.txt", files=[str(src_file)])

    assert res.exit_code == 0
    assert res.stdout == "42\n"
    assert src_file.read_text(encoding="utf-8") == "original-content"
    assert len(res.outputs) == 1
    out = res.outputs[0]
    assert Path(out.path).read_text(encoding="utf-8") == "result-42"
    assert out.sandbox_path.startswith("/outputs/")
    assert out.sandbox_path.endswith("/report.txt")
    # Symlink taşınmadı.
    assert not (Path(out.path).parent / "evil_link").exists()


async def test_allow_read_empty_denies_all_files(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("hi", encoding="utf-8")
    runner = FakeRunner(lambda *_: SandboxExecution(0, "", ""))
    sandbox = LocalSandbox(runner, tmp_path / "out", allow_read=[])

    with pytest.raises(SandboxError) as exc:
        await sandbox.run("cat /work/in/a.txt", files=[str(f)])
    assert exc.value.failure is SandboxFailure.DENIED
    assert runner.calls == []


async def test_outside_allow_read_denied(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    secret = outside / "private.txt"
    secret.write_text("nope", encoding="utf-8")

    sandbox = LocalSandbox(
        FakeRunner(lambda *_: SandboxExecution(0, "", "")),
        tmp_path / "out",
        allow_read=[allowed],
    )
    with pytest.raises(SandboxError) as exc:
        await sandbox.run("ls", files=[str(secret)])
    assert exc.value.failure is SandboxFailure.DENIED


async def test_forbidden_secrets_denied_even_inside_allow_read(tmp_path: Path) -> None:
    ssh_dir = tmp_path / ".ssh"
    gnupg_dir = tmp_path / ".gnupg"
    ssh_dir.mkdir()
    gnupg_dir.mkdir()
    key = ssh_dir / "id_ed25519"
    key.write_text("PRIVATE", encoding="utf-8")
    gpg = gnupg_dir / "trustdb.gpg"
    gpg.write_text("GPG", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=123", encoding="utf-8")
    env_local = tmp_path / ".env.local"
    env_local.write_text("SECRET=456", encoding="utf-8")

    sandbox = LocalSandbox(
        FakeRunner(lambda *_: SandboxExecution(0, "", "")),
        tmp_path / "outputs",
        allow_read=[tmp_path],
    )
    for bad in (key, gpg, env_file, env_local, tmp_path):
        with pytest.raises(SandboxError) as exc:
            await sandbox.run("ls", files=[str(bad)])
        assert exc.value.failure is SandboxFailure.DENIED


async def test_symlink_escape_denied(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    target = outside / "secret.txt"
    target.write_text("hidden", encoding="utf-8")
    link = allowed / "escape.txt"
    link.symlink_to(target)

    sandbox = LocalSandbox(
        FakeRunner(lambda *_: SandboxExecution(0, "", "")),
        tmp_path / "outputs",
        allow_read=[allowed],
    )
    with pytest.raises(SandboxError) as exc:
        await sandbox.run("cat /work/in/escape.txt", files=[str(link)])
    assert exc.value.failure is SandboxFailure.DENIED


async def test_copy_size_limit(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    big = allowed / "big.bin"
    big.write_bytes(b"x" * (2 * 1024 * 1024))
    sandbox = LocalSandbox(
        FakeRunner(lambda *_: SandboxExecution(0, "", "")),
        tmp_path / "outputs",
        allow_read=[allowed],
        limits=SandboxLimits(max_copy_mb=1),
    )
    with pytest.raises(SandboxError) as exc:
        await sandbox.run("ls", files=[str(big)])
    assert exc.value.failure is SandboxFailure.TOO_LARGE


async def test_output_truncation(tmp_path: Path) -> None:
    sandbox = LocalSandbox(
        FakeRunner(lambda *_: SandboxExecution(0, "a" * 500, "b" * 500)),
        tmp_path / "outputs",
        limits=SandboxLimits(max_output_chars=300),
    )
    res = await sandbox.run("echo long")
    assert res.truncated is True
    assert len(res.stdout) + len(res.stderr) == 300


# --- Docker argv (adapters/sandbox/docker.py) ------------------------------


def test_docker_argv_enforces_all_isolation_flags(tmp_path: Path) -> None:
    argv = build_docker_argv(
        "mayen-sandbox",
        "python3 -c 'print(2+2)'",
        container_name="mayen-sbx-abc",
        work_dir=tmp_path / "work",
        out_dir=tmp_path / "out",
        outputs_dir=tmp_path / "outputs",
        limits=SandboxLimits(memory_mb=256, cpus=1.5, pids_limit=32),
        user="1000:1000",
    )
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert argv[argv.index("--user") + 1] == "1000:1000"
    assert "--memory=256m" in argv
    assert "--cpus=1.5" in argv
    assert "--pids-limit=32" in argv
    assert f"{tmp_path / 'outputs'}:/outputs:ro" in argv
    assert "OUTPUT_DIR=/out" in argv
    assert argv[-3:] == ["bash", "-c", "python3 -c 'print(2+2)'"]


async def test_docker_runner_handles_missing_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def missing(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        raise FileNotFoundError("docker")

    monkeypatch.setattr("asyncio.create_subprocess_exec", missing)
    runner = DockerSandboxRunner("mayen-sandbox")
    with pytest.raises(SandboxError) as exc:
        await runner.execute(
            "echo hi",
            work_dir=tmp_path,
            out_dir=tmp_path,
            outputs_dir=tmp_path,
            timeout_s=5.0,
        )
    assert exc.value.failure is SandboxFailure.UNAVAILABLE


# --- bash skill ve politika ------------------------------------------------


class _StubSandbox:
    def __init__(self, result: SandboxResult | Exception) -> None:
        self._result = result
        self.seen: list[tuple[str, tuple[str, ...]]] = []

    async def run(
        self, command: str, files: Sequence[str] = (), *, timeout_s: float | None = None
    ) -> SandboxResult:
        self.seen.append((command, tuple(files)))
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _fake_ctx(sandbox: Any) -> Any:  # noqa: ANN401
    class _Ctx:
        pass

    ctx = _Ctx()
    ctx.sandbox = sandbox  # type: ignore[attr-defined]
    return ctx


def test_bash_skill_omitted_when_unconfigured() -> None:
    assert bash_skill.spec(SkillConfig()) is None


def test_bash_skill_policy_and_metadata() -> None:
    sp = bash_skill.spec(SkillConfig(bash=True, bash_allow_read=("/data/in",)))
    assert sp is not None
    assert sp.name == "bash"
    assert sp.effect is Effect.WRITE
    assert sp.sensitivity is Sensitivity.PERSONAL
    assert sp.sends_outside is False
    assert "/data/in" in sp.description

    owner = Caller(Role.OWNER, "1", has_personal_device=True)
    guest = Caller(Role.ACQUAINTANCE, "2", has_personal_device=False)
    unknown = Caller(Role.UNKNOWN, None, has_personal_device=False)
    assert decide(sp, owner, ROLE_TABLE, TurnFlags()).verdict is Verdict.ALLOW
    assert decide(sp, guest, ROLE_TABLE, TurnFlags()).verdict is Verdict.DENY
    assert decide(sp, unknown, ROLE_TABLE, TurnFlags()).verdict is Verdict.DENY


async def test_bash_skill_results_and_errors() -> None:
    sp = bash_skill.spec(SkillConfig(bash=True))
    assert sp is not None
    args = sp.args(command="echo ok")

    ok_sbx = _StubSandbox(
        SandboxResult(
            0, "ok\n", "", outputs=(SandboxOutput("/h/out/a.txt", "/outputs/1/a.txt"),)
        )
    )
    r_ok = await sp.run(args, _fake_ctx(ok_sbx))
    assert r_ok.status is Status.OK
    assert r_ok.data["stdout"] == "ok\n"
    assert r_ok.data["outputs"] == [
        {"path": "/h/out/a.txt", "sandbox_path": "/outputs/1/a.txt"}
    ]

    fail_sbx = _StubSandbox(SandboxResult(2, "", "syntax error"))
    r_fail = await sp.run(args, _fake_ctx(fail_sbx))
    assert r_fail.status is Status.ERROR
    assert r_fail.data["exit_code"] == 2
    assert r_fail.data["stderr"] == "syntax error"

    denied_sbx = _StubSandbox(SandboxError(SandboxFailure.DENIED, "forbidden"))
    assert (await sp.run(args, _fake_ctx(denied_sbx))).status is Status.DENIED

    timeout_sbx = _StubSandbox(SandboxError(SandboxFailure.TIMEOUT, "slow"))
    assert (await sp.run(args, _fake_ctx(timeout_sbx))).status is Status.TIMEOUT


# --- config ve wiring ------------------------------------------------------


def _write_cfg(tmp_path: Path, extra: dict[str, Any] | None = None) -> Path:
    (tmp_path / "system.txt").write_text("You are Mayen.", encoding="utf-8")
    (tmp_path / "language.txt").write_text("Speak {language}.", encoding="utf-8")
    data: dict[str, Any] = {
        "storage": {"path": "mayen.db"},
        "prompts": {"system": "system.txt", "language": "language.txt"},
        "default_language": "English",
        "triggers": {
            "voice_priority": "normal",
            "text_priority": "normal",
            "max_running": 1,
            "settle_s": 0.5,
            "response_timeout_s": 10,
            "fates": {
                "voice": "cancel",
                "text": "restart",
                "timer": "restart",
                "event": "restart",
            },
        },
        "confirmation": {"timeout_s": 10},
        "loop": {"max_steps": 3, "max_corrections": 1},
        "channel": {"hosts": ["127.0.0.1"], "port": 8765},
        "system_role": {"timer": {}},
        "models": {
            "m": {
                "base_url": "http://127.0.0.1:8080/v1",
                "model": "test",
                "context_tokens": 4096,
                "roles": {"talker": {"thinking": False}, "reasoner": {"thinking": False}},
            }
        },
    }
    if extra:
        data.update(extra)
    p = tmp_path / "mayen.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_config_and_core_wire_bash_when_configured(tmp_path: Path) -> None:
    cfg_no_bash = load(_write_cfg(tmp_path), {"MAYEN_MODEL": "m"})
    assert cfg_no_bash.bash is None
    db1 = Database(tmp_path / "no.db")
    try:
        core1 = Core(cfg_no_bash, db1)
        assert "bash" not in {s.name for s in core1.registry.specs()}
    finally:
        db1.close()

    in_dir = tmp_path / "in"
    in_dir.mkdir()
    cfg_bash = load(
        _write_cfg(
            tmp_path,
            {
                "bash": {
                    "image": "mayen-sandbox",
                    "outputs_dir": "outputs",
                    "allow_read": [str(in_dir)],
                    "timeout_s": 15,
                }
            },
        ),
        {"MAYEN_MODEL": "m"},
    )
    assert cfg_bash.bash is not None
    assert cfg_bash.bash.image == "mayen-sandbox"
    assert cfg_bash.bash.limits.timeout_s == 15.0
    db2 = Database(tmp_path / "yes.db")
    try:
        core2 = Core(cfg_bash, db2)
        assert "bash" in {s.name for s in core2.registry.specs()}
        assert core2.sandbox is not None
        assert hasattr(ToolCtx, "sandbox")
    finally:
        db2.close()


def test_config_rejects_forbidden_secret_in_allow_read(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        {
            "bash": {
                "image": "mayen-sandbox",
                "outputs_dir": "outputs",
                "allow_read": ["~/.ssh"],
            }
        },
    )
    with pytest.raises(ConfigError, match="forbidden secret path"):
        load(cfg_path, {"MAYEN_MODEL": "m"})
