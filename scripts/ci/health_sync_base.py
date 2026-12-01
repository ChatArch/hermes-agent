#!/usr/bin/env python3
"""Resolve the code-health ratchet base ref for a pull request.

Normal PRs always ratchet against ``HEAD^1`` (the base branch tip). A verified
``sync/official-*`` PR ratchets against its verified official upstream merge
parent (an ancestor of ``NousResearch/hermes-agent:main``) so every ChatArch
change stays strictly blocking-gated without treating already-merged upstream
history as newly introduced fork debt.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from scripts.ci.catalog_import import (
    CatalogImportError,
    _official_import_parent,
    _resolve_official_tip,
)


def resolve_health_base(
    repo: Path,
    *,
    base: str = "HEAD^1",
    pr_head: str = "HEAD^2",
    head_ref: str = "",
    official_ref: str | None = None,
) -> str:
    if not head_ref.startswith("sync/official-"):
        return base
    parent = _official_import_parent(repo, base, pr_head, head_ref)
    if not parent:
        return base
    official_tip = _resolve_official_tip(repo, official_ref)
    if subprocess.run(
        ["git", "merge-base", "--is-ancestor", parent, official_tip],
        cwd=repo,
        check=False,
        timeout=60,
    ).returncode != 0:
        raise CatalogImportError("official merge parent is not an ancestor of official main")
    return parent


def main() -> int:
    head_ref = os.environ.get("GITHUB_HEAD_REF", "").strip()
    try:
        resolved = resolve_health_base(Path.cwd(), head_ref=head_ref)
    except (CatalogImportError, OSError, subprocess.SubprocessError) as exc:
        print(f"health_sync_base error: {exc}", file=sys.stderr)
        return 1
    print(resolved)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
