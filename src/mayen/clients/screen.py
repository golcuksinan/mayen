"""Masaüstü istemcisi (`mayen-desktop`): `mayen-mic`'in kendisi, üstünde bir ekranla (§7).

Ses, cihaz komutları ve bağlantı `mayen-mic`'in kodudur; bu modül yalnızca bir pencere açar
ve çekirdeğin ekran mesajlarını ona iletir. Ekran `desktop/` altındaki web arayüzüdür,
pencere pywebview'in Qt motoru. Ekran çekirdeğe hiçbir şey göndermez.

Pencerenin döngüsü ana iş parçacığındadır (Qt bunu ister); bağlantı ayrı bir iş parçacığında
kendi döngüsüyle çalışır, koparsa yeniden bağlanır. Mesajlar sayfaya sırayla, tek bir
gönderici iş parçacığından gider: sayfanın cevabını beklemek sesi bekletmesin.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import queue
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from websockets.exceptions import WebSocketException

from mayen.clients.mic import DEFAULT_URL, Traffic, run
from mayen.ports.channels import CLIENT_RESUME_PROACTIVE, CLIENT_STOP, encode_control

if TYPE_CHECKING:
    import webview

try:
    import sounddevice as sd  # type: ignore[import-untyped]  # tip bilgisi yok
except ModuleNotFoundError:
    sd = None

try:
    import webview as _webview
except ModuleNotFoundError:
    _webview = None  # type: ignore[assignment]

UI = Path(__file__).resolve().parents[3] / "desktop" / "dist" / "index.html"
RETRY_S = 2.0


class Page:
    """Sayfaya giden çağrılar; sayfa yüklenmeden gelenler sırada bekler."""

    def __init__(self, window: webview.Window) -> None:
        self._window = window
        self._calls: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._send, daemon=True).start()

    def screen(self, message: dict[str, Any]) -> None:
        # Mesaj JS'e kod olarak değil dize olarak girer: ikinci json.dumps ASCII'dir ve her
        # JSON dizesi geçerli bir JS dizesidir (U+2028 gibi karakterler de kaçışlı).
        raw = json.dumps(message, ensure_ascii=False)
        self._calls.put(f"window.mayenScreen({json.dumps(raw)})")

    def connection(self, state: str) -> None:
        self._calls.put(f"window.mayenConnection({json.dumps(state)})")

    def night(self, span: str) -> None:
        """Gece yerleşiminin saatleri ("23:00-07:00"); kişinin ayarıdır, çekirdekten gelmez."""
        self._calls.put(f"window.mayenNight({json.dumps(span)})")

    def _send(self) -> None:
        self._window.events.loaded.wait()
        while True:
            call = self._calls.get()
            try:
                self._window.evaluate_js(call)
            except Exception as e:  # ölen gönderici ekranı sessizce dondururdu
                print(f"[screen: {type(e).__name__}: {e}]", file=sys.stderr)


class Api:
    """Sayfanın pencereye ve aktif oturum kontrolüne çağırabildikleri (pywebview js_api)."""

    def __init__(self) -> None:
        self.window: webview.Window | None = None
        self._send: Callable[[str], None] | None = None

    def bind(self, send: Callable[[str], None] | None) -> None:
        self._send = send

    def fullscreen(self) -> None:
        if self.window is not None:
            self.window.toggle_fullscreen()

    def stop(self) -> None:
        if self._send is not None:
            self._send(encode_control(CLIENT_STOP))

    def resume_proactive(self) -> None:
        if self._send is not None:
            self._send(encode_control(CLIENT_RESUME_PROACTIVE))


def attempt(url: str, page: Page, api: Api | None = None) -> None:
    """Bir bağlantı denemesi; nasıl biterse bitsin ekran kopukluğu görür. Bu iş parçacığında
    yükselen bir hata onu öldürür ve istemci sessizce sağırlaşırdı (§13); her hata yazılır ve
    yeniden denenir."""
    expected: tuple[type[BaseException], ...] = (OSError, ValueError, WebSocketException)
    if sd is not None:
        expected = (*expected, sd.PortAudioError)
    try:
        asyncio.run(
            run(
                url,
                Traffic(),
                page.screen,
                lambda: page.connection("live"),
                None if api is None else api.bind,
            )
        )
    except expected as e:
        print(f"[{e}]", file=sys.stderr)
    except Exception:  # beklenmeyen her hata: iş parçacığı ölmesin
        traceback.print_exc()
    page.connection("lost")


def _connect(url: str, page: Page, api: Api) -> None:
    while True:
        attempt(url, page, api)
        threading.Event().wait(RETRY_S)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mayen-desktop")
    parser.add_argument("url", nargs="?", default=DEFAULT_URL)
    parser.add_argument(
        "--ui", default=str(UI), help="the built screen, or the dev server's address"
    )
    parser.add_argument("--night", help="night layout hours, like 23:00-07:00 (default: none)")
    args = parser.parse_args(argv)
    if _webview is None or sd is None:
        print(
            "[missing desktop client dependencies; "
            "install with: uv sync --locked --no-dev --extra desktop]",
            file=sys.stderr,
        )
        return 1
    if not args.ui.startswith("http") and not Path(args.ui).exists():
        print(
            f"[no screen at {args.ui}; build it: cd desktop && npm run build]", file=sys.stderr
        )
        return 1
    api = Api()
    window = _webview.create_window(
        "Mayen", args.ui, js_api=api, width=1280, height=760, background_color="#0B0D11"
    )
    assert window is not None  # None, yalnızca açılış olayında iptal edilen pencerede
    api.window = window
    page = Page(window)
    if args.night:
        page.night(args.night)
    threading.Thread(target=_connect, args=(args.url, page, api), daemon=True).start()
    _webview.start(gui="qt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
