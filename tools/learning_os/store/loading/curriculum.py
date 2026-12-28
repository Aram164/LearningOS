"""curriculum/ — thematic groups, programs, modules, units, study maps.

Modules load only from the partitioned records under
``curriculum/modules/``. The former monolithic module input is retired
(rev3 Group 10); its frozen snapshot lives under ``migration/curriculum-v2/``
as evidence, and the kept ``curriculum_v2`` migration reads that historical
file itself on pre-contract roots.
"""

from __future__ import annotations

from pathlib import Path

from learning_os.domain.material_refs import MaterialReferenceError, expand_map
from learning_os.domain.snapshot import Program, Repo, StudyMap, Unit
from learning_os.domain.snapshot import register as _register
from learning_os.store.loading.yamlio import LoaderError
from learning_os.store.loading.yamlio import load_yaml as _load_yaml
from learning_os.store.loading.yamlio import record_id as _record_id


def load_thematic_groups(repo: Repo, root: Path) -> None:
    """Stable routing neighborhoods shared by Modules, Learning Sources and
    Topic Packs. They are explicit canonical metadata; interfaces never infer
    them from titles, paths or identifiers."""
    thematic_groups_file = root / "curriculum" / "thematic-groups.yaml"
    if not thematic_groups_file.is_file():
        return
    try:
        thematic_doc = _load_yaml(thematic_groups_file, root)
    except LoaderError as exc:
        repo.parse_failures.append((thematic_groups_file, str(exc)))
        return
    repo.thematic_groups_path = thematic_groups_file
    groups = thematic_doc.get("thematic_groups", [])
    if not isinstance(groups, list):
        repo.parse_failures.append(
            (thematic_groups_file,
             f"{thematic_groups_file}: 'thematic_groups' must be a list"))
        return
    for group in groups:
        if not isinstance(group, dict):
            repo.parse_failures.append(
                (thematic_groups_file,
                 f"{thematic_groups_file}: thematic group is not a mapping — skipped"))
            continue
        gid = _record_id(group)
        if gid is None:
            repo.parse_failures.append(
                (thematic_groups_file,
                 f"{thematic_groups_file}: thematic group with missing or empty id — skipped"))
            continue
        _register(repo, repo.thematic_groups, gid, group,
                  thematic_groups_file, "thematic-group")


def load_programs(repo: Repo, root: Path) -> None:
    """Curriculum programs / areas.

    Quarantined content is deliberately not traversed: only the small boundary
    records under curriculum/programs are part of the normal model.
    curriculum/quarantine is a sealed tracked tree.
    """
    programs_dir = root / "curriculum" / "programs"
    if not programs_dir.is_dir():
        return
    for f in sorted(programs_dir.glob("*.yaml")):
        try:
            data = _load_yaml(f, root)
        except LoaderError as exc:
            repo.parse_failures.append((f, str(exc)))
            continue
        pid = _record_id(data)
        if pid is None:
            repo.parse_failures.append(
                (f, f"{f}: program with missing or empty id — skipped"))
            continue
        _register(repo, repo.programs, pid, Program(pid, f, data), f, "program")


def _load_study_map(repo: Repo, unit_file: Path, module_id: str, unit_id: str) -> None:
    map_file = unit_file.parent / "study-map.yaml"
    if not map_file.is_file():
        return
    try:
        map_data = _load_yaml(map_file, repo.root)
    except LoaderError as exc:
        repo.parse_failures.append((map_file, str(exc)))
        return
    smid = _record_id(map_data)
    if smid is None:
        repo.parse_failures.append(
            (map_file, f"{map_file}: study map with missing or empty id — skipped"))
        return
    try:
        expanded = expand_map(map_data, repo.module_source_maps.get(module_id, {}), module_id, unit_id)
    except MaterialReferenceError as exc:
        repo.parse_failures.append((map_file, str(exc)))
        return
    study_map = StudyMap(smid, map_file, expanded, module_id, unit_id, map_data)
    _register(repo, repo.study_maps, smid, study_map, map_file, "study-map")


def _load_material_synthesis(repo: Repo, unit_file: Path, unit_id: str) -> None:
    """Load one approved unit dossier without traversing any source material."""
    synthesis_file = unit_file.parent / "material-synthesis.yaml"
    if not synthesis_file.is_file():
        return
    try:
        data = _load_yaml(synthesis_file, repo.root)
    except LoaderError as exc:
        repo.parse_failures.append((synthesis_file, str(exc)))
        return
    synthesis_id = _record_id(data)
    if synthesis_id is None:
        repo.parse_failures.append((
            synthesis_file,
            f"{synthesis_file}: material synthesis with missing or empty id — skipped",
        ))
        return
    if data.get("unit_id") != unit_id:
        repo.parse_failures.append((
            synthesis_file,
            f"{synthesis_file}: material synthesis belongs to "
            f"'{data.get('unit_id')}', not owning unit '{unit_id}'",
        ))
        return
    if _register(
        repo,
        repo.unit_material_syntheses,
        synthesis_id,
        data,
        synthesis_file,
        "unit-material-synthesis",
    ):
        repo.unit_material_synthesis_origins[synthesis_id] = synthesis_file


def _load_unit(
    repo: Repo, unit_file: Path, module_id: str, *, study_maps: bool, syntheses: bool = True,
) -> None:
    try:
        unit_data = _load_yaml(unit_file, repo.root)
    except LoaderError as exc:
        repo.parse_failures.append((unit_file, str(exc)))
        return
    uid = _record_id(unit_data)
    if uid is None:
        repo.parse_failures.append(
            (unit_file, f"{unit_file}: unit with missing or empty id — skipped"))
        return
    unit = Unit(uid, unit_file, unit_data, module_id)
    if _register(repo, repo.units, uid, unit, unit_file, "unit"):
        if study_maps:
            _load_study_map(repo, unit_file, module_id, uid)
        if syntheses:
            _load_material_synthesis(repo, unit_file, uid)


def _load_module_source_map(repo: Repo, module_file: Path, module_id: str) -> None:
    source_map_file = module_file.parent / "source-map.yaml"
    if not source_map_file.is_file():
        return
    try:
        source_map = _load_yaml(source_map_file, repo.root)
    except LoaderError as exc:
        repo.parse_failures.append((source_map_file, str(exc)))
        return
    declared_mid = source_map.get("module_id") if isinstance(source_map, dict) else None
    if not isinstance(declared_mid, str) or not declared_mid.strip():
        repo.parse_failures.append(
            (source_map_file,
             f"{source_map_file}: source-map with missing or empty module_id — skipped"))
        return
    repo.module_source_maps[module_id] = source_map
    repo.module_source_map_origins[module_id] = source_map_file


def _load_module(repo: Repo, path: Path) -> str | None:
    try:
        rec = _load_yaml(path, repo.root)
    except LoaderError as exc:
        repo.parse_failures.append((path, str(exc)))
        return None
    mid = _record_id(rec)
    if mid is None:
        repo.parse_failures.append((path, f"{path}: partitioned module with missing or empty id — skipped"))
        return None
    if not _register(repo, repo.modules, mid, rec, path, "module"):
        return None
    repo.module_origins.setdefault(mid, path)
    _load_module_source_map(repo, path, mid)
    return mid


def load_modules(
    repo: Repo, root: Path, *, study_maps: bool = True, syntheses: bool = True,
) -> None:
    """Load modules, routes, units and dossiers. Study maps are a separate demand."""
    for module_file in sorted((root / "curriculum" / "modules").glob("*/module.yaml")):
        if (module_id := _load_module(repo, module_file)) is not None:
            for unit_file in sorted((module_file.parent / "units").glob("*/unit.yaml")):
                _load_unit(repo, unit_file, module_id, study_maps=study_maps, syntheses=syntheses)


def load_dossier_owners(repo: Repo, module_ids: tuple[str, ...], unit_ids: tuple[str, ...]) -> bool:
    """Hydrate approved dossier owners against an already proved curriculum inventory.

    Compare the current file counts with the validated ID counts, then check
    the owner and module IDs from each parsed file. The caller falls back to
    the complete loader if a candidate cannot be resolved.
    """
    module_files = sorted((repo.root / "curriculum" / "modules").glob("*/module.yaml"))
    units_by_file = {
        module: sorted((module.parent / "units").glob("*/unit.yaml")) for module in module_files
    }
    if len(module_files) != len(module_ids) or sum(map(len, units_by_file.values())) != len(unit_ids):
        return False

    for module_file, units in units_by_file.items():
        owners = [file for file in units if file.with_name("material-synthesis.yaml").is_file()]
        if not owners:
            continue
        module_id = _load_module(repo, module_file)
        if module_id is None or module_id not in module_ids:
            return False
        for file in owners:
            _load_unit(repo, file, module_id, study_maps=False)
    return (set(repo.units) <= set(unit_ids) and len(repo.units) == len(repo.unit_material_syntheses)
            and not (repo.parse_failures or repo.duplicate_ids))


def load_resume_pointer(repo: Repo, root: Path) -> None:
    resume_file = root / "curriculum" / "resume.yaml"
    if not resume_file.is_file():
        return
    try:
        repo.resume_pointer = _load_yaml(resume_file, root)
        repo.resume_pointer_path = resume_file
    except LoaderError as exc:
        repo.parse_failures.append((resume_file, str(exc)))


def load_quarantine_boundary(repo: Repo, root: Path) -> None:
    """Read only the sealed boundary index, never the quarantined workspace or
    its prospective resource menus. This permits historical provenance IDs to
    remain resolvable without leaking quarantined content into the model."""
    quarantine_index = root / "curriculum" / "quarantine" / "index.yaml"
    if not quarantine_index.is_file():
        return
    try:
        quarantine_data = _load_yaml(quarantine_index, root)
    except LoaderError as exc:
        repo.parse_failures.append((quarantine_index, str(exc)))
        return
    for wid in quarantine_data.get("workspace_ids", []) or []:
        if isinstance(wid, str):
            repo.quarantined_workspace_ids.add(wid)
