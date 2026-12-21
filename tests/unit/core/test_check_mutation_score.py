"""Unit tests for scripts/check_mutation_score.py mutation gate parser and threshold enforcement."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from scripts.check_mutation_score import (
    evaluate_mutation_score,
    main as check_main,
    parse_cosmic_ray_db,
    parse_mutmut_results,
)


class TestMutmutParsing:
    """Verify mutmut per-line and summary output parsing."""

    def test_parses_per_mutant_lines_and_ignores_skipped(self):
        sample = "\n".join(
            [
                "core_app.core.crypto.xmut_1: killed",
                "core_app.core.crypto.xmut_2: killed",
                "core_app.core.crypto.xmut_3: killed",
                "core_app.core.crypto.xmut_4: survived",
                "core_app.core.crypto.xmut_5: skipped",
                "core_app.core.crypto.xmut_6: no tests",
            ]
        )
        assert parse_mutmut_results(sample) == (3, 4)

    def test_parses_summary_counts(self):
        sample = "killed: 8\nsurvived: 2\ntimeout: 0\n"
        assert parse_mutmut_results(sample) == (8, 10)

    def test_empty_text_returns_zero(self):
        assert parse_mutmut_results("") == (0, 0)


class TestCosmicRayParsing:
    """Verify cosmic-ray SQLite work_results parsing and CLI fail-gate exit codes."""

    @staticmethod
    def _create_db(path: Path, outcomes: list[str]) -> None:
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("CREATE TABLE work_results (job_id TEXT, test_outcome TEXT)")
            conn.executemany(
                "INSERT INTO work_results (job_id, test_outcome) VALUES (?, ?)",
                [(f"j-{i}", out) for i, out in enumerate(outcomes)],
            )
            conn.commit()
        finally:
            conn.close()

    def test_cosmic_ray_above_threshold_exits_zero(self, tmp_path: Path):
        db_path = tmp_path / "pass.cr.sqlite"
        self._create_db(
            db_path,
            [
                "TestOutcome.KILLED",
                "TestOutcome.KILLED",
                "TestOutcome.KILLED",
                "TestOutcome.KILLED",
                "TestOutcome.SURVIVED",
            ],
        )
        assert parse_cosmic_ray_db(db_path) == (4, 5)
        assert check_main(["--cosmic-ray-db", str(db_path), "--min-score", "75.0"]) == 0

    def test_cosmic_ray_below_threshold_exits_nonzero(self, tmp_path: Path):
        db_path = tmp_path / "fail.cr.sqlite"
        self._create_db(
            db_path,
            [
                "TestOutcome.KILLED",
                "TestOutcome.SURVIVED",
                "TestOutcome.SURVIVED",
                "TestOutcome.SURVIVED",
            ],
        )
        assert parse_cosmic_ray_db(db_path) == (1, 4)
        assert check_main(["--cosmic-ray-db", str(db_path), "--min-score", "75.0"]) == 1

    def test_zero_mutants_fails_closed(self, tmp_path: Path):
        db_path = tmp_path / "empty.cr.sqlite"
        self._create_db(db_path, [])
        passed, score = evaluate_mutation_score(0, 0, 75.0)
        assert passed is False
        assert score == 0.0
        assert check_main(["--cosmic-ray-db", str(db_path), "--min-score", "75.0"]) == 1

    def test_mutmut_file_cli_gate(self, tmp_path: Path):
        report = tmp_path / "mutmut.txt"
        report.write_text(
            "m1: killed\nm2: killed\nm3: killed\nm4: survived\n",
            encoding="utf-8",
        )
        assert check_main(["--mutmut-text", str(report), "--min-score", "75.0"]) == 0
        assert check_main(["--mutmut-text", str(report), "--min-score", "80.0"]) == 1
