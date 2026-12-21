"""Regression tests for WebBrowserWorkspace folder creation (Finding #9) and WebEngine ingestProxy (Finding #13)."""

import asyncio
import socket
import threading
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
from PySide6.QtNetwork import QNetworkProxy
from PySide6.QtWidgets import QApplication

from core_app.core.settings_manager import SettingsManager
from core_app.presentation.native_ui.workspace.isolated_profile import (
    IsolatedBrowserContext,
    apply_ingest_proxy,
)
from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace
from core_app.presentation.web_bridge.api_bridge import Bridge


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _start_http_server(hits: list[str], body: str) -> tuple[socket.socket, int]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(5)

    def _serve():
        srv.settimeout(6.0)
        while True:
            try:
                conn, _ = srv.accept()
                data = conn.recv(4096)
                if data:
                    hits.append(data.splitlines()[0].decode("latin1", "replace"))
                resp = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: text/plain\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n\r\n{body}"
                ).encode("utf-8")
                conn.sendall(resp)
                conn.close()
            except OSError:
                break

    threading.Thread(target=_serve, daemon=True).start()
    return srv, port


def test_workspace_create_folder_passes_parent_id_then_name(qapp, in_memory_db, tmp_path):
    from core_app.application.file_system.file_service import FileService
    from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

    main_db = in_memory_db.main_db
    FolderRepository(main_db)
    with main_db.locked_connection() as conn:
        root_id = int(conn.execute("SELECT id FROM folders WHERE name = 'TDrive' LIMIT 1").fetchone()[0])

    loop = asyncio.new_event_loop()
    th = threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True)
    th.start()

    try:
        mock_shared_state = MagicMock()
        mock_shared_state.loop = loop
        file_service = FileService(
            shared_state=mock_shared_state,
            thumb_manager=MagicMock(),
        )
        received_args = []

        async def _wrapped_create_folder(*args, **kwargs):
            received_args.append((args, kwargs))
            return await file_service.create_folder(*args, **kwargs)

        fake_service = MagicMock()
        fake_service.create_folder = _wrapped_create_folder
        fake_service._settings_manager = SettingsManager(settings_dir=str(tmp_path), settings_filename="s.json")
        fake_service.get_folder_tree_data = MagicMock(return_value=[])
        fake_service.get_ingest_tools_status = MagicMock(return_value={"ffmpeg": {}, "ytdlp": {}, "deno": {}})

        ws = WebBrowserWorkspace(fake_service, loop)
        try:
            ws._on_folder_create_requested("MyIngestFolder", root_id)
            deadline = 50
            for _ in range(deadline):
                QCoreApplication.processEvents()
                if received_args:
                    break
                threading.Event().wait(0.05)

            assert received_args == [((root_id, "MyIngestFolder"), {})]
            with main_db.locked_connection() as conn:
                children = [
                    dict(r)
                    for r in conn.execute("SELECT id, name FROM folders WHERE parent_id = ?", (root_id,)).fetchall()
                ]
            assert any(f["name"] == "MyIngestFolder" for f in children)
        finally:
            ws.dispose()
            ws.deleteLater()
            QCoreApplication.processEvents()
            dw = getattr(file_service, "defrag_worker", None)
            if dw is not None:
                tasks = [t for t in (dw.worker_task, dw.timer_task) if t is not None]
                dw.stop()
                if tasks:

                    async def _drain_dw():
                        await asyncio.gather(*tasks, return_exceptions=True)

                    asyncio.run_coroutine_threadsafe(_drain_dw(), loop).result(timeout=2)
    finally:
        apply_ingest_proxy("")
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=3)
        loop.close()


def test_apply_ingest_proxy_routes_webengine_and_bypasses_loopback(qapp, tmp_path):
    proxy_hits: list[str] = []
    direct_hits: list[str] = []
    ps, pport = _start_http_server(proxy_hits, "VIA_PROXY")
    ds, dport = _start_http_server(direct_hits, "DIRECT_LOCAL")

    ctx = None
    page = None
    try:
        ctx = IsolatedBrowserContext(profile_dir=tmp_path / "bp_proxy", proxy_url="")
        assert QNetworkProxy.applicationProxy().type() == QNetworkProxy.ProxyType.NoProxy

        applied = apply_ingest_proxy(f"http://127.0.0.1:{pport}")
        assert applied.type() == QNetworkProxy.ProxyType.HttpProxy
        assert applied.port() == pport

        page = ctx.create_page()

        def _load_and_read(url: str) -> str:
            res = {"text": ""}
            ev = QEventLoop()

            def _on_finished(_ok):
                page.toPlainText(lambda txt: (res.__setitem__("text", txt), ev.quit()))

            page.loadFinished.connect(_on_finished)
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(ev.quit)
            timer.start(5000)
            page.load(QUrl(url))
            ev.exec()
            page.loadFinished.disconnect(_on_finished)
            return res["text"]

        assert _load_and_read("http://example.invalid/proxy-test") == "VIA_PROXY"
        assert any("example.invalid/proxy-test" in h for h in proxy_hits)

        assert _load_and_read(f"http://127.0.0.1:{dport}/thumb/1") == "DIRECT_LOCAL"
        assert any("/thumb/1" in h for h in direct_hits)

        cleared = apply_ingest_proxy("")
        assert cleared.type() == QNetworkProxy.ProxyType.NoProxy
        assert QNetworkProxy.applicationProxy().type() == QNetworkProxy.ProxyType.NoProxy
    finally:
        apply_ingest_proxy("")
        if page is not None:
            page.deleteLater()
        if ctx is not None:
            ctx.dispose()
        QCoreApplication.processEvents()
        ps.close()
        ds.close()


def test_save_setting_and_isolated_context_apply_ingest_proxy(qapp, tmp_path):
    sm = SettingsManager(settings_dir=str(tmp_path), settings_filename="settings.json")
    service = MagicMock()
    service._settings_manager = sm

    loop = asyncio.new_event_loop()
    try:
        bridge = Bridge(tdrive_service=service, loop=loop)
        bridge._settings_manager = sm
        bridge.save_setting("ingestProxy", "socks5://127.0.0.1:1088")
        assert sm.get("ingestProxy") == "socks5://127.0.0.1:1088"
        assert QNetworkProxy.applicationProxy().type() == QNetworkProxy.ProxyType.Socks5Proxy
        assert QNetworkProxy.applicationProxy().port() == 1088

        ctx = IsolatedBrowserContext(profile_dir=tmp_path / "bp_init", proxy_url=None)
        try:
            assert QNetworkProxy.applicationProxy().type() == QNetworkProxy.ProxyType.NoProxy or (
                QNetworkProxy.applicationProxy().port() == 1088
            )
        finally:
            ctx.dispose()

        bridge.save_setting("ingestProxy", "http://127.0.0.1:8899")
        assert QNetworkProxy.applicationProxy().type() == QNetworkProxy.ProxyType.HttpProxy
        assert QNetworkProxy.applicationProxy().port() == 8899

        # Invalid scheme safely falls back to NoProxy.
        invalid = apply_ingest_proxy("ftp://127.0.0.1:21")
        assert invalid.type() == QNetworkProxy.ProxyType.NoProxy

        bridge.detach()
    finally:
        apply_ingest_proxy("")
        QCoreApplication.processEvents()
        loop.close()
