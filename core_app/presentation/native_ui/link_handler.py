"""System-wide TDrive share link capture: HKCU protocol registration, single-instance IPC, and clipboard monitor."""

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Optional, Sequence, Tuple
from urllib.parse import unquote

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from core_app.core import share_crypto
from core_app.core.utils import get_resource_path

logger = logging.getLogger(__name__)

SHARE_LINK_PATTERN = re.compile(r"tdrive://s/([A-Za-z0-9_-]{20,256})", re.IGNORECASE)
SERVER_NAME = "TDrive_SingleInstance_v1"


def extract_valid_share_link(text: Optional[str]) -> Optional[str]:
    """Find and cryptographically authenticate the first valid tdrive://s/ link in arbitrary text."""
    if not isinstance(text, str) or not text or len(text) > 16384:
        return None
    texts_to_scan = [text]
    if "%" in text:
        unquoted = unquote(text)
        if unquoted != text:
            texts_to_scan.append(unquoted)

    for source in texts_to_scan:
        if "tdrive://s/" not in source.lower():
            continue
        for match in SHARE_LINK_PATTERN.finditer(source):
            candidate = f"tdrive://s/{match.group(1)}"
            try:
                share_crypto.decode_share_link(candidate)
                return candidate
            except ValueError as exc:
                logger.debug("Skipping invalid share link candidate: %s", exc)
                continue
    return None


def extract_share_link_from_argv(argv: Sequence[str]) -> Optional[str]:
    """Scan CLI arguments (excluding program name) for a valid share link."""
    if not argv or len(argv) < 2:
        return None
    for arg in argv[1:]:
        link = extract_valid_share_link(arg)
        if link:
            return link
    return None


def _resolve_protocol_command_and_icon(
    executable_path: Optional[str] = None,
    script_path: Optional[str] = None,
) -> Tuple[str, str]:
    """Build the shell open command and icon value for HKCU URL protocol registration."""
    if getattr(sys, "frozen", False):
        exe = str(Path(executable_path or sys.executable).resolve())
        return f'"{exe}" "%1"', f'"{exe}",0'

    python_exe = Path(executable_path or sys.executable).resolve()
    pythonw = python_exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.is_file() else python_exe
    entry_script = Path(script_path).resolve() if script_path else (Path(__file__).resolve().parents[3] / "main.py")
    icon_path = get_resource_path("web/icon.ico")
    return f'"{launcher}" "{entry_script}" "%1"', f'"{icon_path}",0'


def register_windows_url_protocol(
    scheme: str = "tdrive",
    executable_path: Optional[str] = None,
    script_path: Optional[str] = None,
) -> bool:
    """Register the custom URL protocol under HKCU\\Software\\Classes so any OS trigger launches TDrive."""
    if sys.platform != "win32":
        return False

    try:
        import winreg

        command_str, icon_str = _resolve_protocol_command_and_icon(
            executable_path=executable_path,
            script_path=script_path,
        )
        base_key_path = f"Software\\Classes\\{scheme}"

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, base_key_path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:TDrive Protocol")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, f"{base_key_path}\\DefaultIcon", 0, winreg.KEY_SET_VALUE
        ) as icon_key:
            winreg.SetValueEx(icon_key, "", 0, winreg.REG_SZ, icon_str)

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, f"{base_key_path}\\shell\\open\\command", 0, winreg.KEY_SET_VALUE
        ) as cmd_key:
            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, command_str)

        logger.debug("Registered HKCU URL protocol handler for '%s://': %s", scheme, command_str)
        return True
    except OSError as exc:
        logger.warning("Failed to register HKCU URL protocol '%s://': %s", scheme, exc)
        return False


class SingleInstanceBridge(QObject):
    """Single-instance QLocalServer/QLocalSocket IPC for forwarding external share link activations."""

    activation_received = Signal(str)

    def __init__(self, server_name: str = SERVER_NAME, parent=None):
        super().__init__(parent)
        self._server_name = server_name
        self._server: Optional[QLocalServer] = None
        self._pending_sockets: set[QLocalSocket] = set()

    @classmethod
    def try_forward_to_existing(
        cls,
        share_link: str = "",
        server_name: str = SERVER_NAME,
        timeout_ms: int = 500,
    ) -> bool:
        """Connect to an already-running instance and forward optional share link; returns True if delivered."""
        socket = QLocalSocket()
        socket.connectToServer(server_name)
        if not socket.waitForConnected(timeout_ms):
            socket.abort()
            return False

        try:
            payload = (json.dumps({"share_link": share_link or ""}) + "\n").encode("utf-8")
            socket.write(payload)
            socket.flush()
            socket.waitForBytesWritten(timeout_ms)
            # Wait for the primary instance's ACK so Windows does not tear down
            # the named pipe handle before the server drains the payload.
            if socket.waitForReadyRead(timeout_ms):
                socket.readAll()
            socket.disconnectFromServer()
            if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
                socket.waitForDisconnected(min(timeout_ms, 200))
            return True
        except Exception as exc:
            logger.warning("Failed forwarding activation to existing instance: %s", exc)
            return False
        finally:
            socket.close()

    def start_server(self) -> bool:
        """Start listening on QLocalServer for secondary instance activations."""
        if self._server is not None:
            return self._server.isListening()

        if sys.platform != "win32":
            QLocalServer.removeServer(self._server_name)

        server = QLocalServer(self)
        server.newConnection.connect(self._on_new_connection)
        if not server.listen(self._server_name):
            logger.warning("Failed to listen on single-instance server '%s': %s", self._server_name, server.errorString())
            server.deleteLater()
            return False

        self._server = server
        logger.debug("Single-instance IPC server listening on '%s'.", self._server_name)
        return True

    def _on_new_connection(self) -> None:
        if not self._server:
            return
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            self._handle_client_socket(socket)

    def _handle_client_socket(self, socket: QLocalSocket) -> None:
        self._pending_sockets.add(socket)
        buffer = bytearray()
        done = False

        def _process_payload() -> None:
            nonlocal done
            if done:
                return
            done = True
            self._pending_sockets.discard(socket)
            raw_text = bytes(buffer).decode("utf-8", errors="ignore").strip()
            validated_link = ""
            if raw_text:
                try:
                    data = json.loads(raw_text)
                    candidate = data.get("share_link", "") if isinstance(data, dict) else ""
                except json.JSONDecodeError:
                    candidate = raw_text
                validated_link = extract_valid_share_link(candidate) or ""
            # Acknowledge receipt before emitting activation_received so the
            # secondary instance can close its pipe handle without losing payload.
            try:
                socket.write(b"OK\n")
                socket.flush()
                socket.waitForBytesWritten(200)
            except Exception as exc:
                logger.debug("Failed writing single-instance IPC ACK: %s", exc)
            socket.disconnectFromServer()
            self.activation_received.emit(validated_link)
            socket.deleteLater()

        def _drain_and_maybe_process(force: bool = False) -> None:
            if socket.bytesAvailable() > 0:
                buffer.extend(bytes(socket.readAll()))
            if b"\n" in buffer or (force and buffer):
                _process_payload()
            elif force and not done:
                done_cleanup()

        def done_cleanup() -> None:
            nonlocal done
            if not done:
                done = True
                self._pending_sockets.discard(socket)
                socket.deleteLater()

        socket.readyRead.connect(lambda: _drain_and_maybe_process(force=False))
        socket.disconnected.connect(lambda: _drain_and_maybe_process(force=True))
        if socket.bytesAvailable() > 0:
            _drain_and_maybe_process(force=False)
        elif socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            _drain_and_maybe_process(force=True)

    def close(self) -> None:
        """Stop listening on the local IPC server."""
        for sock in list(self._pending_sockets):
            try:
                sock.abort()
                sock.deleteLater()
            except Exception as exc:
                logger.debug("Error closing pending IPC socket: %s", exc)
        self._pending_sockets.clear()
        if self._server is not None:
            self._server.close()
            self._server.deleteLater()
            self._server = None


class ClipboardLinkMonitor(QObject):
    """Watches the OS clipboard for newly copied, HMAC-authenticated TDrive share links."""

    share_link_detected = Signal(str)

    def __init__(self, app: Optional[QApplication] = None, enabled: bool = True, parent=None):
        super().__init__(parent)
        self._app = app or QApplication.instance()
        self._clipboard = self._app.clipboard() if self._app is not None else None
        self._enabled = bool(enabled)
        self._ignored_link: Optional[str] = None
        self._last_seen_link: Optional[str] = self._snapshot_current_link()

        if self._clipboard is not None:
            self._clipboard.dataChanged.connect(self._on_clipboard_changed)

    def _snapshot_current_link(self) -> Optional[str]:
        if self._clipboard is None:
            return None
        try:
            return extract_valid_share_link(self._clipboard.text())
        except Exception as exc:
            logger.debug("Clipboard read skipped: %s", exc)
            return None

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable clipboard monitoring; snapshots existing text when re-enabled."""
        next_state = bool(enabled)
        if next_state and not self._enabled:
            current = self._snapshot_current_link()
            self._last_seen_link = current
            if current != self._ignored_link:
                self._ignored_link = None
        self._enabled = next_state

    def ignore_link(self, text: str) -> None:
        """Suppress auto-detection for a share link copied by TDrive itself."""
        link = extract_valid_share_link(text)
        if link:
            self._ignored_link = link
            self._last_seen_link = link

    def _on_clipboard_changed(self) -> None:
        if not self._enabled:
            return
        link = self._snapshot_current_link()
        if not link:
            self._last_seen_link = None
            self._ignored_link = None
            return
        if link == self._ignored_link:
            return
        self._ignored_link = None
        if link == self._last_seen_link:
            return
        self._last_seen_link = link
        self.share_link_detected.emit(link)
