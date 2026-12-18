"""İzole kabuk skill'i (`bash`, §9.4): copy-on-write, ağsız, rootsuz konteynerde çalışır.

Config'te `bash:` bölümü yoksa kataloğa girmez (§9.1). Gerçek dosya sistemi asla değişmez;
yalnızca izin listesindeki yollardan kopya alınabilir, üretilen dosyalar `$OUTPUT_DIR`'dan
kalıcı salt-okunur çıktı alanına taşınır ve modele yalnızca yolları döner.
"""

from typing import Any

from pydantic import BaseModel, Field

from mayen.ports.sandbox import SandboxError, SandboxFailure
from mayen.ports.tools import (
    Effect,
    Sensitivity,
    SkillConfig,
    Status,
    ToolContext,
    ToolResult,
    ToolSpec,
)


class Args(BaseModel):
    command: str = Field(
        min_length=1,
        description=(
            "Shell command to run in the isolated container. Print any result to stdout "
            "(commands that print nothing return empty output). Write files to keep into "
            "$OUTPUT_DIR; previous outputs are readable under /outputs."
        ),
    )
    files: list[str] = Field(
        default_factory=list,
        description=(
            "Host file or directory paths (inside allow_read) to copy into "
            "/work/in/<basename> before running. Required whenever reading any host file, "
            "because the container cannot see host paths directly."
        ),
    )


_FAILURE_STATUS = {
    SandboxFailure.DENIED: Status.DENIED,
    SandboxFailure.TIMEOUT: Status.TIMEOUT,
}


def spec(config: SkillConfig) -> ToolSpec[Any] | None:
    if not config.bash:
        return None
    if config.bash_allow_read:
        roots = ", ".join(config.bash_allow_read)
        file_note = (
            f" Host paths allowed for `files`: {roots}. The container cannot access host "
            "paths directly: always pass host paths in `files` and read them from "
            "/work/in/<basename> inside `command`."
        )
    else:
        file_note = (
            " No host paths are configured for copying; run calculations and scripts "
            "without files."
        )

    async def run(args: Args, ctx: ToolContext) -> ToolResult:
        assert ctx.sandbox is not None  # yapılandırılmamışsa skill kataloğa girmez
        try:
            res = await ctx.sandbox.run(args.command, args.files)
        except SandboxError as e:
            status = _FAILURE_STATUS.get(e.failure, Status.ERROR)
            return ToolResult(status, {"failure": e.failure.value}, error=str(e))
        data: dict[str, Any] = {
            "exit_code": res.exit_code,
            "stdout": res.stdout,
            "stderr": res.stderr,
        }
        if res.outputs:
            data["outputs"] = [
                {"path": o.path, "sandbox_path": o.sandbox_path} for o in res.outputs
            ]
        if res.truncated:
            data["truncated"] = True
        if res.exit_code != 0:
            return ToolResult(
                Status.ERROR, data, error=f"command exited with code {res.exit_code}"
            )
        return ToolResult(Status.OK, data)

    return ToolSpec(
        name="bash",
        description=(
            "Runs a shell command inside an isolated, offline, non-root container for "
            "calculations, scripting, data processing, or file conversion that no dedicated "
            "tool covers. Print results to stdout (silent commands return empty output). No "
            "network access and no host writes; files written to $OUTPUT_DIR are saved and "
            "returned as paths." + file_note
        ),
        args=Args,
        effect=Effect.WRITE,
        sensitivity=Sensitivity.PERSONAL,
        sends_outside=False,
        # Konteynerin kendi zaman aşımı ve temizliği tamamlansın diye dış tavan biraz geniş.
        timeout_s=config.bash_timeout_s + 5.0,
        run=run,
    )
