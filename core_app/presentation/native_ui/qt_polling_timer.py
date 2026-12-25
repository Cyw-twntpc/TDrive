"""Qt QTimer adapter implementing PollingTimerPort with cross-thread queued invocation."""

from typing import Callable, Optional

from PySide6.QtCore import QCoreApplication, QMetaObject, QObject, Qt, QThread, QTimer

from core_app.application.preview.ports import PollingTimerPort


class QtPollingTimerAdapter:
    """Wraps a QTimer behind PollingTimerPort so application services avoid PySide6 imports."""

    def __init__(self, interval_ms: int, callback: Callable[[], None], parent: Optional[QObject] = None):
        self._callback = callback
        self._timer: Optional[QTimer] = QTimer(parent)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._callback)

    def start(self) -> None:
        timer = self._timer
        if timer is None:
            return
        if QCoreApplication.instance() is not None and QThread.currentThread() != timer.thread():
            # PySide6 stubs type member as bytes, but runtime requires str.
            QMetaObject.invokeMethod(timer, "start", Qt.ConnectionType.QueuedConnection)  # type: ignore[call-overload]
            return
        timer.start()

    def stop(self) -> None:
        timer = self._timer
        if timer is None:
            return
        if QCoreApplication.instance() is not None and QThread.currentThread() != timer.thread():
            # PySide6 stubs type member as bytes, but runtime requires str.
            QMetaObject.invokeMethod(timer, "stop", Qt.ConnectionType.QueuedConnection)  # type: ignore[call-overload]
            return
        timer.stop()

    def is_active(self) -> bool:
        return bool(self._timer is not None and self._timer.isActive())

    def isActive(self) -> bool:
        """Qt-style compatibility alias for is_active()."""
        return self.is_active()

    def dispose(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is None:
            return
        try:
            timer.timeout.disconnect(self._callback)
        except (RuntimeError, TypeError):
            pass
        if QCoreApplication.instance() is not None and QThread.currentThread() != timer.thread():
            # PySide6 stubs type member as bytes, but runtime requires str.
            QMetaObject.invokeMethod(timer, "deleteLater", Qt.ConnectionType.QueuedConnection)  # type: ignore[call-overload]
            return
        timer.deleteLater()


def create_qt_polling_timer(interval_ms: int, callback: Callable[[], None]) -> Optional[PollingTimerPort]:
    """Create a QtPollingTimerAdapter on the Qt main thread, or return None when unavailable."""
    app = QCoreApplication.instance()
    if app is not None and QThread.currentThread() == app.thread():
        return QtPollingTimerAdapter(interval_ms, callback, parent=app)
    return None
