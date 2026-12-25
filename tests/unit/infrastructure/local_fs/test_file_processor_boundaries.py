"""High-precision boundary tests for file_processor derived from cosmic-ray survivors."""

from __future__ import annotations

from pathlib import Path

import pytest

from core_app.core import crypto_handler as cr
from core_app.infrastructure.local_fs import file_processor as fp


class TestChunkSizeAndCompletedPartsBytes:
    """Pin exact 8 MiB chunk size and every branch of compute_completed_parts_bytes."""

    def test_chunk_size_is_exact_8_mib(self):
        assert fp.CHUNK_SIZE == 8 * 1024 * 1024

    @pytest.mark.parametrize(
        ("completed", "total_size", "chunk_size", "expected"),
        [
            ([], 100, 10, 0),
            ([1], 100, 0, 0),
            ([1], 100, -5, 0),
            ([1, 2], None, 10, 20),
            ([1, 1, 2], None, 10, 20),
            ([0, -1, True, "bad"], 100, 10, 0),
            ([1], 0, 10, 0),
            ([1], -10, 10, 0),
            # Exact multiple: total_parts=3, last_chunk_size=10
            ([1, 3], 30, 10, 20),
            ([1, 2, 3], 30, 10, 30),
            # Partial last chunk: total_parts=3 (10, 10, 5)
            ([1], 25, 10, 10),
            ([2], 25, 10, 10),
            ([3], 25, 10, 5),
            ([1, 2, 3], 25, 10, 25),
            # Tuple/dict part entries: first element of tuple must be part_num
            ([(1, 999), (3, 888)], 25, 10, 15),
            ([{"part_num": 2}, {"part_num": 3}], 25, 10, 15),
            # Out-of-range part ignored
            ([4, 99], 25, 10, 0),
            ([2], 11, 10, 1),
        ],
    )
    def test_compute_completed_parts_bytes_boundaries(self, completed, total_size, chunk_size, expected):
        assert fp.compute_completed_parts_bytes(completed, total_size=total_size, chunk_size=chunk_size) == expected


class TestStreamSplitAndPrepareDownloadBoundaries:
    """Verify multi-chunk resume seeking, empty files, and pre-allocation edge cases."""

    def test_stream_split_skips_completed_parts_with_relative_seek(self, tmp_path: Path):
        data_file = tmp_path / "multi.bin"
        chunk1 = b"A" * fp.CHUNK_SIZE
        chunk2 = b"B" * fp.CHUNK_SIZE
        chunk3 = b"C" * 123
        data_file.write_bytes(chunk1 + chunk2 + chunk3)
        key = cr.generate_key("pw", "salt")

        # Skip parts 1 and 2; part 3 must decrypt strictly to chunk3 (catches SEEK_SET vs SEEK_CUR!).
        yielded = list(fp.stream_split_and_encrypt(str(data_file), key, completed_parts={1, 2}))
        assert [p for p, _ in yielded] == [3]
        assert cr.decrypt(yielded[0][1], key) == chunk3

    def test_stream_split_empty_file_yields_single_empty_chunk(self, tmp_path: Path):
        empty_file = tmp_path / "empty.bin"
        empty_file.write_bytes(b"")
        key = cr.generate_key("pw", "salt")

        yielded = list(fp.stream_split_and_encrypt(str(empty_file), key))
        assert len(yielded) == 1
        assert yielded[0][0] == 1
        assert cr.decrypt(yielded[0][1], key) == b""

    def test_stream_split_subblock_encrypts_selected_parts_only(self, tmp_path: Path):
        data_file = tmp_path / "clip.mp4"
        data = b"0123456789abcdefghijKLMNO"
        data_file.write_bytes(data)
        key = cr.generate_key("pw", "salt")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(fp, "CHUNK_SIZE", 10)
            yielded = list(
                fp.stream_split_and_encrypt(
                    str(data_file), key, subblock_part_nums={1, 3}
                )
            )
        assert [p for p, _ in yielded] == [1, 2, 3]
        by_part = dict(yielded)
        assert cr.is_subblocked_payload(by_part[1]) is True
        assert cr.is_subblocked_payload(by_part[2]) is False
        assert cr.is_subblocked_payload(by_part[3]) is True
        assert cr.decrypt(by_part[1], key) + cr.decrypt(by_part[2], key) + cr.decrypt(by_part[3], key) == data

    def test_prepare_download_file_sizes_and_mismatch_reset(self, tmp_path: Path):
        # size=1 must allocate exactly 1 byte (catches expected_size > 1 mutation)
        single_byte = tmp_path / "one.bin"
        fp.prepare_download_file(str(single_byte), 1)
        assert single_byte.stat().st_size == 1

        # size=0 creates empty file
        zero_byte = tmp_path / "zero.bin"
        fp.prepare_download_file(str(zero_byte), 0)
        assert zero_byte.stat().st_size == 0

        # Existing file with matching size is preserved intact for resume
        resume_file = tmp_path / "resume.bin"
        resume_file.write_bytes(b"HELLO")
        fp.prepare_download_file(str(resume_file), 5)
        assert resume_file.read_bytes() == b"HELLO"

        # Existing file larger than expected_size must reset to expected_size (catches >= mutation)
        larger_file = tmp_path / "larger.bin"
        larger_file.write_bytes(b"X" * 100)
        fp.prepare_download_file(str(larger_file), 20)
        assert larger_file.stat().st_size == 20


class TestVideoSubblockPartSelection:
    """Verify which chunks of uploaded video files use 512 KB sub-block framing."""

    def test_resolve_video_subblock_parts_multi_chunk_video(self):
        assert fp.resolve_video_subblock_parts("clip.MP4", fp.CHUNK_SIZE * 3 + 17) == {1, 4}
        assert fp.resolve_video_subblock_parts("clip.mov", fp.CHUNK_SIZE * 2) == {1, 2}

    def test_resolve_video_subblock_parts_single_chunk_video(self):
        assert fp.resolve_video_subblock_parts("clip.m4v", 1024) == {1}
        assert fp.resolve_video_subblock_parts("clip.mkv", fp.CHUNK_SIZE) == {1}

    def test_resolve_video_subblock_parts_skips_empty_and_non_video(self):
        assert fp.resolve_video_subblock_parts("clip.mp4", 0) == set()
        assert fp.resolve_video_subblock_parts("clip.m4a", fp.CHUNK_SIZE * 2) == set()
        assert fp.resolve_video_subblock_parts("song.mp3", fp.CHUNK_SIZE * 2) == set()


class TestSanitizeAndPathSafetyBoundaries:
    """Verify reserved Windows names (COM1/LPT1), traversal rejection, and reserved_paths collisions."""

    @pytest.mark.parametrize("reserved", ["CON", "PRN", "AUX", "NUL", "COM1", "COM9", "LPT1", "LPT9", "com1.txt"])
    def test_sanitize_prefixes_windows_reserved_names(self, reserved: str):
        assert fp.sanitize_local_filename(reserved).startswith("_")

    def test_sanitize_strips_invalid_chars_and_trailing_dots(self):
        assert fp.sanitize_local_filename('a<b>c:d"e/f\\g|h?i*.txt... ') == "a_b_c_d_e_f_g_h_i_.txt"
        assert fp.sanitize_local_filename("...", fallback="fb") == "fb"

    def test_safe_join_under_root_blocks_traversal_and_ignores_dot_segments(self, tmp_path: Path):
        joined = fp.safe_join_under_root(str(tmp_path), "dir/./sub//file.txt")
        assert Path(joined) == (tmp_path / "dir" / "sub" / "file.txt").resolve()

        with pytest.raises(ValueError):
            fp.safe_join_under_root(str(tmp_path), "dir/../escape.txt")
        with pytest.raises(ValueError):
            fp.safe_join_under_root(str(tmp_path), "/abs/path.txt")

    def test_unique_filepath_and_dirpath_respect_reserved_paths(self, tmp_path: Path):
        reserved: set[str] = set()
        first_file = fp.get_unique_filepath(str(tmp_path), "doc.txt", reserved_paths=reserved)
        second_file = fp.get_unique_filepath(str(tmp_path), "doc.txt", reserved_paths=reserved)
        assert Path(first_file).name == "doc.txt"
        assert Path(second_file).name == "doc (1).txt"

        dir_reserved: set[str] = set()
        first_dir = fp.get_unique_dirpath(str(tmp_path), "album", reserved_paths=dir_reserved)
        second_dir = fp.get_unique_dirpath(str(tmp_path), "album", reserved_paths=dir_reserved)
        assert Path(first_dir).name == "album"
        assert Path(second_dir).name == "album (1)"
