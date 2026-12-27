"""Graphics backend selection, DXGI adapter detection, Windows preference sync, and relaunch helpers."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

GPU_PREF_REG_KEY = r"Software\Microsoft\DirectX\UserGpuPreferences"
GPU_PREF_POWER_SAVING = "GpuPreference=1;"

_INTEL_VENDOR_ID = 0x8086
_MICROSOFT_VENDOR_ID = 0x1414
_DXGI_ADAPTER_FLAG_SOFTWARE = 2
_DXGI_ERROR_NOT_FOUND = 0x887A0002
_INTEGRATED_VRAM_THRESHOLD_BYTES = 1024 * 1024 * 1024
_ARC_DISCRETE_VRAM_THRESHOLD_BYTES = 2 * 1024 * 1024 * 1024
_INTEGRATED_NAME_MARKERS: Tuple[str, ...] = (
    "intel",
    "uhd graphics",
    "iris",
    "hd graphics",
    "radeon(tm) graphics",
    "radeon graphics",
    "vega",
    "apu",
)
_STRIP_RELAUNCH_ARGS = {"--autostart", "--smoke-test"}


@dataclass(frozen=True)
class GraphicsAdapterInfo:
    """Normalized metadata for a single DXGI graphics adapter."""

    description: str
    vendor_id: int
    device_id: int
    dedicated_video_memory: int
    is_software: bool
    is_integrated: bool


@dataclass(frozen=True)
class GraphicsHardwareInfo:
    """Summary of integrated and discrete GPU availability on the host machine."""

    has_integrated_gpu: bool
    has_discrete_gpu: bool
    adapters: Tuple[GraphicsAdapterInfo, ...] = ()


@dataclass(frozen=True)
class RuntimeGraphicsProfile:
    """Resolved rendering backend and locked visual effects profile for the current process."""

    gpu_rendering_enabled: bool
    active_backend: str  # "dgpu" | "igpu" | "cpu"
    effects_profile: str  # "gpu" | "igpu"
    has_integrated_gpu: bool
    has_discrete_gpu: bool

    def to_dict(self) -> Dict[str, object]:
        """Serialize runtime profile fields for the QWebChannel bridge."""
        return {
            "gpu_rendering_enabled": bool(self.gpu_rendering_enabled),
            "active_backend": self.active_backend,
            "effects_profile": self.effects_profile,
            "has_integrated_gpu": bool(self.has_integrated_gpu),
            "has_discrete_gpu": bool(self.has_discrete_gpu),
        }


_ACTIVE_RUNTIME_PROFILE: Optional[RuntimeGraphicsProfile] = None


def _is_integrated_adapter(description: str, vendor_id: int, dedicated_video_memory: int) -> bool:
    """Heuristic classifier distinguishing integrated GPUs from discrete GPUs."""
    desc_lower = (description or "").strip().lower()
    if vendor_id == _INTEL_VENDOR_ID:
        # Intel Arc discrete GPUs carry substantial dedicated VRAM alongside "arc" in their name.
        if "arc" in desc_lower and dedicated_video_memory >= _ARC_DISCRETE_VRAM_THRESHOLD_BYTES:
            return False
        return True
    if dedicated_video_memory <= _INTEGRATED_VRAM_THRESHOLD_BYTES and any(
        marker in desc_lower for marker in _INTEGRATED_NAME_MARKERS
    ):
        return True
    return False


def _classify_adapters(raw_adapters: Sequence[Dict[str, Any]]) -> GraphicsHardwareInfo:
    """Classify raw DXGI adapter descriptors into hardware capabilities."""
    adapters: List[GraphicsAdapterInfo] = []
    has_igpu = False
    has_dgpu = False

    for raw in raw_adapters:
        description = str(raw.get("description") or "").strip()
        vendor_id = int(raw.get("vendor_id") or 0)
        device_id = int(raw.get("device_id") or 0)
        dedicated_vram = int(raw.get("dedicated_video_memory") or 0)
        flags = int(raw.get("flags") or 0)
        is_software = bool(flags & _DXGI_ADAPTER_FLAG_SOFTWARE) or vendor_id == _MICROSOFT_VENDOR_ID
        if is_software:
            adapters.append(
                GraphicsAdapterInfo(
                    description=description,
                    vendor_id=vendor_id,
                    device_id=device_id,
                    dedicated_video_memory=dedicated_vram,
                    is_software=True,
                    is_integrated=False,
                )
            )
            continue

        is_integrated = _is_integrated_adapter(description, vendor_id, dedicated_vram)
        if is_integrated:
            has_igpu = True
        else:
            has_dgpu = True

        adapters.append(
            GraphicsAdapterInfo(
                description=description,
                vendor_id=vendor_id,
                device_id=device_id,
                dedicated_video_memory=dedicated_vram,
                is_software=False,
                is_integrated=is_integrated,
            )
        )

    return GraphicsHardwareInfo(
        has_integrated_gpu=has_igpu,
        has_discrete_gpu=has_dgpu,
        adapters=tuple(adapters),
    )


def _enumerate_windows_dxgi_adapters() -> List[Dict[str, object]]:
    """Enumerate DXGI adapters via dxgi.dll without importing Qt or third-party packages."""
    if sys.platform != "win32":
        return []

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _LUID(ctypes.Structure):
        _fields_ = [
            ("LowPart", ctypes.c_uint32),
            ("HighPart", ctypes.c_int32),
        ]

    class _DXGI_ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", ctypes.c_wchar * 128),
            ("VendorId", ctypes.c_uint32),
            ("DeviceId", ctypes.c_uint32),
            ("SubSysId", ctypes.c_uint32),
            ("Revision", ctypes.c_uint32),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", _LUID),
            ("Flags", ctypes.c_uint32),
        ]

    # IID_IDXGIFactory1 = {770aae78-f26f-4dba-a829-253c83d1b387}
    iid_factory1 = _GUID(
        0x770AAE78,
        0xF26F,
        0x4DBA,
        (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
    )

    dxgi = ctypes.windll.dxgi
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long

    factory_ptr = ctypes.c_void_p()
    hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid_factory1), ctypes.byref(factory_ptr))
    if hr != 0 or not factory_ptr.value:
        return []

    release_proto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    enum_adapters1_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
    )
    get_desc1_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_DXGI_ADAPTER_DESC1)
    )

    results: List[Dict[str, object]] = []
    try:
        factory_vtable = ctypes.cast(
            ctypes.cast(factory_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
            ctypes.POINTER(ctypes.c_void_p),
        )
        enum_adapters1 = enum_adapters1_proto(factory_vtable[12])

        idx = 0
        while idx < 16:
            adapter_ptr = ctypes.c_void_p()
            hr_enum = enum_adapters1(factory_ptr, idx, ctypes.byref(adapter_ptr))
            if (hr_enum & 0xFFFFFFFF) == _DXGI_ERROR_NOT_FOUND:
                break
            if hr_enum != 0 or not adapter_ptr.value:
                break

            try:
                adapter_vtable = ctypes.cast(
                    ctypes.cast(adapter_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                get_desc1 = get_desc1_proto(adapter_vtable[10])

                desc = _DXGI_ADAPTER_DESC1()
                if get_desc1(adapter_ptr, ctypes.byref(desc)) == 0:
                    results.append(
                        {
                            "description": desc.Description,
                            "vendor_id": desc.VendorId,
                            "device_id": desc.DeviceId,
                            "dedicated_video_memory": desc.DedicatedVideoMemory,
                            "flags": desc.Flags,
                        }
                    )
            finally:
                try:
                    adapter_vtable = ctypes.cast(
                        ctypes.cast(adapter_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                        ctypes.POINTER(ctypes.c_void_p),
                    )
                    release_proto(adapter_vtable[2])(adapter_ptr)
                except Exception:
                    pass
            idx += 1
    finally:
        try:
            factory_vtable = ctypes.cast(
                ctypes.cast(factory_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                ctypes.POINTER(ctypes.c_void_p),
            )
            release_proto(factory_vtable[2])(factory_ptr)
        except Exception:
            pass

    return results


def detect_graphics_hardware() -> GraphicsHardwareInfo:
    """Detect available integrated and discrete GPU adapters on the current host."""
    if sys.platform != "win32":
        return GraphicsHardwareInfo(has_integrated_gpu=False, has_discrete_gpu=False, adapters=())
    try:
        raw_adapters = _enumerate_windows_dxgi_adapters()
        return _classify_adapters(raw_adapters)
    except Exception as exc:
        logger.warning("Failed to enumerate DXGI graphics adapters: %s", exc)
        return GraphicsHardwareInfo(has_integrated_gpu=False, has_discrete_gpu=False, adapters=())


def resolve_gpu_preference_targets(executable_path: Optional[str] = None) -> List[str]:
    """Return deduplicated absolute paths for both the app executable and QtWebEngineProcess.exe."""
    candidates: List[Path] = []
    exe_path = Path(executable_path or sys.executable).resolve()
    candidates.append(exe_path)

    # Locate QtWebEngineProcess.exe without importing PySide6 so flags can be configured before Qt loads.
    if getattr(sys, "frozen", False):
        candidates.append(exe_path.parent / "_internal" / "PySide6" / "QtWebEngineProcess.exe")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "PySide6" / "QtWebEngineProcess.exe")
    else:
        try:
            spec = importlib.util.find_spec("PySide6")
            if spec is not None and spec.origin:
                candidates.append(Path(spec.origin).resolve().parent / "QtWebEngineProcess.exe")
        except Exception as exc:
            logger.debug("Could not inspect PySide6 spec for QtWebEngineProcess.exe: %s", exc)

    seen = set()
    targets: List[str] = []
    for path in candidates:
        norm = str(path)
        key = norm.lower()
        if key in seen:
            continue
        if path == exe_path or path.is_file():
            seen.add(key)
            targets.append(norm)
    return targets


def apply_windows_gpu_preference(
    use_integrated: bool,
    executable_path: Optional[str] = None,
    targets: Optional[Sequence[str]] = None,
) -> bool:
    """Write or clear Windows HKCU Power Saving (iGPU) preference for TDrive executables."""
    if sys.platform != "win32":
        return False

    target_paths = list(targets) if targets is not None else resolve_gpu_preference_targets(executable_path)
    if not target_paths:
        return False

    try:
        import winreg

        if use_integrated:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, GPU_PREF_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
                for target in target_paths:
                    winreg.SetValueEx(key, target, 0, winreg.REG_SZ, GPU_PREF_POWER_SAVING)
            logger.info("Set Windows iGPU preference (%s) for %d target(s).", GPU_PREF_POWER_SAVING, len(target_paths))
            return True

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GPU_PREF_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
                for target in target_paths:
                    try:
                        winreg.DeleteValue(key, target)
                    except FileNotFoundError:
                        pass
            logger.info("Cleared Windows iGPU preference for %d target(s).", len(target_paths))
        except FileNotFoundError:
            pass
        return True
    except OSError as exc:
        logger.warning("Failed to update Windows GPU preference registry key: %s", exc)
        return False


def resolve_runtime_graphics_profile(
    gpu_rendering_enabled: bool,
    hw_info: Optional[GraphicsHardwareInfo] = None,
) -> RuntimeGraphicsProfile:
    """Resolve the active rendering backend and one-way visual effects profile."""
    enabled = bool(gpu_rendering_enabled)
    hw = hw_info if hw_info is not None else detect_graphics_hardware()

    if not enabled:
        if hw.has_integrated_gpu:
            active_backend = "igpu"
        else:
            active_backend = "cpu"
        effects_profile = "igpu"
    else:
        # Never auto-upgrade to full GPU effects on integrated-only systems.
        if hw.has_integrated_gpu and not hw.has_discrete_gpu:
            active_backend = "igpu"
            effects_profile = "igpu"
        else:
            active_backend = "dgpu"
            effects_profile = "gpu"

    return RuntimeGraphicsProfile(
        gpu_rendering_enabled=enabled,
        active_backend=active_backend,
        effects_profile=effects_profile,
        has_integrated_gpu=hw.has_integrated_gpu,
        has_discrete_gpu=hw.has_discrete_gpu,
    )


def _normalize_startup_bool(value: object, default: bool = True) -> bool:
    """Normalize persisted JSON bool or string representation for startup reads."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    if isinstance(value, int):
        return bool(value)
    return default


def read_startup_gpu_rendering_enabled(app_root: str) -> bool:
    """Read gpuRenderingEnabled directly from settings.json before Qt initializes."""
    settings_path = Path(app_root) / "file" / "user_data" / "settings.json"
    if not settings_path.is_file():
        return True
    try:
        with settings_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and "gpuRenderingEnabled" in data:
            return _normalize_startup_bool(data.get("gpuRenderingEnabled"), default=True)
    except Exception as exc:
        logger.debug("Failed reading startup gpuRenderingEnabled from %s: %s", settings_path, exc)
    return True


def build_chromium_flags(
    existing_flags: str,
    profile: RuntimeGraphicsProfile,
    is_windows: bool = True,
) -> str:
    """Compose QTWEBENGINE_CHROMIUM_FLAGS preserving DWM mitigation and CPU fallback flags."""
    flags = [tok for tok in (existing_flags or "").split() if tok]
    if is_windows and "--disable-direct-composition" not in flags:
        flags.append("--disable-direct-composition")
    if profile.active_backend == "cpu":
        if "--disable-gpu" not in flags:
            flags.append("--disable-gpu")
    return " ".join(flags)


def configure_startup_graphics(
    app_root: str,
    hw_info: Optional[GraphicsHardwareInfo] = None,
    sync_registry: bool = True,
) -> RuntimeGraphicsProfile:
    """Configure Windows GPU preference and Chromium flags before QApplication initializes."""
    global _ACTIVE_RUNTIME_PROFILE
    gpu_rendering_enabled = read_startup_gpu_rendering_enabled(app_root)
    profile = resolve_runtime_graphics_profile(gpu_rendering_enabled, hw_info=hw_info)

    if sync_registry:
        apply_windows_gpu_preference(use_integrated=(not gpu_rendering_enabled and profile.has_integrated_gpu))

    existing_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = build_chromium_flags(
        existing_flags,
        profile,
        is_windows=(sys.platform == "win32"),
    )
    _ACTIVE_RUNTIME_PROFILE = profile
    return profile


def get_active_graphics_profile() -> RuntimeGraphicsProfile:
    """Return the cached startup graphics profile, resolving lazily if unset."""
    global _ACTIVE_RUNTIME_PROFILE
    if _ACTIVE_RUNTIME_PROFILE is None:
        _ACTIVE_RUNTIME_PROFILE = resolve_runtime_graphics_profile(True)
    return _ACTIVE_RUNTIME_PROFILE


def build_relaunch_command(
    argv: Optional[Sequence[str]] = None,
    executable_path: Optional[str] = None,
    script_path: Optional[str] = None,
) -> List[str]:
    """Build the command list used to relaunch TDrive cleanly after shutdown."""
    raw_args = list(argv) if argv is not None else list(sys.argv[1:])
    filtered_args = [arg for arg in raw_args if str(arg).strip().lower() not in _STRIP_RELAUNCH_ARGS]
    exe = str(Path(executable_path or sys.executable).resolve())

    if getattr(sys, "frozen", False):
        return [exe, *filtered_args]

    entry_script = (
        Path(script_path).resolve()
        if script_path
        else (Path(__file__).resolve().parents[3] / "main.py")
    )
    return [exe, str(entry_script), *filtered_args]


def relaunch_application(argv: Optional[Sequence[str]] = None) -> bool:
    """Spawn a detached instance of TDrive after the current process releases its lock."""
    try:
        cmd = build_relaunch_command(argv=argv)
        cwd = str(Path(cmd[0]).parent if getattr(sys, "frozen", False) else Path(cmd[1]).parent)
        creationflags = 0
        if sys.platform == "win32":
            detached_flag = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            new_group_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            creationflags = detached_flag | new_group_flag
        subprocess.Popen(cmd, cwd=cwd, close_fds=True, creationflags=creationflags)
        logger.info("Relaunched TDrive cleanly: %s", cmd)
        return True
    except Exception as exc:
        logger.error("Failed to relaunch TDrive: %s", exc, exc_info=True)
        return False
