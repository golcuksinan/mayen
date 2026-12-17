"""Proaktif davranışın duraklatılması ve sahip tarafından geri açılması (§10.7)."""

from mayen.core.events import Recorder
from mayen.ports.events import EventKind
from mayen.ports.proactive import ProactiveStore
from mayen.ports.tools import Status


class Proactive:
    """Proaktif davranışın kalıcı durumu; sahip elle açana kadar kapalı kalır (§10.7)."""

    def __init__(self, store: ProactiveStore, recorder: Recorder) -> None:
        self._store = store
        self._recorder = recorder

    def is_paused(self) -> bool:
        return self._store.is_paused()

    def pause(self) -> bool:
        """Proaktifi kapatır; daha önce açıktıysa `True` döner."""
        if self._store.is_paused():
            return False
        self._store.set_paused(True)
        return True

    def resume(self, source: str) -> bool:
        """Proaktifi elle açar; daha önce kapalıydıysa `True` döner."""
        was = self._store.is_paused()
        if was:
            self._store.set_paused(False)
        self._recorder.emit(
            EventKind.PROACTIVE_RESUMED,
            __name__,
            {"source": source, "was_paused": was},
            status=Status.OK,
        )
        return was
