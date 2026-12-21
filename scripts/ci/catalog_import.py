"""Verify catalog entries imported from an official upstream merge.

The normal catalog admission gate is intentionally data-only. An upstream sync
is the one controlled exception: every changed entry must be byte-identical to
the verified official parent (apart from trailing whitespace), and the existing
pinned-source validation still runs for every entry.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

_OFFICIAL_URL = "https://github.com/NousResearch/hermes-agent.git"
_ENTRY_PATHS = ("plugin-catalog/*.yaml", "plugin-catalog/*.yml")
_SYNC_REF = re.compile(r"^sync/official-[A-Za-z0-9._-]+$")
_MERGE_SUBJECT = re.compile(r"^Merge official Hermes main ([0-9a-f]{40})$")


class CatalogImportError(RuntimeError):
    """The sync cannot be admitted as a verified upstream catalog import."""


def _git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=False, timeout=60,
    )
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "git command failed"
        raise CatalogImportError(detail)
    return result.stdout


def changed_catalog_paths(repo: Path, base: str, tree: str) -> list[str]:
    output = _git(repo, "diff", "--name-only", "--diff-filter=ACDMRT", base, tree, "--", *_ENTRY_PATHS)
    return [line for line in output.splitlines() if line]


def changed_entries(repo: Path, base: str, tree: str) -> list[str]:
    output = _git(repo, "diff", "--name-only", "--diff-filter=AMRT", base, tree, "--", *_ENTRY_PATHS)
    return [line for line in output.splitlines() if line]


def _official_import_parent(repo: Path, base: str, pr_head: str, head_ref: str) -> str | None:
    """Return the newest verified official parent, or None for a normal PR."""
    entries = _git(
        repo, "log", "--merges", "--format=%H%x00%P%x00%s", f"{base}..{pr_head}",
    ).splitlines()
    candidates: list[tuple[str, list[str], str]] = []
    for line in entries:
        commit, separator, rest = line.partition("\x00")
        if not separator:
            continue
        parents_text, separator, subject = rest.partition("\x00")
        if not separator:
            continue
        parents = parents_text.split()
        if len(parents) != 2:
            continue
        if _MERGE_SUBJECT.fullmatch(subject):
            candidates.append((commit, parents, subject))
    if not candidates:
        return None
    if not _SYNC_REF.fullmatch(head_ref):
        return None
    _, parents, subject = candidates[0]
    match = _MERGE_SUBJECT.fullmatch(subject)
    if match is None:
        return None
    declared = match.group(1)
    if parents[1] != declared:
        raise CatalogImportError("official merge subject does not match its second parent")
    return parents[1]


def _resolve_official_tip(repo: Path, official_ref: str | None) -> str:
    if official_ref:
        return _git(repo, "rev-parse", "--verify", f"{official_ref}^{{commit}}").strip()
    tip = _git(repo, "ls-remote", _OFFICIAL_URL, "refs/heads/main").split()
    if not tip:
        raise CatalogImportError("official main ref unavailable")
    sha = tip[0]
    _git(repo, "fetch", "--no-tags", "--filter=blob:none", _OFFICIAL_URL, sha)
    return sha


def _blob(repo: Path, rev: str, path: str) -> bytes | None:
    result = subprocess.run(
        ["git", "show", f"{rev}:{path}"], cwd=repo, capture_output=True, check=False, timeout=60,
    )
    return result.stdout if result.returncode == 0 else None


def _canonical_catalog_bytes(data: bytes) -> bytes:
    # Merge conflict resolution often changes only trailing blank lines. YAML
    # treats them as insignificant, while internal edits remain byte-visible.
    return data.rstrip(b" \t\r\n") + b"\n"


def verify_imported_entries(
    repo: Path, *, base: str, tree: str, pr_head: str, head_ref: str,
    official_ref: str | None = None,
) -> tuple[str, list[str]]:
    catalog_paths = changed_catalog_paths(repo, base, tree)
    entries = changed_entries(repo, base, tree)
    parent = _official_import_parent(repo, base, pr_head, head_ref)
    if parent is None:
        if entries:
            outside = _git(repo, "diff", "--name-only", base, tree).splitlines()
            outside = [path for path in outside if not path.startswith(("plugin-catalog/", "contributors/emails/"))]
            if outside:
                raise CatalogImportError(
                    "catalog entry PRs may only touch plugin-catalog/** and contributors/emails/**; "
                    + " ".join(outside)
                )
        return "data-only", entries

    official_tip = _resolve_official_tip(repo, official_ref)
    if subprocess.run(
        ["git", "merge-base", "--is-ancestor", parent, official_tip], cwd=repo,
        check=False, timeout=60,
    ).returncode:
        raise CatalogImportError("official merge parent is not an ancestor of official main")

    for path in catalog_paths:
        expected = _blob(repo, parent, path)
        actual = _blob(repo, tree, path)
        # Imported deletions are safe only when the official parent also deleted
        # the entry. Local additions, edits, and deletions remain data-only work.
        if expected is None and actual is None:
            continue
        if expected is None or actual is None or _canonical_catalog_bytes(expected) != _canonical_catalog_bytes(actual):
            raise CatalogImportError(
                f"catalog entry {path} is not an unchanged import from verified official parent"
            )
    return "verified-upstream-import", entries


def _write_output(path: Path, mode: str, entries: list[str], parent: str | None) -> None:
    with path.open("a", encoding="utf-8") as output:
        output.write("files<<__EOF__\n")
        output.write("\n".join(entries))
        output.write("\n__EOF__\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--pr-head", required=True)
    parser.add_argument("--head-ref", required=True)
    parser.add_argument("--official-ref")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    repo = Path.cwd()
    try:
        mode, entries = verify_imported_entries(
            repo, base=args.base, tree=args.tree, pr_head=args.pr_head,
            head_ref=args.head_ref, official_ref=args.official_ref,
        )
        parent = _official_import_parent(repo, args.base, args.pr_head, args.head_ref)
        if args.output:
            _write_output(args.output, mode, entries, parent)
        print(f"catalog admission: {mode}; entries={len(entries)}")
        return 0
    except (CatalogImportError, OSError, subprocess.SubprocessError) as exc:
        print(f"catalog admission: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
