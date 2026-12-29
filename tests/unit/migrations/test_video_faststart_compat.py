"""Unit tests for core_app.migrations.video_faststart_compat."""

import pytest

from core_app.migrations import (
    FASTSTART_SIZE_TOLERANCE_BYTES,
    is_faststart_size_close,
    matches_legacy_faststart_file,
)


@pytest.mark.unit
class TestVideoFaststartCompat:
    def test_is_faststart_size_close_boundaries(self):
        assert is_faststart_size_close(0, 100) is False
        assert is_faststart_size_close(100, 0) is False
        assert is_faststart_size_close(1000, 1000 + FASTSTART_SIZE_TOLERANCE_BYTES) is True
        assert is_faststart_size_close(1000, 1000 + FASTSTART_SIZE_TOLERANCE_BYTES + 1) is False
        # Large file uses 1% tolerance
        big = 200 * 1024 * 1024
        assert is_faststart_size_close(big, big + int(big * 0.005)) is True
        assert is_faststart_size_close(big, big + int(big * 0.02)) is False

    def test_matches_legacy_faststart_file_matches_cleans_up_and_backfills(self, tmp_path):
        src = tmp_path / "clip.mp4"
        src.write_bytes(b"orig-video-bytes")
        remuxed = tmp_path / "clip.faststart.mp4"
        remuxed.write_bytes(b"remuxed-video-bytes")

        backfilled = []
        hash_map = {str(src): "h_orig", str(remuxed): "h_remux"}

        matched = matches_legacy_faststart_file(
            str(src),
            {"file_id": 42, "hash": "h_remux", "size": len(b"remuxed-video-bytes"), "source_hash": None},
            auto_faststart_enabled=True,
            to_extended_fn=lambda p: p,
            hash_fn=lambda p: hash_map[p],
            prepare_faststart_fn=lambda _p: str(remuxed),
            inspect_layout_fn=lambda _p: "moov_after_mdat",
            on_matched_source_hash=lambda fid, sh: backfilled.append((fid, sh)),
        )
        assert matched is True
        assert backfilled == [(42, "h_orig")]
        assert not remuxed.exists()

    @pytest.mark.parametrize(
        "ext,enabled,source_hash,layout,remote_size",
        [
            (".mkv", True, None, "moov_after_mdat", 16),
            (".mp4", False, None, "moov_after_mdat", 16),
            (".mp4", True, "already_set", "moov_after_mdat", 16),
            (".mp4", True, None, "faststart", 16),
            (".mp4", True, None, "unknown", 16),
            (".mp4", True, None, "moov_after_mdat", 16 + FASTSTART_SIZE_TOLERANCE_BYTES + 10),
        ],
    )
    def test_matches_legacy_faststart_file_skips_remux_when_ineligible(
        self, tmp_path, ext, enabled, source_hash, layout, remote_size
    ):
        src = tmp_path / f"clip{ext}"
        src.write_bytes(b"0123456789abcdef")
        remux_called = []

        def _fake_remux(_p):
            remux_called.append(True)
            return None

        matched = matches_legacy_faststart_file(
            str(src),
            {"file_id": 7, "hash": "h_remux", "size": remote_size, "source_hash": source_hash},
            auto_faststart_enabled=enabled,
            to_extended_fn=lambda p: p,
            hash_fn=lambda _p: "h_other",
            prepare_faststart_fn=_fake_remux,
            inspect_layout_fn=lambda _p: layout,
        )
        assert matched is False
        assert remux_called == []

    def test_matches_legacy_faststart_file_mismatch_and_remux_none_cleanup(self, tmp_path):
        src = tmp_path / "clip.mp4"
        src.write_bytes(b"orig")
        remuxed = tmp_path / "clip.faststart.mp4"
        remuxed.write_bytes(b"remux")
        backfilled = []

        matched = matches_legacy_faststart_file(
            str(src),
            {"file_id": 9, "hash": "h_expected", "size": 5, "source_hash": None},
            auto_faststart_enabled=True,
            to_extended_fn=lambda p: p,
            hash_fn=lambda _p: "h_different",
            prepare_faststart_fn=lambda _p: str(remuxed),
            inspect_layout_fn=lambda _p: "moov_after_mdat",
            on_matched_source_hash=lambda fid, sh: backfilled.append((fid, sh)),
        )
        assert matched is False
        assert backfilled == []
        assert not remuxed.exists()

        matched_none = matches_legacy_faststart_file(
            str(src),
            {"file_id": 9, "hash": "h_expected", "size": 5, "source_hash": None},
            auto_faststart_enabled=True,
            to_extended_fn=lambda p: p,
            hash_fn=lambda _p: "h_expected",
            prepare_faststart_fn=lambda _p: None,
            inspect_layout_fn=lambda _p: "moov_after_mdat",
        )
        assert matched_none is False
