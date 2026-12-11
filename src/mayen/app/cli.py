"""`mayen` komutunun giriş noktası: `core` bağımlılıkları yoksa açık hatayla çıkar (§14)."""

import sys

EXIT_CONFIG = 78  # sysexits.h EX_CONFIG
_CORE_MODULES = frozenset(
    {"aiohttp", "fastapi", "httpx", "openai", "pipecat", "starlette", "uvicorn", "yaml"}
)


def main(argv: list[str] | None = None) -> int:
    try:
        from mayen.app.main import main as run
    except ModuleNotFoundError as e:
        root = (e.name or "").split(".", 1)[0]
        if root in _CORE_MODULES:
            print(
                f"missing core dependency '{e.name}'; "
                "install with: uv sync --locked --no-dev --extra core",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        raise
    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
