"""Phase 4 unit tests for multi-entry IPC, ClipboardPromptCard, Forward DB lifecycle, and Bridge wiring."""

import asyncio
import json
import uuid
from unittest.mock import patch

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.presentation.native_ui.link_handler import (
    ClipboardLinkMonitor,
    SingleInstanceBridge,
    extract_ingest_link_from_argv,
)
from core_app.presentation.native_ui.widgets.clipboard_prompt_card import ClipboardPromptCard
from core_app.presentation.web_bridge.api_bridge import Bridge
from core_app.presentation.web_bridge.app_service import TDriveService


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestPhase4IpcAndClipboard:
    def test_extract_ingest_link_from_argv(self):
        res = extract_ingest_link_from_argv(
            [
                "TDrive.exe",
                "tdrive://ingest?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dxyz&title=Demo%20Video",
            ]
        )
        assert res == {
            "action": "ingest",
            "url": "https://www.youtube.com/watch?v=xyz",
            "title": "Demo Video",
        }
        assert extract_ingest_link_from_argv(["TDrive.exe", "tdrive://ingest?url=javascript:alert(1)"]) is None
        assert extract_ingest_link_from_argv(["TDrive.exe", "tdrive://ingest?url=file:///C:/secret.txt"]) is None

    def test_single_instance_ipc_routes_ingest_and_share_compatibly(self, qapp):
        srv_name = f"TDrive_Test_IPC_{uuid.uuid4().hex[:8]}"
        bridge = SingleInstanceBridge(server_name=srv_name, mutex_name=f"Local\\{srv_name}")
        assert bridge.start_server() is True
        share_hits = []
        ingest_hits = []
        bridge.activation_received.connect(share_hits.append)
        bridge.ingest_activation_received.connect(ingest_hits.append)

        try:
            import os
            import subprocess
            import sys
            import time
            from pathlib import Path

            repo_root = str(Path(__file__).resolve().parents[3])
            env = os.environ.copy()
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root

            def _send_via_subprocess(call_expr: str) -> bool:
                code = (
                    "from PySide6.QtCore import QCoreApplication; "
                    "from core_app.presentation.native_ui.link_handler import SingleInstanceBridge; "
                    "app = QCoreApplication([]); "
                    f"ok = {call_expr}; "
                    "print('IPC_OK=' + str(ok))"
                )
                proc = subprocess.Popen(
                    [sys.executable, "-c", code],
                    cwd=repo_root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.monotonic() + 8.0
                while proc.poll() is None and time.monotonic() < deadline:
                    qapp.processEvents()
                    time.sleep(0.01)
                for _ in range(25):
                    qapp.processEvents()
                    time.sleep(0.005)
                out, _err = proc.communicate(timeout=2.0)
                return "IPC_OK=True" in out

            # 1. Backward-compatible empty / share invocation
            assert (
                _send_via_subprocess(
                    f"SingleInstanceBridge.try_forward_to_existing('', server_name={srv_name!r}, timeout_ms=1500)"
                )
                is True
            )
            assert share_hits == [""]
            assert ingest_hits == []

            # 2. Structured ingest payload
            payload = {"action": "ingest", "url": "https://youtu.be/abc123", "title": "Sample"}
            assert (
                _send_via_subprocess(
                    f"SingleInstanceBridge.try_forward_to_existing(payload={payload!r}, server_name={srv_name!r}, timeout_ms=1500)"
                )
                is True
            )
            assert len(ingest_hits) == 1
            parsed = json.loads(ingest_hits[0])
            assert parsed["action"] == "ingest"
            assert parsed["url"] == "https://youtu.be/abc123"
            assert parsed["title"] == "Sample"
        finally:
            bridge.close()

    def test_clipboard_media_watch_opt_in_and_ignore_list(self, qapp):
        from PySide6.QtCore import QObject, Signal

        class _FakeClipboard(QObject):
            dataChanged = Signal()

            def __init__(self):
                super().__init__()
                self._text = ""

            def text(self):
                return self._text

            def setText(self, val):
                self._text = val
                self.dataChanged.emit()

        fake_cb = _FakeClipboard()
        monitor = ClipboardLinkMonitor(qapp, enabled=False, media_watch_enabled=False)
        if monitor._clipboard is not None:
            try:
                monitor._clipboard.dataChanged.disconnect(monitor._on_clipboard_changed)
            except (RuntimeError, TypeError):
                pass
        monitor._clipboard = fake_cb
        fake_cb.dataChanged.connect(monitor._on_clipboard_changed)

        detected = []
        monitor.media_url_detected.connect(detected.append)

        try:
            fake_cb.setText("https://www.youtube.com/watch?v=123")
            qapp.processEvents()
            assert detected == []

            monitor.set_media_watch_enabled(True)
            # Enabling snapshots current clipboard so it won't fire retroactively
            qapp.processEvents()
            assert detected == []

            # New non-media webpage does not trigger
            fake_cb.setText("https://example.com/blog/post-1")
            qapp.processEvents()
            assert detected == []

            # New high-confidence media URL triggers
            media_url = "https://cdn.example.com/video.mp4?utm_source=test"
            fake_cb.setText(media_url)
            qapp.processEvents()
            assert detected == [media_url]

            # Ignoring suppresses same normalized URL even with different tracking params
            monitor.ignore_media_url(media_url)
            fake_cb.setText("https://cdn.example.com/video.mp4")
            qapp.processEvents()
            assert detected == [media_url]
        finally:
            monitor.close()

    def test_clipboard_prompt_card_non_activating_and_actions(self, qapp):
        parent = QWidget()
        parent.resize(800, 600)
        card = ClipboardPromptCard(parent)
        ingested = []
        ignored = []
        card.ingest_requested.connect(ingested.append)
        card.ignore_requested.connect(ignored.append)

        try:
            assert card.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
            card.apply_theme("dark")
            card.show_for_url("https://youtu.be/demo", timeout_ms=0)
            assert card.isHidden() is False
            assert card.x() + card.width() <= parent.width()
            assert card.y() + card.height() <= parent.height()

            card._ignore_btn.click()
            assert ignored == ["https://youtu.be/demo"]
            assert card.isHidden() is True

            card.apply_theme("light")
            card.show_for_url("https://youtu.be/demo2", timeout_ms=0)
            card._ingest_btn.click()
            assert ingested == ["https://youtu.be/demo2"]
            assert card.isHidden() is True
        finally:
            card.deleteLater()
            parent.deleteLater()


class TestPhase4LifecycleAndBridge:
    def test_queue_repository_maps_web_ingest_into_uploads(self, in_memory_db):
        qrepo = QueueRepository(in_memory_db.transfer_db)
        qrepo.create_main_task(
            {
                "task_id": "web_t1",
                "type": "web_ingest",
                "is_folder": False,
                "status": "transferring",
                "total_size": 1024,
                "created_at": 10.0,
                "updated_at": 10.0,
                "local_path": "stream://web_t1",
                "remote_id": 1,
            }
        )
        qrepo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "web_t1",
                    "main_task_id": "web_t1",
                    "status": "transferring",
                    "local_path": "stream://web_t1",
                    "remote_id": 1,
                    "total_size": 1024,
                    "file_hash": None,
                    "file_details": {"ingest_strategy": "memory_stream", "source_domain": "cdn.example.com"},
                }
            ]
        )
        qrepo.update_sub_task_stage("web_t1", "fetching")

        all_tasks = qrepo.get_all_tasks()
        assert "web_t1" in all_tasks["uploads"]
        assert all_tasks["uploads"]["web_t1"]["type"] == "web_ingest"
        assert all_tasks["uploads"]["web_t1"]["stage"] == "fetching"
        assert all_tasks["uploads"]["web_t1"]["file_details"]["ingest_strategy"] == "memory_stream"

        single = qrepo.get_task("web_t1")
        assert single is not None and single["type"] == "web_ingest"

    @pytest.mark.asyncio
    async def test_service_and_bridge_wire_forward_db_and_ingest_signals(self, in_memory_db):
        loop = asyncio.get_running_loop()
        service = TDriveService(loop=loop)
        bridge = Bridge(service, loop=loop, attach_runtime_callbacks=True)
        nav_states = []
        workspaces = []
        jumps = []
        media_watch_toggles = []
        query_results = []
        progress_updates = []

        bridge.nav_rail_state_changed.connect(nav_states.append)
        bridge.open_workspace_requested.connect(lambda w, p: workspaces.append((w, json.loads(p))))
        bridge.telegram_jump_requested.connect(lambda p: jumps.append(json.loads(p)))
        bridge.clipboard_media_watch_toggled.connect(media_watch_toggles.append)
        bridge.queryResultReady.connect(query_results.append)
        bridge.transfer_progress_updated.connect(progress_updates.append)

        try:
            assert isinstance(service.forward_db_handler, ForwardDatabaseConnection)
            assert service._shared_state.forward_metadata_manager is service.forward_metadata_manager
            assert service.ingest_service is not None

            bridge.sync_nav_rail_state(json.dumps({"activePage": "telegram", "transferBadgeCount": 2}))
            assert nav_states == [{"activePage": "telegram", "transferBadgeCount": 2}]

            bridge.open_web_browser_workspace("https://example.com")
            assert workspaces == [("browser", {"url": "https://example.com"})]

            bridge.request_telegram_jump("-100123456", 99)
            assert jumps == [{"chat_id": "-100123456", "msg_id": 99}]

            with patch.object(bridge._settings_manager, "set"):
                bridge.save_setting("clipboardWatchMediaUrls", "true")
            assert media_watch_toggles == [True]

            bridge.get_ingest_tools_status_async("req_tools")
            await asyncio.sleep(0.05)
            assert any(r.get("request_id") == "req_tools" and r["data"]["success"] is True for r in query_results)

            # Verify progress adapter passes web_ingest stage metadata
            adapter = service._create_progress_adapter(bridge._emit_transfer_progress)
            adapter(
                {
                    "task_id": "ing_1",
                    "type": "web_ingest",
                    "ingest_strategy": "ytdlp_mux",
                    "stage": "muxing",
                    "stage_progress": 50,
                    "source_domain": "youtube.com",
                    "file_name": "clip.mp4",
                    "status": "transferring",
                    "progress": 55,
                }
            )
            assert len(progress_updates) == 1
            assert progress_updates[0]["stage"] == "muxing"
            assert progress_updates[0]["ingest_strategy"] == "ytdlp_mux"
            assert progress_updates[0]["source_domain"] == "youtube.com"
        finally:
            bridge.detach()
            await service.close()
