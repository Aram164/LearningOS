"""Reading files without deciding what they mean.

Every domain loader gets its bytes through here, which is why the defensive
posture is stated once: a file that cannot be parsed becomes a reported failure
and is skipped, never an exception that takes down the command the confused
operator ran first (`validate`).
"""

from __future__ import annotations

from pathlib import Path

import yaml
from yaml.constructor import ConstructorError

from learning_os.domain.vocabulary import FRONTMATTER_RE
from learning_os.store.derived.remembered import content_key, remembered
from learning_os.store.layout import PathBoundaryError, read_text_inside


class LoaderError(Exception):
    """Raised when a file cannot be parsed at all (structural failure)."""


# LibYAML accelerates scanning/composition; safe construction and our duplicate
# key checks remain the same. Pure Python remains supported on installations
# where PyYAML was built without the optional C extension.
_SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class UniqueKeySafeLoader(_SafeLoader):
    """SafeLoader that rejects duplicate explicit keys at every depth.

    Merge keys remain supported: an explicit key may intentionally override a
    merged default, while duplicate declarations in the same authored mapping
    are ambiguous and therefore structural failures.
    """

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            return super().construct_mapping(node, deep=deep)
        seen = set()
        for key_node, _value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=False)
            try:
                duplicate = key in seen
                seen.add(key)
            except TypeError as exc:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found an unhashable mapping key",
                    key_node.start_mark,
                ) from exc
            if duplicate:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
        return super().construct_mapping(node, deep=deep)


def _safe_yaml(text: str):
    return yaml.load(text, Loader=UniqueKeySafeLoader)


def safe_load(text: str | bytes):
    """``yaml.safe_load`` through LibYAML: the same values, about ten times faster."""
    return yaml.load(text, Loader=_SafeLoader)


def read_text(path: Path, root: Path, *, errors: str = "strict") -> str:
    try:
        return read_text_inside(root, path, errors=errors)
    except (OSError, PathBoundaryError) as exc:
        raise LoaderError(f"{path}: cannot read canonical file: {exc}") from exc


def _normalize(value):
    """YAML 1.1 auto-parses ISO dates; the schemas expect strings. Normalize
    recursively so the logical model is representation-independent."""
    import datetime as _dt
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    return value


def fast_dump(value: object, **options) -> str:
    """``yaml.safe_dump`` through LibYAML, for the machine's own ledgers.

    Both write the same bytes for the ids, hashes and paths a ledger holds.
    Prose keeps ``yaml.safe_dump``: the two may fold a long line differently.
    """
    return yaml.dump(value, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), **options)


def parsed_yaml(text: str, root: Path | None = None) -> object:
    """What one YAML text says, normalised. The same text is parsed only once."""
    memory = remembered("parsed-yaml", root)
    key = content_key(text)
    known = memory.get(key)
    if known is not None:
        return known
    value = _normalize(_safe_yaml(text))
    if isinstance(value, dict):
        memory.put(key, value)
    return value


def parse_frontmatter(text: str, path: Path) -> tuple[dict, str]:
    """Return (frontmatter dict, body) for a Markdown file."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    try:
        meta = parsed_yaml(m.group(1)) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - surfaced as issue upstream
        raise LoaderError(f"{path}: invalid YAML frontmatter: {exc}") from exc
    if not isinstance(meta, dict):
        raise LoaderError(f"{path}: frontmatter is not a mapping")
    return meta, text[m.end():]


def load_yaml(path: Path, root: Path) -> dict:
    text = read_text(path, root)
    try:
        data = parsed_yaml(text, root)
    except yaml.YAMLError as exc:
        raise LoaderError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise LoaderError(f"{path}: top level must be a mapping")
    return data


def load_registry(
    consolidated: Path, partition_dir: Path, key: str, *, root: Path
) -> tuple[list, list[Path], list[tuple[Path, str]]]:
    """Load a registry from its consolidated file and/or partition directory.

    Defensive (never assumes document shape): a malformed file or item is
    reported as a failure and skipped instead of crashing the load or letting
    non-mapping records into the model.
    """
    records: list = []
    origins: list[Path] = []
    failures: list[tuple[Path, str]] = []
    candidates: list[Path] = []
    if consolidated.exists():
        candidates.append(consolidated)
    if partition_dir.is_dir():
        candidates.extend(sorted(partition_dir.glob("*.yaml")))
    for f in candidates:
        try:
            data = load_yaml(f, root)
        except LoaderError as exc:
            failures.append((f, str(exc)))
            continue
        items = data.get(key, [])
        if items is None:
            items = []
        if not isinstance(items, list):
            failures.append((f, f"{f}: '{key}' must be a list"))
            continue
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                failures.append((f, f"{f}: {key}[{i}] is not a mapping — skipped"))
                continue
            records.append(item)
            origins.append(f)
    return records, origins, failures


def record_id(rec: dict) -> str | None:
    """The record's id if it is a non-empty string, else None (reject empties)."""
    rid = rec.get("id")
    if isinstance(rid, str) and rid.strip():
        return rid
    return None
