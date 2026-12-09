#!/usr/bin/env python3
"""Bump every hass-edge-tts version source to the next semver segment."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import check_version_sync as sync

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
MANIFEST_PATH = REPO_ROOT / "custom_components" / "edge_tts" / "manifest.json"
LOCK_PATH = REPO_ROOT / "uv.lock"

LOCK_VERSION_RE = re.compile(
    r'(?m)(\[\[package\]\]\nname = "hass-edge-tts"\nversion = ")\d+\.\d+\.\d+(")'
)


def fail(message: str) -> NoReturn:
    """Print a CI-friendly error and exit non-zero."""
    if "GITHUB_ACTIONS" in os.environ:
        print(f"::error::{message}", file=sys.stderr)
    else:
        print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def current_version() -> str:
    versions = {
        str(PYPROJECT_PATH.relative_to(REPO_ROOT)): sync.read_pyproject_version(),
        str(MANIFEST_PATH.relative_to(REPO_ROOT)): sync.read_manifest_version(),
        str(LOCK_PATH.relative_to(REPO_ROOT)): sync.read_lock_version(),
    }
    unique = sorted(set(versions.values()))
    if len(unique) != 1:
        fail(
            "Version files are out of sync: "
            + ", ".join(f"{path}={versions[path]}" for path in sorted(versions))
            + ". Sync them before bumping."
        )
    return unique[0]


def infer_bump_from_commits() -> str:
    """Infer major/minor/patch bump from conventional commits since the latest v* tag."""
    try:
        latest_tag = subprocess.check_output(
            ["git", "describe", "--tags", "--match", "v*", "--abbrev=0"],
            cwd=REPO_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        rev_range = f"{latest_tag}..HEAD"
    except subprocess.CalledProcessError:
        rev_range = "HEAD"

    log = subprocess.check_output(
        ["git", "log", rev_range, "--format=%s%n%b"],
        cwd=REPO_ROOT,
        text=True,
    )
    if "BREAKING CHANGE" in log or re.search(r"(?m)^[a-z]+(?:\([^)]+\))?!:", log):
        return "major"
    if re.search(r"(?m)^feat(?:\([^)]+\))?:", log):
        return "minor"
    return "patch"


def bump_version(version: str, segment: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    if segment == "major":
        major, minor, patch = major + 1, 0, 0
    elif segment == "minor":
        minor, patch = minor + 1, 0
    elif segment == "patch":
        patch += 1
    else:
        fail(f"Unsupported bump type: {segment}")
    return f"{major}.{minor}.{patch}"


def write_version_file(path: Path, old_version: str, new_version: str) -> None:
    text = path.read_text(encoding="utf-8")
    if path == PYPROJECT_PATH:
        pattern = re.compile(r'(?m)^version = "\d+\.\d+\.\d+"$')
    elif path == MANIFEST_PATH:
        pattern = re.compile(r'"version": "\d+\.\d+\.\d+"')
    elif path == LOCK_PATH:
        pattern = LOCK_VERSION_RE
    else:
        fail(f"Unsupported version file: {path}")

    updated = pattern.sub(
        lambda match: match.group(0).replace(old_version, new_version),
        text,
        count=1,
    )
    if updated == text:
        fail(f"{path.name}: could not find {old_version} to replace")
    path.write_text(updated, encoding="utf-8")


def emit_github_output(version: str, tag: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as handle:
        handle.write(f"version={version}\n")
        handle.write(f"tag={tag}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bump",
        choices=["auto", "major", "minor", "patch"],
        default="auto",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    segment = infer_bump_from_commits() if args.bump == "auto" else args.bump
    old_version = current_version()
    new_version = bump_version(old_version, segment)
    new_tag = f"v{new_version}"

    existing_tags = subprocess.check_output(
        ["git", "tag", "--list", new_tag],
        cwd=REPO_ROOT,
        text=True,
    ).splitlines()
    if existing_tags:
        fail(f"Tag {new_tag} already exists")

    if args.dry_run:
        print(f"{old_version} -> {new_version} ({new_tag}, segment={segment})")
        return 0

    for path in (PYPROJECT_PATH, MANIFEST_PATH, LOCK_PATH):
        write_version_file(path, old_version, new_version)

    emit_github_output(new_version, new_tag)
    print(f"Bumped {old_version} -> {new_version} ({new_tag}, segment={segment})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
