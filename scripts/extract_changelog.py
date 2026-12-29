"""Extract a single version's release notes section from docs/CHANGELOG.md."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DEFAULT_REPO_SLUG = "Cyw-twntpc/TDrive"
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_HEADING_PREFIX_RE = re.compile(r"^##\s+\[")


def normalize_version(version: str) -> str:
    """Strip optional leading 'v'/'V' and validate X.Y.Z semver format."""
    cleaned = str(version or "").strip().lstrip("vV")
    if not _VERSION_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid version format (expected X.Y.Z): {version!r}")
    return cleaned


def extract_version_section(changelog_text: str, version: str) -> str:
    """Return the trimmed Markdown body for the given version heading."""
    target = normalize_version(version)
    heading_re = re.compile(rf"^##\s+\[v?{re.escape(target)}\](?:\s*-\s*.*)?$")
    lines = changelog_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    start_idx: int | None = None
    end_idx: int = len(lines)
    for idx, line in enumerate(lines):
        if start_idx is None:
            if heading_re.match(line.strip()):
                start_idx = idx + 1
        elif _HEADING_PREFIX_RE.match(line.strip()):
            end_idx = idx
            break

    if start_idx is None:
        raise ValueError(f"Version section [{target}] not found in changelog.")

    body = "\n".join(lines[start_idx:end_idx]).strip()
    if not body:
        raise ValueError(f"Version section [{target}] is empty in changelog.")
    return body


def build_release_notes(
    changelog_path: Path,
    version: str,
    *,
    prev_tag: str = "",
    repo_slug: str = DEFAULT_REPO_SLUG,
) -> str:
    """Read changelog_path, extract version notes, and optionally append Full Changelog compare URL."""
    target = normalize_version(version)
    text = Path(changelog_path).read_text(encoding="utf-8")
    body = extract_version_section(text, target)

    clean_prev = str(prev_tag or "").strip()
    if clean_prev and "**Full Changelog**:" not in body:
        compare_url = f"https://github.com/{repo_slug}/compare/{clean_prev}...v{target}"
        body = f"{body}\n\n**Full Changelog**: {compare_url}"
    return body + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract release notes for a version from CHANGELOG.md.")
    parser.add_argument("--version", required=True, help="Target version (e.g. 2.4.2 or v2.4.2).")
    parser.add_argument("--changelog", default="docs/CHANGELOG.md", help="Path to CHANGELOG.md.")
    parser.add_argument("--prev-tag", default="", help="Previous release tag for compare link (e.g. v2.4.1).")
    parser.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG, help="GitHub owner/repo slug.")
    parser.add_argument("--output", default="", help="Optional output file path (stdout if omitted).")
    args = parser.parse_args(argv)

    try:
        notes = build_release_notes(
            Path(args.changelog),
            args.version,
            prev_tag=args.prev_tag,
            repo_slug=args.repo_slug,
        )
    except (OSError, ValueError) as exc:
        print(f"[changelog] ERROR: {exc}", file=sys.stderr)
        return 1

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(notes, encoding="utf-8", newline="\n")
    else:
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
