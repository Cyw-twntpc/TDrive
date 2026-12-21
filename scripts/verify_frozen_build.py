"""Verify a PyInstaller onedir TDrive build by running its bundled --smoke-test in isolation."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]


def verify_frozen_build(dist_dir: Path, *, timeout_sec: float = 60.0) -> int:
    """Validate layout invariants and execute TDrive.exe --smoke-test from an isolated temp copy."""
    exe_path = dist_dir / "TDrive.exe"
    if not exe_path.is_file():
        print(f"ERROR: Missing frozen executable: {exe_path}", file=sys.stderr)
        return 1

    expected_version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    bundled_version_path = dist_dir / "_internal" / "VERSION"
    if not bundled_version_path.is_file():
        print(f"ERROR: Missing bundled VERSION file: {bundled_version_path}", file=sys.stderr)
        return 1
    bundled_version = bundled_version_path.read_text(encoding="utf-8").strip()
    if bundled_version != expected_version:
        print(
            f"ERROR: Bundled VERSION mismatch (expected={expected_version}, got={bundled_version})",
            file=sys.stderr,
        )
        return 1

    leaked_vendor_dir = dist_dir / "_internal" / "core_app" / "vendor"
    if leaked_vendor_dir.exists():
        leaked = [p for p in leaked_vendor_dir.rglob("*") if p.is_file()]
        if leaked:
            print(f"ERROR: Found leaked vendor assets in frozen bundle: {leaked[:5]}", file=sys.stderr)
            return 1

    with tempfile.TemporaryDirectory(prefix="tdrive_frozen_smoke_") as tmp_root:
        tmp_path = Path(tmp_root)
        copied_dist = tmp_path / "TDrive"
        isolated_localappdata = tmp_path / "localappdata"
        isolated_localappdata.mkdir(parents=True, exist_ok=True)
        shutil.copytree(dist_dir, copied_dist)

        env = os.environ.copy()
        env["LOCALAPPDATA"] = str(isolated_localappdata)
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = "--no-sandbox --disable-gpu"

        proc = subprocess.run(
            [str(copied_dist / "TDrive.exe"), "--smoke-test"],
            cwd=str(copied_dist),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        print(proc.stdout.strip())
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)

        expected_marker = f"TDRIVE_SMOKE_OK version={expected_version} frozen=True"
        if proc.returncode != 0 or expected_marker not in proc.stdout:
            print(
                f"ERROR: Frozen smoke test failed (rc={proc.returncode}, expected={expected_marker!r})",
                file=sys.stderr,
            )
            return 1

    print(f"Verified frozen build OK: {exe_path} (v{expected_version})")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify a PyInstaller onedir TDrive build.")
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=REPO_ROOT / "dist" / "TDrive",
        help="Path to the PyInstaller onedir output directory.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Timeout in seconds for --smoke-test execution.",
    )
    args = parser.parse_args()
    raise SystemExit(verify_frozen_build(args.dist_dir, timeout_sec=args.timeout))


if __name__ == "__main__":
    main()
