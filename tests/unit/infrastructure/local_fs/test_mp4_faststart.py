"""Unit tests for MP4 moov layout inspection and upload-time faststart remuxing."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core_app.infrastructure.local_fs import mp4_faststart as fs


def _box(box_type: str, payload: bytes, *, large: bool = False) -> bytes:
    if large:
        size = 16 + len(payload)
        return (1).to_bytes(4, "big") + box_type.encode("ascii") + size.to_bytes(8, "big") + payload
    size = 8 + len(payload)
    return size.to_bytes(4, "big") + box_type.encode("ascii") + payload


def _faststart_bytes() -> bytes:
    return _box("ftyp", b"isom0000") + _box("moov", b"moovdata") + _box("mdat", b"m" * 16)


def _moov_after_mdat_bytes() -> bytes:
    return _box("ftyp", b"isom0000") + _box("mdat", b"m" * 16) + _box("moov", b"moovdata")


def test_inspect_mp4_moov_layout_buffer_and_file(tmp_path: Path):
    assert fs.inspect_mp4_moov_layout(_faststart_bytes()) == "faststart"
    assert fs.inspect_mp4_moov_layout(_moov_after_mdat_bytes()) == "moov_after_mdat"

    fast_file = tmp_path / "fast.mp4"
    fast_file.write_bytes(_faststart_bytes())
    assert fs.inspect_mp4_moov_layout(str(fast_file)) == "faststart"

    slow_file = tmp_path / "slow.mp4"
    slow_file.write_bytes(_moov_after_mdat_bytes())
    assert fs.inspect_mp4_moov_layout(str(slow_file)) == "moov_after_mdat"

    large_mdat = tmp_path / "large.mov"
    large_mdat.write_bytes(_box("ftyp", b"qt  ") + _box("mdat", b"x" * 8, large=True) + _box("moov", b"moov"))
    assert fs.inspect_mp4_moov_layout(str(large_mdat)) == "moov_after_mdat"


def test_inspect_mp4_moov_layout_truncated_and_non_mp4():
    full = _moov_after_mdat_bytes()
    assert fs.inspect_mp4_moov_layout(full[:20]) == "unknown"
    assert fs.inspect_mp4_moov_layout(b"not an mp4 file at all") == "unknown"
    assert fs.inspect_mp4_moov_layout(b"") == "unknown"
    assert fs.inspect_mp4_moov_layout(12345) == "unknown"


def test_prepare_faststart_success_and_temp_layout(tmp_path: Path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(_moov_after_mdat_bytes())
    temp_dir = tmp_path / "out"
    temp_dir.mkdir()

    def fake_run(cmd, **_kwargs):
        out_path = cmd[-1]
        Path(out_path).write_bytes(_faststart_bytes())
        return SimpleNamespace(returncode=0)

    with (
        patch(
            "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
            return_value="ffmpeg.exe",
        ),
        patch.object(fs.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)),
        patch.object(fs.subprocess, "run", side_effect=fake_run) as mock_run,
    ):
        out_path = fs.prepare_faststart_upload_file(str(source), temp_dir=str(temp_dir))

    try:
        assert out_path is not None
        assert Path(out_path).exists()
        assert fs.inspect_mp4_moov_layout(out_path) == "faststart"
        assert "-map" in mock_run.call_args.args[0]
        assert out_path in mock_run.call_args.args[0]
        assert source.read_bytes() == _moov_after_mdat_bytes()
    finally:
        if out_path:
            Path(out_path).unlink(missing_ok=True)


def test_prepare_faststart_retries_without_map_zero(tmp_path: Path):
    source = tmp_path / "clip.mov"
    source.write_bytes(_moov_after_mdat_bytes())
    temp_dir = tmp_path / "out"
    temp_dir.mkdir()
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if "-map" in cmd:
            return SimpleNamespace(returncode=1)
        Path(cmd[-1]).write_bytes(_faststart_bytes())
        return SimpleNamespace(returncode=0)

    with (
        patch(
            "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
            return_value="ffmpeg.exe",
        ),
        patch.object(fs.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)),
        patch.object(fs.subprocess, "run", side_effect=fake_run),
    ):
        out_path = fs.prepare_faststart_upload_file(str(source), temp_dir=str(temp_dir))

    try:
        assert out_path is not None
        assert len(calls) == 2
        assert "-map" in calls[0]
        assert "-map" not in calls[1]
    finally:
        if out_path:
            Path(out_path).unlink(missing_ok=True)


def test_prepare_faststart_skips_non_eligible_or_no_ffmpeg(tmp_path: Path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(_moov_after_mdat_bytes())
    with patch.object(fs.subprocess, "run") as mock_run:
        assert fs.prepare_faststart_upload_file(str(tmp_path / "note.txt")) is None
        mock_run.assert_not_called()

    with (
        patch(
            "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
            return_value=None,
        ),
        patch.object(fs.subprocess, "run") as mock_run,
    ):
        assert fs.prepare_faststart_upload_file(str(source)) is None
        mock_run.assert_not_called()

    fast = tmp_path / "fast.mp4"
    fast.write_bytes(_faststart_bytes())
    with (
        patch(
            "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
            return_value="ffmpeg.exe",
        ),
        patch.object(fs.subprocess, "run") as mock_run,
    ):
        assert fs.prepare_faststart_upload_file(str(fast)) is None
        mock_run.assert_not_called()


def test_prepare_faststart_low_disk_and_failed_exit_cleanup(tmp_path: Path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(_moov_after_mdat_bytes())
    temp_dir = tmp_path / "out"
    temp_dir.mkdir()

    with (
        patch(
            "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
            return_value="ffmpeg.exe",
        ),
        patch.object(fs.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
        patch.object(fs.subprocess, "run") as mock_run,
    ):
        assert fs.prepare_faststart_upload_file(str(source), temp_dir=str(temp_dir)) is None
        mock_run.assert_not_called()

    with (
        patch(
            "core_app.application.file_system.thumbnail.video_generator._resolve_managed_ffmpeg_exe",
            return_value="ffmpeg.exe",
        ),
        patch.object(fs.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)),
        patch.object(fs.subprocess, "run", return_value=SimpleNamespace(returncode=1)),
    ):
        assert fs.prepare_faststart_upload_file(str(source), temp_dir=str(temp_dir)) is None

    assert list(temp_dir.glob("*")) == []
