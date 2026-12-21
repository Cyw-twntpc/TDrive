"""Build script for TDrive PyInstaller Onedir package and Inno Setup 6 installer."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core_app.core.app_info import APP_VERSION, VENDOR_COMPONENTS, get_vendor_download_url  # noqa: E402


def compute_sha256(file_path: Path) -> str:
    """Return lowercase hex SHA-256 digest of file_path."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest().lower()


def find_iscc(explicit_path: str = "") -> Path | None:
    """Locate Inno Setup compiler (ISCC.exe) on Windows."""
    if explicit_path:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    which_hit = shutil.which("iscc") or shutil.which("ISCC")
    if which_hit:
        return Path(which_hit)

    candidates = []
    for folder_name in ("Inno Setup 7", "Inno Setup 6"):
        candidates.extend([
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / folder_name / "ISCC.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / folder_name / "ISCC.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / folder_name / "ISCC.exe",
        ])

    if sys.platform == "win32":
        try:
            import winreg
            uninstall_roots = [
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            ]
            for hive, subkey in uninstall_roots:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        idx = 0
                        while True:
                            try:
                                name = winreg.EnumKey(key, idx)
                                idx += 1
                            except OSError:
                                break
                            if "inno setup" not in name.lower():
                                continue
                            try:
                                with winreg.OpenKey(key, name) as app_key:
                                    loc, _ = winreg.QueryValueEx(app_key, "InstallLocation")
                                    if loc:
                                        candidates.append(Path(loc) / "ISCC.exe")
                            except OSError:
                                pass
                except OSError:
                    pass
        except ImportError:
            pass

    for path in candidates:
        if path.is_file():
            return path
    return None


def run_pyinstaller() -> Path:
    """Run PyInstaller Onedir build using TDrive.spec and verify vendor payloads are excluded."""
    cmd = [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "TDrive.spec"]
    print(f"[build] Running: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=ROOT_DIR, check=True)

    dist_dir = ROOT_DIR / "dist" / "TDrive"
    exe_path = dist_dir / "TDrive.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected PyInstaller output executable not found: {exe_path}")

    # Verify heavy vendor directories/archives were NOT bundled into dist/TDrive
    internal_vendor = dist_dir / "_internal" / "core_app" / "vendor"
    if internal_vendor.exists():
        leaked = [p.name for p in internal_vendor.iterdir()]
        if leaked:
            raise RuntimeError(f"Unexpected vendor payloads bundled in Onedir output: {leaked}")

    print(f"[build] PyInstaller Onedir build verified at {dist_dir}")
    return dist_dir


def generate_vendor_checksums(out_dir: Path) -> Path | None:
    """Generate SHA256SUMS.txt for local core_app/vendor/*.zip archives to upload to runtime-assets."""
    vendor_dir = ROOT_DIR / "core_app" / "vendor"
    lines = []
    for spec in VENDOR_COMPONENTS.values():
        archive_path = vendor_dir / spec["archive_name"]
        if archive_path.is_file():
            sha = compute_sha256(archive_path)
            lines.append(f"{sha}  {archive_path.name}")
    if not lines:
        print("[build] No local vendor .zip archives found to checksum.")
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    sums_path = out_dir / "runtime-assets-SHA256SUMS.txt"
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[build] Generated vendor checksums: {sums_path}")
    return sums_path


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def get_inno_vendor_defines() -> list[str]:
    """Build validated /D flags so Inno Setup inherits vendor URLs and hashes from app_info."""
    mapping = (
        ("vlc", "VlcUrl", "VlcSha256"),
        ("ffmpeg", "FfmpegUrl", "FfmpegSha256"),
        ("LibreOffice", "LibreOfficeUrl", "LibreOfficeSha256"),
    )
    defines: list[str] = []
    for comp_id, url_key, sha_key in mapping:
        spec = VENDOR_COMPONENTS.get(comp_id)
        if not spec:
            raise ValueError(f"Missing vendor component spec in app_info: {comp_id}")
        sha = str(spec.get("sha256") or "").strip().lower()
        if not _SHA256_RE.fullmatch(sha):
            raise ValueError(f"Invalid SHA-256 checksum for vendor component {comp_id}: {sha!r}")
        url = get_vendor_download_url(comp_id)
        defines.append(f"/D{url_key}={url}")
        defines.append(f"/D{sha_key}={sha}")
    return defines


def run_inno_setup(iscc_path: Path) -> Path:
    """Compile installer/TDrive.iss with ISCC.exe and write SHA256SUMS.txt for the installer."""
    iss_file = ROOT_DIR / "installer" / "TDrive.iss"
    cmd = [
        str(iscc_path),
        f"/DMyAppVersion={APP_VERSION}",
        *get_inno_vendor_defines(),
        str(iss_file),
    ]
    print(f"[build] Compiling installer: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=ROOT_DIR, check=True)

    installer_dir = ROOT_DIR / "dist" / "installer"
    setup_exe = installer_dir / f"TDrive-Setup-{APP_VERSION}.exe"
    if not setup_exe.is_file():
        raise FileNotFoundError(f"Expected Inno Setup output not found: {setup_exe}")

    sha = compute_sha256(setup_exe)
    sums_path = installer_dir / "SHA256SUMS.txt"
    sums_path.write_text(f"{sha}  {setup_exe.name}\n", encoding="utf-8")
    print(f"[build] Installer compiled: {setup_exe}")
    print(f"[build] Installer SHA-256: {sha}")
    return setup_exe


def main() -> int:
    parser = argparse.ArgumentParser(description="Build TDrive Onedir bundle and Inno Setup installer.")
    parser.add_argument("--skip-pyinstaller", action="store_true", help="Skip PyInstaller Onedir step.")
    parser.add_argument("--skip-inno", action="store_true", help="Skip Inno Setup compilation step.")
    parser.add_argument("--iscc", default="", help="Explicit path to ISCC.exe.")
    parser.add_argument(
        "--generate-vendor-checksums",
        action="store_true",
        help="Generate runtime-assets-SHA256SUMS.txt from core_app/vendor/*.zip.",
    )
    args = parser.parse_args()

    if not args.skip_pyinstaller:
        run_pyinstaller()

    installer_dir = ROOT_DIR / "dist" / "installer"
    if args.generate_vendor_checksums:
        generate_vendor_checksums(installer_dir)

    if not args.skip_inno:
        iscc = find_iscc(args.iscc)
        if iscc is None:
            print(
                "[build] Inno Setup 6 (ISCC.exe) not found. "
                "Install Inno Setup 6 or pass --iscc <path> / --skip-inno.",
                file=sys.stderr,
            )
            return 2
        run_inno_setup(iscc)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
