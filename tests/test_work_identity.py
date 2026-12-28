"""Authoritative four-layer material identity tests (II-3)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest import mock

import yaml

from learning_os.domain.snapshot import Repo
from learning_os.store.materials import registry


def _make_repo(
    tmp_path: Path,
    *,
    sources: dict[str, dict[str, object]],
    files: dict[str, bytes],
    manifest_files: dict[str, dict[str, object]] | None = None,
) -> tuple[Repo, dict[str, tuple[str, int]]]:
    los_root = tmp_path / "LearningOS"
    repo_root = los_root / "repository"
    materials_root = los_root / "materials"
    repo_root.mkdir(parents=True)
    materials_root.mkdir(parents=True)
    documents: dict[str, tuple[str, int]] = {}
    for rel, content in files.items():
        path = materials_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        sha = hashlib.sha256(content).hexdigest()
        documents[sha] = (rel, 10)
    if manifest_files is not None:
        manifest_path = repo_root / "records" / "materials-manifest.yaml"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            yaml.safe_dump({"schema_version": 1, "files": manifest_files}, sort_keys=False),
            encoding="utf-8",
        )
    repo = Repo(
        root=repo_root,
        sources=sources,
    )
    return repo, documents


def test_exact_file_projects_only_actual_schema_fields(tmp_path: Path) -> None:
    pdf_bytes = b"%PDF-1.4 exact book"
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    repo, docs = _make_repo(
        tmp_path,
        sources={
            "source-mml": {
                "id": "source-mml",
                "title": "Mathematics for Machine Learning",
                "type": "book",
                "year": 2020,
                "material": "material://books/mml.pdf",
                "identifiers": {"doi": "10.1017/9781108679930", "isbn": "978-1108455145"},
            }
        },
        files={"books/mml.pdf": pdf_bytes},
    )
    ident = registry.resolve_material_identity(repo, sha256=sha, documents=docs)
    assert ident.document_key == f"sha256:{sha}"
    assert ident.ownership_kind == "exact-file"
    assert ident.exact_source_id == "source-mml"
    assert ident.ambiguous is False
    assert ident.collection_ids == ()
    assert ident.work_key == "source:source-mml"
    assert ident.work_basis == "registered-exact-source"
    assert ident.source_title == "Mathematics for Machine Learning"
    assert ident.source_year == 2020
    assert ("doi", "10.1017/9781108679930") in ident.authoritative_identifiers
    assert ("isbn", "978-1108455145") in ident.authoritative_identifiers


def test_folder_collection_never_establishes_work_or_edition_equivalence(tmp_path: Path) -> None:
    slides_bytes = b"%PDF-1.4 lecture slides 01"
    ex_bytes = b"%PDF-1.4 bonus exercise 01"
    sha_slides = hashlib.sha256(slides_bytes).hexdigest()
    sha_ex = hashlib.sha256(ex_bytes).hexdigest()
    repo, docs = _make_repo(
        tmp_path,
        sources={
            "source-sad-course": {
                "id": "source-sad-course",
                "title": "Statistics and Data Analysis",
                "type": "course",
                "material": "material://sad/",
            }
        },
        files={
            "sad/lecture01.pdf": slides_bytes,
            "sad/exercise01.pdf": ex_bytes,
        },
    )
    idx = registry.build_material_identity_index(repo, docs)
    a, b = idx[sha_slides], idx[sha_ex]
    assert a.ownership_kind == "folder-collection"
    assert b.ownership_kind == "folder-collection"
    assert a.collection_ids == ("source-sad-course",)
    assert b.collection_ids == ("source-sad-course",)
    assert a.work_key is None
    assert b.work_key is None
    assert a.source_title is None
    assert registry.same_source_collection(a, b) is True
    assert registry.same_document(a, b) is False
    assert registry.same_intellectual_work(a, b) is False
    assert registry.same_work_distinct_edition(a, b) is False


def test_matching_titles_or_filenames_never_infer_work_or_edition_equivalence(
    tmp_path: Path,
) -> None:
    b1 = b"%PDF-1.4 version one"
    b2 = b"%PDF-1.4 version two"
    b3 = b"%PDF-1.4 hw4 alpha"
    b4 = b"%PDF-1.4 hw4 beta"
    s1, s2, s3, s4 = (hashlib.sha256(x).hexdigest() for x in (b1, b2, b3, b4))
    repo, docs = _make_repo(
        tmp_path,
        sources={
            "source-book-a": {
                "id": "source-book-a",
                "title": "Same Title Everywhere",
                "type": "book",
                "material": "material://books/book_2024.pdf",
            },
            "source-book-b": {
                "id": "source-book-b",
                "title": "Same Title Everywhere",
                "type": "book",
                "material": "material://books/book_2025.pdf",
            },
        },
        files={
            "books/book_2024.pdf": b1,
            "books/book_2025.pdf": b2,
            "misc/HW4_a.pdf": b3,
            "misc/hw4_b.pdf": b4,
        },
    )
    idx = registry.build_material_identity_index(repo, docs)
    assert registry.same_intellectual_work(idx[s1], idx[s2]) is False
    assert registry.same_work_distinct_edition(idx[s1], idx[s2]) is False
    assert idx[s3].ownership_kind == "unregistered"
    assert idx[s4].ownership_kind == "unregistered"
    assert registry.same_intellectual_work(idx[s3], idx[s4]) is False
    assert registry.same_work_distinct_edition(idx[s3], idx[s4]) is False


def test_ambiguous_multi_source_fails_closed(tmp_path: Path) -> None:
    pdf = b"%PDF-1.4 shared pdf"
    sha = hashlib.sha256(pdf).hexdigest()
    repo, docs = _make_repo(
        tmp_path,
        sources={
            "source-a": {
                "id": "source-a",
                "title": "Source A",
                "type": "book",
                "material": "material://shared/doc.pdf",
            },
            "source-b": {
                "id": "source-b",
                "title": "Source B",
                "type": "book",
                "material": "material://shared/doc.pdf",
            },
        },
        files={"shared/doc.pdf": pdf},
    )
    ident = registry.resolve_material_identity(repo, sha256=sha, documents=docs)
    assert ident.ownership_kind == "ambiguous-sources"
    assert ident.ambiguous is True
    assert ident.exact_source_id is None
    assert ident.collection_ids == ()
    assert ident.work_key is None
    assert ident.source_title is None
    assert registry.same_intellectual_work(ident, ident) is False
    assert registry.same_source_collection(ident, ident) is False


def test_manifest_replacement_and_authoritative_doi_establish_edition_equivalence(
    tmp_path: Path,
) -> None:
    old_bytes = b"%PDF-1.4 old revision"
    new_bytes = b"%PDF-1.4 new revision"
    doi_v1 = b"%PDF-1.4 arxiv v1"
    doi_v2 = b"%PDF-1.4 arxiv v2"
    old_sha = hashlib.sha256(old_bytes).hexdigest()
    new_sha = hashlib.sha256(new_bytes).hexdigest()
    d1_sha = hashlib.sha256(doi_v1).hexdigest()
    d2_sha = hashlib.sha256(doi_v2).hexdigest()
    repo, docs = _make_repo(
        tmp_path,
        sources={
            "source-slides": {
                "id": "source-slides",
                "title": "Lecture Deck",
                "type": "lecture",
                "material": "material://deck/l01.pdf",
            },
            "source-paper-v1": {
                "id": "source-paper-v1",
                "title": "Paper V1",
                "type": "paper",
                "material": "material://papers/p_v1.pdf",
                "identifiers": {"arxiv": "2003.02320"},
            },
            "source-paper-v2": {
                "id": "source-paper-v2",
                "title": "Paper V2",
                "type": "paper",
                "material": "material://papers/p_v2.pdf",
                "identifiers": {"arxiv": "2003.02320"},
            },
        },
        files={
            "deck/l01.pdf": new_bytes,
            "papers/p_v1.pdf": doi_v1,
            "papers/p_v2.pdf": doi_v2,
        },
        manifest_files={
            "deck/l01.pdf": {
                "size": len(new_bytes),
                "sha256": new_sha,
                "earlier": [{"sha256": old_sha, "date": "2026-10-01", "pages": {"1": 1}}],
            }
        },
    )
    idx = registry.build_material_identity_index(repo, docs)
    assert old_sha in idx
    assert idx[old_sha].earlier_of_sha256 == new_sha
    assert registry.same_intellectual_work(idx[old_sha], idx[new_sha]) is True
    assert registry.same_work_distinct_edition(idx[old_sha], idx[new_sha]) is True
    assert registry.same_document(idx[old_sha], idx[new_sha]) is False

    assert registry.same_intellectual_work(idx[d1_sha], idx[d2_sha]) is True
    assert registry.same_work_distinct_edition(idx[d1_sha], idx[d2_sha]) is True


def test_build_material_identity_index_scans_registry_once(tmp_path: Path) -> None:
    repo, docs = _make_repo(
        tmp_path,
        sources={
            "source-course": {
                "id": "source-course",
                "title": "Course",
                "type": "course",
                "material": "material://c/",
            }
        },
        files={
            "c/a.pdf": b"%PDF-1.4 a",
            "c/b.pdf": b"%PDF-1.4 b",
            "c/c.pdf": b"%PDF-1.4 c",
        },
    )
    with mock.patch.object(
        registry, "registered_pdf_claims", wraps=registry.registered_pdf_claims
    ) as spy:
        idx = registry.build_material_identity_index(repo, docs)
    assert len(idx) == 3
    assert spy.call_count == 1
