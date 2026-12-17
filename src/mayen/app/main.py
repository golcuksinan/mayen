"""Giriş noktası: config'i okur, depoları açar, çekirdeği kurar.

Kalıcı bir yapılandırma hatası ayrı bir çıkış koduyla biter (§14): servis yöneticisi onu
yeniden başlatma döngüsüne sokmaz. Alt komutlar:

- `check` (varsayılan): açılışı doğrular ve çıkar.
- `setup`: sahibi kurar (§10.2). Makinenin başında çalıştırılır; sahip varsa reddeder.
  `--voice` verilirse sahibin ses izi de yazılır (konuşmacı servisi açık olmalı).
- `voice`: kurulmuş sahibin ses izini dosyalardan yazar; eskisinin yerine. `setup` gibi
  makinenin başında çalışır; iz sesle verilemez (§10.2).
- `profile`: sahibin profilinde varsayılan konumu yazar ya da siler (§11.1); yer söylenmeyen
  sorgu (hava durumu) onu kullanır. Makinenin başında çalışır.
- `device`: sahibin kişisel cihaz eşleştirmelerini listeler, ekler ya da kaldırır (§10.1).
  Kimlik istemcinin beyanı değil Tailscale `StableID`'sidir; makinenin başında çalışır.
- `serve`: yazılı ve sesli kanalı (§7, §13) ve hatırlatmaları çalıştırır. Sesli kanal,
  config'te STT ve TTS servisleri varsa açılır.
- `replay`: kayıttaki turları listeler; bir tur verilirse onu bugünkü prompt ve modelle
  yeniden oynatır (§14). Veritabanının tek sahibi olduğundan `serve` açıkken çalışmaz.
"""

import argparse
import asyncio
import json
import logging
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import uvicorn
import yaml

from mayen.adapters.channel.tailscale import TailscaleIdentity
from mayen.adapters.storage.sqlite import (
    Database,
    SqlitePersonStore,
    SqliteProactiveStore,
    SqliteVoiceprintStore,
    StorageError,
)
from mayen.app.config import (
    Config,
    ConfigError,
    channel_url,
    load,
    speaker_url,
    storage_path,
    with_dotenv,
)
from mayen.app.server import LoopbackIsLocal, core_app
from mayen.app.voice import VoiceError, voiceprint
from mayen.app.wiring import Core, SkillLoadError, replayer
from mayen.ports.people import DeviceId, DevicePairedError, OwnerExistsError
from mayen.replay.run import render

CONFIG_ENV = "MAYEN_CONFIG"
EXIT_CONFIG = 78  # sysexits.h EX_CONFIG
EXIT_REFUSED = 1

log = logging.getLogger("mayen")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mayen")
    parser.add_argument("--config", type=Path, default=os.environ.get(CONFIG_ENV))
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("check", help="validate the configuration and exit")
    setup = commands.add_parser("setup", help="set up the owner (once, on this machine)")
    setup.add_argument("--name", required=True)
    setup.add_argument("--language", required=True, help="output language, e.g. English")
    setup.add_argument("--address-as", help="how the assistant addresses the owner")
    setup.add_argument(
        "--device",
        action="append",
        default=[],
        # `local` geliştirme istisnasıdır: mimaride bu makinenin ses birimleri ortaktır.
        help="personal device: a Tailscale node StableID, or 'local' (development only)",
    )
    setup.add_argument(
        "--voice", nargs="+", type=Path, default=[], help="the owner's voice samples (WAV)"
    )
    voice = commands.add_parser(
        "voice", help="replace the owner's voiceprint (on this machine)"
    )
    voice.add_argument("samples", nargs="+", type=Path, help="voice samples (WAV)")
    profile = commands.add_parser(
        "profile", help="change the owner's profile (on this machine)"
    )
    where = profile.add_mutually_exclusive_group(required=True)
    where.add_argument("--location", help="default location, e.g. a city")
    where.add_argument("--clear-location", action="store_true", help="remove it")
    device = commands.add_parser(
        "device", help="manage the owner's personal devices (on this machine)"
    )
    device_actions = device.add_subparsers(dest="device_action", required=True)
    device_actions.add_parser("list", help="list the owner's paired devices")
    device_add = device_actions.add_parser("add", help="pair a device with the owner")
    device_add.add_argument(
        "device_id",
        # `local` geliştirme istisnasıdır (§10.1); gerçek cihazlar Tailscale StableID'sidir.
        help="Tailscale node StableID (or 'local' for development)",
    )
    device_remove = device_actions.add_parser("remove", help="unpair a device from the owner")
    device_remove.add_argument("device_id", help="device id to remove")
    commands.add_parser("serve", help="run the text and voice channels and reminders")
    replay = commands.add_parser("replay", help="list recorded turns, or replay one")
    replay.add_argument("turn", nargs="?", help="turn id or a unique prefix of it")
    replay.add_argument(
        "--mocks", type=Path, help="YAML: tool name -> the result the model sees"
    )
    stop = commands.add_parser("stop", help="emergency stop turns and/or proactive actions")
    stop.add_argument("--url", help="core HTTP URL (default: from config)")
    stop.add_argument("--session", help="limit stop to one session id")
    proactive = commands.add_parser(
        "proactive", help="inspect or resume proactive behavior (on this machine)"
    )
    proactive_actions = proactive.add_subparsers(dest="proactive_action", required=True)
    p_status = proactive_actions.add_parser("status", help="show whether proactive is paused")
    p_status.add_argument("--url", help="core HTTP URL (default: from config)")
    p_resume = proactive_actions.add_parser("resume", help="resume proactive behavior")
    p_resume.add_argument("--url", help="core HTTP URL (default: from config)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    if args.config is None:
        log.error("no config: pass --config or set %s", CONFIG_ENV)
        return EXIT_CONFIG
    try:
        if args.command == "setup":
            return _setup(args.config, args)
        if args.command == "voice":
            return _voice(args.config, args.samples)
        if args.command == "profile":
            return _profile(args.config, None if args.clear_location else args.location)
        if args.command == "device":
            return _device(args.config, args)
        if args.command == "stop":
            return _stop(args.config, args.url, args.session)
        if args.command == "proactive":
            return _proactive(args.config, args.url, args.proactive_action)
        config = load(args.config, with_dotenv(args.config, os.environ))
        config.storage_path.parent.mkdir(parents=True, exist_ok=True)
        with Database(config.storage_path) as db:
            core = Core(config, db)
            log.info(
                "ready: model=%s skills=%s",
                config.models.active,
                ",".join(s.name for s in core.registry.specs()),
            )
            if args.command == "serve":
                asyncio.run(_serve(core, config))
            elif args.command == "replay":
                return asyncio.run(_replay(core, db, args))
    except (ConfigError, StorageError, SkillLoadError) as e:
        log.error("configuration error: %s", e)
        return EXIT_CONFIG
    except VoiceError as e:
        log.error("voice refused: %s", e)
        return EXIT_REFUSED
    return 0


def _setup(path: Path, args: argparse.Namespace) -> int:
    # Model gerekmez: sahibi kurmak için yalnızca veritabanı açılır. İz önce çıkarılır: servis
    # hata verirse izsiz bir sahip kalmaz.
    owner_voice = None if not args.voice else voiceprint(speaker_url(path), args.voice)
    db_path = storage_path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with Database(db_path) as db:
        try:
            owner = SqlitePersonStore(db).create_owner(
                args.name, args.language, args.address_as, tuple(map(DeviceId, args.device))
            )
        except (OwnerExistsError, DevicePairedError) as e:
            log.error("setup refused: %s", e)
            return EXIT_REFUSED
        if owner_voice is not None:
            SqliteVoiceprintStore(db).set(owner.id, owner_voice.model, owner_voice.vector)
    log.info(
        "owner set up: id=%s devices=%s voice=%s",
        owner.id,
        ",".join(owner.devices) or "-",
        "-" if owner_voice is None else f"{len(args.voice)} samples, {owner_voice.model}",
    )
    return 0


def _voice(path: Path, samples: list[Path]) -> int:
    owner_voice = voiceprint(speaker_url(path), samples)
    with Database(storage_path(path)) as db:
        owner = SqlitePersonStore(db).owner()
        if owner is None:
            log.error("voice refused: no owner; run setup first")
            return EXIT_REFUSED
        SqliteVoiceprintStore(db).set(owner.id, owner_voice.model, owner_voice.vector)
    log.info("owner voiceprint set: %d samples, %s", len(samples), owner_voice.model)
    return 0


def _profile(path: Path, location: str | None) -> int:
    db_path = storage_path(path)
    if not db_path.exists():
        log.error("profile refused: no owner; run setup first")
        return EXIT_REFUSED
    with Database(db_path) as db:
        people = SqlitePersonStore(db)
        owner = people.owner()
        if owner is None:
            log.error("profile refused: no owner; run setup first")
            return EXIT_REFUSED
        people.set_location(owner.id, location)
    log.info("owner's default location %s", "removed" if location is None else "set")
    return 0


def _device(path: Path, args: argparse.Namespace) -> int:
    db_path = storage_path(path)
    if not db_path.exists():
        log.error("device refused: no owner; run setup first")
        return EXIT_REFUSED
    with Database(db_path) as db:
        people = SqlitePersonStore(db)
        owner = people.owner()
        if owner is None:
            log.error("device refused: no owner; run setup first")
            return EXIT_REFUSED
        if args.device_action == "list":
            for item in owner.devices:
                print(item)
            return 0
        device = DeviceId(args.device_id)
        if args.device_action == "add":
            try:
                added = people.pair_device(owner.id, device)
            except (DevicePairedError, ValueError) as e:
                log.error("device refused: %s", e)
                return EXIT_REFUSED
            log.info("device %s: %s", "paired" if added else "already paired", device)
            return 0
        if not people.unpair_device(owner.id, device):
            log.error("device refused: not paired to the owner: %s", device)
            return EXIT_REFUSED
        log.info("device unpaired: %s", device)
        return 0


def _http_json(method: str, url: str) -> dict[str, object]:
    request = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    with urllib.request.urlopen(request, timeout=5) as response:
        data: dict[str, object] = json.loads(response.read().decode("utf-8"))
        return data


def _stop(path: Path, url: str | None, session: str | None) -> int:
    base = (url or channel_url(path)).rstrip("/")
    query = "" if session is None else f"?session={urllib.parse.quote(session)}"
    try:
        result = _http_json("POST", f"{base}/stop{query}")
        print(json.dumps(result))
        return 0
    except urllib.error.HTTPError as e:
        log.error("stop refused (%s)", e.code)
        return EXIT_REFUSED
    except (urllib.error.URLError, OSError):
        db_path = storage_path(path)
        if not db_path.exists():
            log.error("core is not reachable and no database exists")
            return EXIT_REFUSED
        with Database(db_path) as db:
            SqliteProactiveStore(db).set_paused(True)
        print(json.dumps({"scope": "proactive", "stopped_turns": [], "proactive_paused": True}))
        return 0


def _proactive(path: Path, url: str | None, action: str) -> int:
    base = (url or channel_url(path)).rstrip("/")
    method = "GET" if action == "status" else "POST"
    endpoint = f"{base}/proactive" if action == "status" else f"{base}/proactive/resume"
    try:
        result = _http_json(method, endpoint)
        print(json.dumps(result))
        return 0
    except urllib.error.HTTPError as e:
        log.error("proactive %s refused (%s)", action, e.code)
        return EXIT_REFUSED
    except (urllib.error.URLError, OSError):
        db_path = storage_path(path)
        if not db_path.exists():
            log.error("proactive %s refused: no owner; run setup first", action)
            return EXIT_REFUSED
        with Database(db_path) as db:
            store = SqliteProactiveStore(db)
            if action == "status":
                print(json.dumps({"paused": store.is_paused()}))
            else:
                was = store.is_paused()
                store.set_paused(False)
                print(json.dumps({"paused": False, "was_paused": was}))
        return 0


async def _replay(core: Core, db: Database, args: argparse.Namespace) -> int:
    player = replayer(core, db)
    if args.turn is None:
        for turn in player.turns():
            print(
                f"{turn.id}  {turn.time.astimezone():%Y-%m-%d %H:%M:%S}"
                f"  {turn.source.value:6} {turn.session}"
            )
        return 0
    try:
        turn = player.find(args.turn)
    except LookupError as e:
        log.error("replay refused: %s", e)
        return EXIT_REFUSED
    mocks = {} if args.mocks is None else yaml.safe_load(args.mocks.read_text(encoding="utf-8"))
    print(render(await player.replay(turn.id, mocks or {})))
    return 0


async def _serve(core: Core, config: Config) -> None:
    server = uvicorn.Server(
        uvicorn.Config(core_app(core, LoopbackIsLocal(TailscaleIdentity())), log_config=None)
    )
    # Bağlanamayan bir adres (Tailscale kapalıyken tailnet adresi) açılışı durdurur.
    sockets = [
        socket.create_server((host, config.channel.port)) for host in config.channel.hosts
    ]
    await server.serve(sockets)


if __name__ == "__main__":
    sys.exit(main())
