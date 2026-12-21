"""Fail-gate validator for mutmut and cosmic-ray mutation testing outputs."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sqlite3
import sys
from typing import Tuple

_MUTMUT_LINE_STATUS_RE = re.compile(
    r":\s*(killed|survived|timeout|suspicious|no tests|segfault|skipped)\s*$", re.IGNORECASE
)
_MUTMUT_SUMMARY_RE = re.compile(r"(killed|survived|timeout|suspicious)\s*:\s*(\d+)", re.IGNORECASE)


def parse_mutmut_results(text: str) -> Tuple[int, int]:
    """Parse ``mutmut results`` text into ``(killed, total_evaluated)``.

    Counts ``killed`` as killed; counts ``survived``, ``timeout``, and ``suspicious``
    as non-killed evaluated mutants. Ignores skipped/no-tests entries.
    """
    killed = 0
    non_killed = 0

    # Support mutmut 3.x per-mutant lines: "<mutant_id>: killed"
    line_matches = 0
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _MUTMUT_LINE_STATUS_RE.search(stripped)
        if match:
            line_matches += 1
            status = match.group(1).lower()
            if status == "killed":
                killed += 1
            elif status in ("survived", "timeout", "suspicious"):
                non_killed += 1

    if line_matches > 0:
        return killed, killed + non_killed

    # Fallback: parse summary counters ("killed: N", "survived: M", ...)
    for match in _MUTMUT_SUMMARY_RE.finditer(text or ""):
        label = match.group(1).lower()
        count = int(match.group(2))
        if label == "killed":
            killed += count
        else:
            non_killed += count

    return killed, killed + non_killed


def parse_cosmic_ray_db(db_path: Path) -> Tuple[int, int]:
    """Parse a cosmic-ray SQLite session database into ``(killed, total_evaluated)``."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT test_outcome FROM work_results").fetchall()
    finally:
        conn.close()

    killed = 0
    non_killed = 0
    for (outcome,) in rows:
        normalized = str(outcome or "").upper()
        if "KILLED" in normalized:
            killed += 1
        elif "SURVIVED" in normalized or "TIMEOUT" in normalized:
            non_killed += 1
    return killed, killed + non_killed


def evaluate_mutation_score(killed: int, total: int, min_score: float) -> Tuple[bool, float]:
    """Return ``(passed, percentage_score)`` enforcing non-zero evaluated mutants."""
    if total <= 0:
        return False, 0.0
    score = (killed / total) * 100.0
    return score >= min_score, score


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate mutation testing kill rate against a minimum threshold.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--mutmut-text",
        type=str,
        help="Path to saved `mutmut results` output, or '-' to read from stdin.",
    )
    source.add_argument(
        "--cosmic-ray-db",
        type=Path,
        help="Path to a cosmic-ray SQLite session database.",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=75.0,
        help="Minimum required mutation kill percentage (default: 75.0).",
    )
    args = parser.parse_args(argv)

    if args.mutmut_text is not None:
        raw_text = sys.stdin.read() if args.mutmut_text == "-" else Path(args.mutmut_text).read_text(encoding="utf-8")
        killed, total = parse_mutmut_results(raw_text)
        tool_name = "mutmut"
    else:
        if not args.cosmic_ray_db.is_file():
            print(f"ERROR: cosmic-ray database not found: {args.cosmic_ray_db}", file=sys.stderr)
            return 2
        killed, total = parse_cosmic_ray_db(args.cosmic_ray_db)
        tool_name = "cosmic-ray"

    passed, score = evaluate_mutation_score(killed, total, args.min_score)
    print(f"Mutation score ({tool_name}): {score:.1f}% ({killed}/{total}) | threshold={args.min_score:.1f}%")
    if total <= 0:
        print("FAIL: Zero evaluated mutants found.", file=sys.stderr)
        return 1
    if not passed:
        print(f"FAIL: Mutation score {score:.1f}% is below required {args.min_score:.1f}%.", file=sys.stderr)
        return 1
    print("PASS: Mutation score meets threshold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
