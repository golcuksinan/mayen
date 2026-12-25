"""Çekirdeğin sunucusu (§7, §13, §14): yazılı ve sesli kanal, panelin ucu.

Yazılı kanalda her bağlantı kendi oturumunu alır (§5.2).

Taşıma çerçevenin çok istemcili WebSocket taşımasıdır. Bağlanan cihazın kimliği taşımadan
okunur (§10.1); istemci kimliğini beyan etmez. Sesli istemcinin bildirdiği yetenekler
kimlik değildir (§9.7).
"""

import asyncio
import ipaddress
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket
from pipecat.frames.frames import Frame, OutputTransportMessageUrgentFrame
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.workers.runner import WorkerRunner

from mayen.app.panel import add_panel
from mayen.app.screen import Screen
from mayen.app.wiring import Core, Session, Voice, text_session, voice_session
from mayen.core.devices import DeviceLink
from mayen.pipeline.text import WireSerializer
from mayen.pipeline.voice import VoiceSerializer
from mayen.pipeline.wake import WakeWordFrame
from mayen.ports.channels import (
    CLIENT_RESUME_PROACTIVE,
    CLIENT_STOP,
    CLIENT_WAKE,
    AudioInput,
    DeviceIdentity,
    VoiceHello,
    decode_control,
)
from mayen.ports.events import stamp
from mayen.ports.people import LOCAL_DEVICE, DeviceId
from mayen.ports.tools import Role

TEXT_PATH = "/text"
VOICE_PATH = "/voice"

# Sesli kanalın biçimi: girişte VAD ve STT'nin hızı, çıkışta TTS servisinin hızı. İkisi de
# istemciye selamla bildirilir; çekirdek başka hızı kabul etmez, istemci kendisi çevirir.
VOICE_INPUT_RATE = 16_000
VOICE_OUTPUT_RATE = 24_000

log = logging.getLogger(__name__)


class LoopbackIsLocal:
    """Bu makineden gelen `loopback` bağlantı bu makinenin cihazıdır (`LOCAL_DEVICE`),
    kalanı `inner`'a devredilir (§10.1).
    """

    def __init__(self, inner: DeviceIdentity) -> None:
        self._inner = inner

    async def device(self, address: str) -> DeviceId | None:
        try:
            if ipaddress.ip_address(address).is_loopback:
                return LOCAL_DEVICE
        except ValueError:
            pass  # adres değil (örneğin bir soket yolu); doğrulamayı içteki yapar
        return await self._inner.device(address)


def core_app(core: Core, identity: DeviceIdentity) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Hatırlatmalar, hafıza ve refleks motoru sunucuyla birlikte yaşar (§11.3, §12).
        timers = asyncio.create_task(core.timer_trigger.run())
        memory = asyncio.create_task(core.memory_worker.run())
        reflexes = asyncio.create_task(core.reflex_engine.run())
        try:
            yield
        finally:
            timers.cancel()
            memory.cancel()
            reflexes.cancel()

    app = FastAPI(lifespan=lifespan)
    add_panel(app, core, identity)

    async def _owner_only(request: Request) -> None:
        if "origin" in request.headers:
            raise HTTPException(status_code=403, detail="browser origin not allowed")
        client = request.client
        device = None if client is None else await identity.device(client.host)
        person = None if device is None else core.people.by_device(device)
        if person is None or person.role is not Role.OWNER:
            raise HTTPException(status_code=403, detail="owner device required")

    @app.post("/stop")
    async def stop(request: Request, session: str | None = None) -> dict[str, Any]:
        await _owner_only(request)
        result = await core.emergency_stop("http", session=session)
        return {
            "scope": result.scope.value,
            "stopped_turns": [str(t) for t in result.stopped_turns],
            "proactive_paused": result.proactive_paused,
        }

    @app.post("/proactive/resume")
    async def resume_proactive(request: Request) -> dict[str, bool]:
        await _owner_only(request)
        was = core.resume_proactive("http")
        return {"paused": False, "was_paused": was}

    @app.get("/proactive")
    async def proactive_status(request: Request) -> dict[str, bool]:
        await _owner_only(request)
        return {"paused": core.proactive.is_paused()}

    @app.get("/dnd")
    async def dnd_status(request: Request) -> dict[str, Any]:
        await _owner_only(request)
        st = core.dnd.status()
        return {
            "active": st.active,
            "reason": st.reason,
            "until": None if st.until is None else stamp(st.until),
            "windows": [
                {
                    "id": w.id,
                    "starts_at": stamp(w.starts_at),
                    "ends_at": None if w.ends_at is None else stamp(w.ends_at),
                    "label": w.label,
                }
                for w in core.dnd.upcoming()
            ],
        }

    @app.post("/dnd")
    async def dnd_update(request: Request) -> dict[str, Any]:
        await _owner_only(request)
        try:
            body = await request.json()
        except ValueError as e:
            raise HTTPException(status_code=400, detail="invalid json") from e
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be an object")
        action = body.get("action")
        if action == "off":
            core.dnd.disable()
        elif action == "on":
            minutes = body.get("minutes")
            label = str(body.get("label") or "")
            now = core.recorder.clock.now()
            if minutes is not None:
                if not isinstance(minutes, int | float) or minutes <= 0:
                    raise HTTPException(status_code=400, detail="minutes must be positive")
                ends = now + timedelta(minutes=float(minutes))
            else:
                ends = None
            core.dnd.enable(now, ends, label)
        else:
            raise HTTPException(status_code=400, detail="action must be 'on' or 'off'")
        st = core.dnd.status()
        return {
            "active": st.active,
            "reason": st.reason,
            "until": None if st.until is None else stamp(st.until),
        }

    async def serve(
        websocket: WebSocket,
        kind: str,
        params: FastAPIWebsocketParams,
        build: Callable[[str, FastAPIWebsocketTransport, DeviceId | None], Session],
        hello: str | None = None,
        alongside: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        if "origin" in websocket.headers:
            # Tarayıcı her isteğe Origin ekler; sahibin tarayıcısında açık herhangi bir sayfa
            # onun cihazından bağlanıp onun yetkisiyle konuşabilirdi. Henüz web istemcisi yok.
            await websocket.close(code=1008)
            return
        await websocket.accept()
        if hello is not None:
            await websocket.send_text(hello)
        client = websocket.client
        device = None if client is None else await identity.device(client.host)
        session = f"{kind}-{uuid.uuid4()}"
        transport = FastAPIWebsocketTransport(websocket, params)
        built = build(session, transport, device)

        async def gone(_: FastAPIWebsocketTransport, __: WebSocket) -> None:
            await built.worker.cancel()

        transport.add_event_handler("on_client_disconnected", gone)

        log.info("%s session %s from device %s", kind, session, device or "unverified")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(built.worker)
        # Oturumla birlikte yaşayan iş (sesli kanalda ekran yayını); oturum bitince kesilir.
        beside = None if alongside is None else asyncio.create_task(alongside())
        try:
            await runner.run()
        finally:
            if beside is not None:
                beside.cancel()
            await core.disconnect(session)

    @app.websocket(TEXT_PATH)
    async def text(websocket: WebSocket) -> None:
        # `screen=1` isteyen istemci (telefon gibi) yazılı mesajların yanında ekran mesajlarını
        # da alır (§7); istemeyen (`mayen-terminal`) yalnızca `WireMessage` görür.
        with_screen = websocket.query_params.get("screen") == "1"
        screens: list[Screen] = []
        params = FastAPIWebsocketParams(
            serializer=WireSerializer(),
            audio_in_enabled=False,
            audio_out_enabled=False,
            allowed_origins=[],
        )

        def build(
            session: str, transport: FastAPIWebsocketTransport, device: DeviceId | None
        ) -> Session:
            if not with_screen:
                return text_session(core, session, transport, device)
            output = transport.output()

            async def send(message: str) -> None:
                await output.send_message(OutputTransportMessageUrgentFrame(message=message))

            screens.append(
                Screen(
                    session,
                    send,
                    lambda: core.presence.personal(session) is not None,
                    core.timers,
                    core.proactive.is_paused,
                    core.dnd.status,
                )
            )
            return text_session(core, session, transport, device, screens[0].tool)

        async def follow() -> None:
            await screens[0].follow(core.feed)

        await serve(websocket, "text", params, build, alongside=follow if with_screen else None)

    if core.config.stt is not None and core.config.tts is not None:

        @app.websocket(VOICE_PATH)
        async def voice(websocket: WebSocket) -> None:
            # Cihaz komutları ve ekran mesajları sesle aynı bağlantıdan gider (§9.7, §7).
            link = DeviceLink()
            screens: list[Screen] = []  # oturum kurulunca tek ekran
            microphone: AudioInput | None = None  # istemcinin son bildirdiği
            session_info: dict[str, Any] = {}
            control_tasks: set[asyncio.Task[Any]] = set()

            def receive(raw: str) -> Frame | None:
                nonlocal microphone
                try:
                    heard = AudioInput.decode(raw)
                except ValueError as e:
                    log.warning("dropped a client message: %s", e)
                    return None
                if heard is None:
                    try:
                        control = decode_control(raw)
                    except ValueError as e:
                        log.warning("dropped a client message: %s", e)
                        return None
                    if control == CLIENT_STOP:
                        task = asyncio.create_task(
                            core.emergency_stop("voice", session=session_info.get("session"))
                        )
                        control_tasks.add(task)
                        task.add_done_callback(control_tasks.discard)
                        return None
                    if control == CLIENT_RESUME_PROACTIVE:
                        dev = session_info.get("device")
                        person = None if dev is None else core.people.by_device(dev)
                        if person is not None and person.role is Role.OWNER:
                            core.resume_proactive("voice")
                        else:
                            log.warning(
                                "refused proactive resume from device %s", dev or "unverified"
                            )
                        return None
                    if control == CLIENT_WAKE:
                        if core.config.stt is not None and core.config.stt.wake is not None:
                            return WakeWordFrame(score=1.0)
                        return None
                    link.receive(raw)
                    return None
                log.info("audio input: %s", heard.source)
                microphone = heard
                return None

            params = FastAPIWebsocketParams(
                serializer=VoiceSerializer(VOICE_INPUT_RATE, receive),
                audio_in_enabled=True,
                audio_in_sample_rate=VOICE_INPUT_RATE,
                audio_out_enabled=True,
                audio_out_sample_rate=VOICE_OUTPUT_RATE,
                allowed_origins=[],
            )

            def build(
                session: str, transport: FastAPIWebsocketTransport, device: DeviceId | None
            ) -> Session:
                output = transport.output()

                async def send(message: str) -> None:
                    await output.send_message(
                        OutputTransportMessageUrgentFrame(message=message)
                    )

                session_info["session"] = session
                session_info["device"] = device
                link.attach(send)
                core.attach_device(session, link)
                screens.append(
                    Screen(
                        session,
                        send,
                        lambda: core.presence.personal(session) is not None,
                        core.timers,
                        core.proactive.is_paused,
                        core.dnd.status,
                    )
                )
                stt, tts, vad, turn = core.speech(lambda: microphone)
                # Konuşmacı tanıma config'te yoksa söz cihazın kişisinindir.
                parts = Voice(
                    transport.input(),
                    stt,
                    tts,
                    transport.output(),
                    vad,
                    turn,
                    core.recognizer(),
                    device,
                    core.wake(),
                    core.turn_recognizer(),
                )
                return voice_session(core, session, parts, screens[0].tool)

            async def follow() -> None:
                await screens[0].follow(core.feed)

            hello = VoiceHello(VOICE_INPUT_RATE, VOICE_OUTPUT_RATE).encode()
            await serve(websocket, "voice", params, build, hello, follow)

    return app
