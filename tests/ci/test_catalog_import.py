from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.ci.catalog_import import CatalogImportError, verify_imported_entries


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Catalog test")
    (repo / "plugin-catalog").mkdir()
    (repo / "plugin-catalog/base.yaml").write_text("name: base\n")
    (repo / "README.md").write_text("base\n")
    base = _commit(repo, "base")

    _git(repo, "checkout", "-q", "-b", "official")
    (repo / "plugin-catalog/imported.yaml").write_text("name: imported\n\n")
    (repo / "README.md").write_text("official\n")
    official = _commit(repo, "official catalog")
    _git(repo, "checkout", "-q", "-b", "sync/official-test", base)
    _git(repo, "merge", "--no-ff", "official", "-m", f"Merge official Hermes main {official}")
    return repo, base, official


def test_verified_upstream_import_allows_mixed_code_and_catalog(tmp_path: Path) -> None:
    repo, base, _official = _repo(tmp_path)
    (repo / "gateway.py").write_text("imported code\n")
    head = _commit(repo, "sync integration")

    mode, entries = verify_imported_entries(
        repo, base=base, tree=head, pr_head=head,
        head_ref="sync/official-test", official_ref="official",
    )

    assert mode == "verified-upstream-import"
    assert entries == ["plugin-catalog/imported.yaml"]


def test_verified_import_rejects_local_catalog_edit(tmp_path: Path) -> None:
    repo, base, _official = _repo(tmp_path)
    (repo / "plugin-catalog/imported.yaml").write_text("name: local-edit\n")
    head = _commit(repo, "local catalog edit")

    with pytest.raises(CatalogImportError, match="unchanged import"):
        verify_imported_entries(
            repo, base=base, tree=head, pr_head=head,
            head_ref="sync/official-test", official_ref="official",
        )


def test_verified_import_rejects_local_catalog_deletion(tmp_path: Path) -> None:
    repo, base, _official = _repo(tmp_path)
    (repo / "plugin-catalog/base.yaml").unlink()
    head = _commit(repo, "local catalog deletion")

    with pytest.raises(CatalogImportError, match="unchanged import"):
        verify_imported_entries(
            repo, base=base, tree=head, pr_head=head,
            head_ref="sync/official-test", official_ref="official",
        )


def test_normal_catalog_pr_remains_data_only(tmp_path: Path) -> None:
    repo, base, _ = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-B", "catalog-change", base)
    (repo / "plugin-catalog/base.yaml").write_text("name: changed\n")
    (repo / "gateway.py").write_text("code\n")
    head = _commit(repo, "catalog and code")

    with pytest.raises(CatalogImportError, match="may only touch"):
        verify_imported_entries(
            repo, base=base, tree=head, pr_head=head,
            head_ref="catalog-change", official_ref="official",
        )
