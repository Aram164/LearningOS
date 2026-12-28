"""Single internal loader API for Learning OS v3 (BUILD-SPEC Step 3).

Supports consolidated AND partitioned registries (the logical model must not
depend on registry partitioning):
  - concepts:  knowledge/concepts.yaml            or knowledge/concepts/*.yaml
  - relations: knowledge/concept-relations.yaml   or knowledge/concept-relations/*.yaml
  - sources:   sources/sources.yaml               or sources/registry/*.yaml
  - collections: sources/collections/*.yaml       (one curated list per file)
  - programs:  curriculum/programs/*.yaml
  - modules:   curriculum/modules/<module-id>/module.yaml
  - units:     curriculum/modules/<module-id>/units/<unit-id>/unit.yaml
  - study maps: one optional study-map.yaml beside each unit.yaml
  - module source maps: curriculum/modules/<module-id>/source-map.yaml
  - project aliases: projects/aliases.yaml
  - notes:     knowledge/notes/**/*.md            (Markdown frontmatter)
  - garden:    knowledge/garden/**/*.md           (free-form, no schema — §14)
  - workspaces: work/active/*/CONTEXT.md, archive/workspaces/*/*/CONTEXT.md
  - coordination: work/COORDINATION.md

One walk, one ``Repo``. ``load_repo`` below is the whole control flow: each
domain owns a module, and the sequence here is the only place the order between
domains is stated. The order is load-bearing in one place — modules must come
after their programs — but everything else is grouped for reading, not for dependency.

Snapshot values are owned by ``learning_os.domain.snapshot``, vocabulary by
``learning_os.domain.vocabulary`` and ``md_section`` by
``learning_os.domain.markdown``; import them there.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from learning_os.domain.snapshot import Repo
from learning_os.store.loading.curriculum import (
    load_dossier_owners,
    load_modules,
    load_programs,
    load_quarantine_boundary,
    load_resume_pointer,
    load_thematic_groups,
)
from learning_os.store.loading.knowledge import (
    load_abilities,
    load_concepts,
    load_garden,
    load_notes,
    load_relations,
)
from learning_os.store.loading.library import load_collections, load_sources, load_topics
from learning_os.store.loading.projects import load_project_aliases
from learning_os.store.loading.work import load_coordination, load_workspaces
from learning_os.store.loading.yamlio import LoaderError, parse_frontmatter

__all__ = [
    # reading
    "LoaderError", "parse_frontmatter",
    # domain loaders
    "load_collections", "load_concepts", "load_coordination", "load_garden",
    "load_modules", "load_notes", "load_programs", "load_project_aliases",
    "load_quarantine_boundary",
    "load_relations", "load_resume_pointer", "load_sources",
    "load_thematic_groups", "load_topics", "load_workspaces",
    # entry point
    "load_repo",
]


_REPO_LOADS: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("repo_loads", default=None)


@contextmanager
def count_repo_loads() -> Iterator[list[int]]:
    counter = [0]
    token = _REPO_LOADS.set(counter)
    try:
        yield counter
    finally:
        _REPO_LOADS.reset(token)


def load_retrieval_pages(root: Path) -> Repo:
    """Supply complete source, concept and route inputs to the page channel."""
    repo = Repo(root=root)
    load_concepts(repo, root)
    load_sources(repo, root)
    load_modules(repo, root, study_maps=False, syntheses=False)
    if repo.parse_failures or repo.duplicate_ids:
        return load_repo(root)
    return repo


def load_retrieval_records(
    root: Path, *, owner_inventory: tuple[tuple[str, ...], tuple[str, ...]] | None = None,
) -> Repo:
    """Supply T1's complete ranking inputs within an explicit owner demand.

    The validated inventory permits loading only units that have dossiers.
    Without it, or if any owner is ambiguous, load the complete authority.
    This result is private to record ranking; use load_repo for other domains.
    """
    if owner_inventory is None:
        return load_repo(root)
    repo = Repo(root=root)
    load_concepts(repo, root)
    load_sources(repo, root)
    load_notes(repo, root)
    if not load_dossier_owners(repo, *owner_inventory):
        return load_repo(root)
    return repo


def load_repo(root: Path | str) -> Repo:
    counter = _REPO_LOADS.get()
    if counter is not None:
        counter[0] += 1
    root = Path(root).resolve()
    repo = Repo(root=root)

    load_concepts(repo, root)
    load_abilities(repo, root)
    load_relations(repo, root)

    load_sources(repo, root)
    load_collections(repo, root)
    load_thematic_groups(repo, root)
    load_topics(repo, root)

    load_project_aliases(repo, root)

    load_programs(repo, root)
    load_modules(repo, root)
    load_resume_pointer(repo, root)
    load_quarantine_boundary(repo, root)

    load_notes(repo, root)
    load_garden(repo, root)

    load_workspaces(repo, root)
    load_coordination(repo, root)

    return repo
