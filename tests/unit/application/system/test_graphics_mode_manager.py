"""Unit tests for graphics_mode_manager hardware classification, flags, and relaunch helpers."""

import json
import os
from unittest.mock import patch

import pytest

from core_app.application.system import graphics_mode_manager as gmm


pytestmark = pytest.mark.unit


def test_classify_adapters_topologies():
    dual = gmm._classify_adapters(
        [
            {
                "description": "NVIDIA GeForce RTX 4070",
                "vendor_id": 0x10DE,
                "device_id": 0x2786,
                "dedicated_video_memory": 12 * 1024**3,
                "flags": 0,
            },
            {
                "description": "Intel(R) UHD Graphics 770",
                "vendor_id": 0x8086,
                "device_id": 0xA780,
                "dedicated_video_memory": 128 * 1024**2,
                "flags": 0,
            },
            {
                "description": "Microsoft Basic Render Driver",
                "vendor_id": 0x1414,
                "device_id": 0x008C,
                "dedicated_video_memory": 0,
                "flags": 2,
            },
        ]
    )
    assert dual.has_discrete_gpu is True
    assert dual.has_integrated_gpu is True
    assert sum(1 for a in dual.adapters if a.is_software) == 1

    igpu_only = gmm._classify_adapters(
        [
            {
                "description": "AMD Radeon(TM) Graphics",
                "vendor_id": 0x1002,
                "device_id": 0x164C,
                "dedicated_video_memory": 512 * 1024**2,
                "flags": 0,
            }
        ]
    )
    assert igpu_only.has_integrated_gpu is True
    assert igpu_only.has_discrete_gpu is False

    intel_arc_discrete = gmm._classify_adapters(
        [
            {
                "description": "Intel(R) Arc(TM) A770 Graphics",
                "vendor_id": 0x8086,
                "device_id": 0x56A0,
                "dedicated_video_memory": 16 * 1024**3,
                "flags": 0,
            }
        ]
    )
    assert intel_arc_discrete.has_discrete_gpu is True
    assert intel_arc_discrete.has_integrated_gpu is False


def test_resolve_runtime_graphics_profile_all_combinations():
    dual_hw = gmm.GraphicsHardwareInfo(has_integrated_gpu=True, has_discrete_gpu=True)
    igpu_hw = gmm.GraphicsHardwareInfo(has_integrated_gpu=True, has_discrete_gpu=False)
    dgpu_hw = gmm.GraphicsHardwareInfo(has_integrated_gpu=False, has_discrete_gpu=True)

    # Dual GPU: enabled -> dgpu/gpu, disabled -> igpu/igpu
    p_dual_on = gmm.resolve_runtime_graphics_profile(True, hw_info=dual_hw)
    assert p_dual_on.active_backend == "dgpu"
    assert p_dual_on.effects_profile == "gpu"

    p_dual_off = gmm.resolve_runtime_graphics_profile(False, hw_info=dual_hw)
    assert p_dual_off.active_backend == "igpu"
    assert p_dual_off.effects_profile == "igpu"

    # iGPU-only: NEVER auto-upgrade to gpu effects even when toggle is enabled
    p_igpu_on = gmm.resolve_runtime_graphics_profile(True, hw_info=igpu_hw)
    assert p_igpu_on.active_backend == "igpu"
    assert p_igpu_on.effects_profile == "igpu"

    p_igpu_off = gmm.resolve_runtime_graphics_profile(False, hw_info=igpu_hw)
    assert p_igpu_off.active_backend == "igpu"
    assert p_igpu_off.effects_profile == "igpu"

    # dGPU-only: disabled falls back to cpu + igpu effects
    p_dgpu_on = gmm.resolve_runtime_graphics_profile(True, hw_info=dgpu_hw)
    assert p_dgpu_on.active_backend == "dgpu"
    assert p_dgpu_on.effects_profile == "gpu"

    p_dgpu_off = gmm.resolve_runtime_graphics_profile(False, hw_info=dgpu_hw)
    assert p_dgpu_off.active_backend == "cpu"
    assert p_dgpu_off.effects_profile == "igpu"


def test_build_chromium_flags():
    dgpu = gmm.RuntimeGraphicsProfile(True, "dgpu", "gpu", True, True)
    igpu = gmm.RuntimeGraphicsProfile(False, "igpu", "igpu", True, True)
    cpu = gmm.RuntimeGraphicsProfile(False, "cpu", "igpu", False, True)

    flags_dgpu = gmm.build_chromium_flags("--custom-flag", dgpu, is_windows=True)
    assert "--custom-flag" in flags_dgpu
    assert "--disable-direct-composition" in flags_dgpu
    assert "--disable-gpu" not in flags_dgpu

    flags_igpu = gmm.build_chromium_flags("", igpu, is_windows=True)
    assert "--disable-direct-composition" in flags_igpu
    assert "--disable-gpu" not in flags_igpu

    flags_cpu = gmm.build_chromium_flags("", cpu, is_windows=True)
    assert "--disable-direct-composition" in flags_cpu
    assert "--disable-gpu" in flags_cpu


def test_configure_startup_graphics_reads_settings(tmp_path, monkeypatch):
    settings_dir = tmp_path / "file" / "user_data"
    settings_dir.mkdir(parents=True)
    (settings_dir / "settings.json").write_text(
        json.dumps({"gpuRenderingEnabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "")

    dgpu_only = gmm.GraphicsHardwareInfo(has_integrated_gpu=False, has_discrete_gpu=True)
    with patch.object(gmm, "apply_windows_gpu_preference") as mock_pref:
        profile = gmm.configure_startup_graphics(str(tmp_path), hw_info=dgpu_only, sync_registry=True)

    assert profile.active_backend == "cpu"
    assert profile.effects_profile == "igpu"
    mock_pref.assert_called_once_with(use_integrated=False)
    assert "--disable-gpu" in os.environ["QTWEBENGINE_CHROMIUM_FLAGS"]


def test_configure_startup_graphics_dual_gpu_writes_igpu_pref(tmp_path, monkeypatch):
    settings_dir = tmp_path / "file" / "user_data"
    settings_dir.mkdir(parents=True)
    (settings_dir / "settings.json").write_text(
        json.dumps({"gpuRenderingEnabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "")

    dual_hw = gmm.GraphicsHardwareInfo(has_integrated_gpu=True, has_discrete_gpu=True)
    with patch.object(gmm, "apply_windows_gpu_preference") as mock_pref:
        profile = gmm.configure_startup_graphics(str(tmp_path), hw_info=dual_hw, sync_registry=True)

    assert profile.active_backend == "igpu"
    assert profile.effects_profile == "igpu"
    mock_pref.assert_called_once_with(use_integrated=True)
    assert "--disable-gpu" not in os.environ["QTWEBENGINE_CHROMIUM_FLAGS"]


def test_build_relaunch_command_strips_startup_flags(tmp_path):
    script = tmp_path / "main.py"
    script.write_text("# entry", encoding="utf-8")
    exe = tmp_path / "python.exe"
    exe.write_text("", encoding="utf-8")

    with patch.object(gmm.sys, "frozen", False, create=True):
        cmd = gmm.build_relaunch_command(
            argv=["--autostart", "--smoke-test", "--debug"],
            executable_path=str(exe),
            script_path=str(script),
        )
    assert cmd == [str(exe.resolve()), str(script.resolve()), "--debug"]
