"""Real Windows OS boundary integration tests (subprocess tree, named pipe IPC, keyring, tray)."""

from __future__ import annotations

import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.os_real, pytest.mark.windows_only]


def _wait_for_exit(pid: int, timeout_sec: float = 5.0) -> bool:
    import psutil

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        time.sleep(0.05)
    return not psutil.pid_exists(pid)


class TestWindowsProcessTreeBoundary:
    """Verify Win32 Job Object + tree termination kills both parent and nested descendant processes."""

    def test_terminate_process_tree_reaps_parent_and_grandchild(self, tmp_path: Path):
        from core_app.application.ingest.process_utils import (
            assign_process_to_kill_job,
            terminate_process_tree_sync,
        )

        pid_file = tmp_path / "grandchild.pid"
        parent_code = (
            "import subprocess, sys, time; "
            f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(child.pid)); "
            "time.sleep(60)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", parent_code],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        job_handle = assign_process_to_kill_job(proc.pid)
        try:
            deadline = time.monotonic() + 5.0
            while not pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pid_file.is_file(), "Parent process did not spawn grandchild in time"
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

            killed = terminate_process_tree_sync(proc, job_handle=job_handle)
            job_handle = None
            assert killed is True
            proc.wait(timeout=5)
            assert _wait_for_exit(proc.pid, timeout_sec=5.0)
            assert _wait_for_exit(grandchild_pid, timeout_sec=5.0)
        finally:
            if job_handle is not None:
                terminate_process_tree_sync(proc, job_handle=job_handle)
            elif proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)


class TestWindowsSingleInstanceIpcBoundary:
    """Verify real Windows mutex exclusivity and QLocalServer/Socket OK ACK delivery."""

    def test_mutex_exclusivity_and_named_pipe_roundtrip(self, qapp):
        import json

        from core_app.presentation.native_ui.link_handler import SingleInstanceBridge

        suffix = uuid.uuid4().hex[:10]
        server_name = f"TDrive_OSReal_IPC_{suffix}"
        mutex_name = f"Local\\TDrive_OSReal_Mutex_{suffix}"

        primary = SingleInstanceBridge(server_name=server_name, mutex_name=mutex_name)
        secondary = SingleInstanceBridge(server_name=server_name, mutex_name=mutex_name)
        received: list[str] = []
        primary.ingest_activation_received.connect(lambda payload_json: received.append(payload_json))
        payload = {"action": "ingest", "url": "https://example.com/clip", "title": "demo"}
        proc = None
        try:
            assert primary.acquire_instance_lock() is True
            assert secondary.acquire_instance_lock() is False
            assert primary.start_server() is True

            child_code = (
                "import json, sys; "
                "from core_app.presentation.native_ui.link_handler import SingleInstanceBridge; "
                f"ok = SingleInstanceBridge.try_forward_to_existing(server_name={server_name!r}, "
                f"payload={payload!r}, timeout_ms=2500); "
                "sys.exit(0 if ok else 2)"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + 8.0
            while proc.poll() is None and time.monotonic() < deadline:
                qapp.processEvents()
                time.sleep(0.01)
            qapp.processEvents()

            assert proc.poll() == 0, f"Secondary IPC forwarder failed with exit code {proc.poll()}"
            assert len(received) == 1
            decoded = json.loads(received[0])
            assert decoded["url"] == payload["url"]
            assert decoded["title"] == payload["title"]
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            secondary.close()
            primary.close()


class TestWindowsKeyringBoundary:
    """Verify real OS credential vault roundtrip and clean deletion in an isolated namespace."""

    def test_isolated_keyring_set_get_delete_roundtrip(self):
        import keyring

        service = f"TDrive_OSRealTest_{uuid.uuid4().hex[:12]}"
        account = "smoke_key"
        secret_val = f"val_{uuid.uuid4().hex}"
        try:
            keyring.set_password(service, account, secret_val)
            assert keyring.get_password(service, account) == secret_val
        finally:
            try:
                keyring.delete_password(service, account)
            except keyring.errors.PasswordDeleteError:
                pass
        assert keyring.get_password(service, account) is None


class TestWindowsTrayBoundary:
    """Verify SystemTrayManager constructs, refreshes labels, and cleans up safely."""

    def test_system_tray_manager_lifecycle(self, qapp):
        from core_app.presentation.native_ui.tray_manager import SystemTrayManager

        tray = SystemTrayManager(state_provider=lambda: {"active_uploads": 1, "active_downloads": 0})
        try:
            tray.refresh_labels()
            tray.refresh_state()
            if tray.is_available():
                tray.show()
                qapp.processEvents()
                tray.hide()
        finally:
            tray.cleanup()
            qapp.processEvents()
