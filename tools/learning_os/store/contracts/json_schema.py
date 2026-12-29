"""Shared JSON-Schema enforcement for public read and write contracts."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable

from learning_os.store.derived.cache_registry import register_cache_clear as _register_cache_clear

_StatEntry = tuple[str, int, int, int, int, int]
_SchemaDirStatKey = tuple[_StatEntry, ...]
_REQUEST_SCHEMA_STAT_MEMO: contextvars.ContextVar[dict[str, _SchemaDirStatKey] | None] = (
    contextvars.ContextVar("json_schema_request_stat_memo", default=None)
)


@contextlib.contextmanager
def request_schema_stat_cache() -> Iterator[None]:
    """Memoize schema-directory scandir keys within one request/ReadSession boundary."""
    existing = _REQUEST_SCHEMA_STAT_MEMO.get()
    if existing is not None:
        yield
        return
    token = _REQUEST_SCHEMA_STAT_MEMO.set({})
    try:
        yield
    finally:
        _REQUEST_SCHEMA_STAT_MEMO.reset(token)

# --- formats ---------------------------------------------------------------
# jsonschema's FormatChecker() checks "date-time" and "uri" only when the
# optional rfc3339-validator / rfc3987 distributions are installed; without
# them both formats silently validate anything. The UI's Ajv (ajv-formats
# 3.0.1, full mode) enforces both. These checkers port ajv-formats' full
# definitions, so Core — the producer and the only writer — refuses what the
# UI would refuse, and the answer no longer depends on which optional
# packages happen to be installed. tests/test_contract_differential.py
# compares the two sides on a set of edge cases.

_DATE = re.compile(r"(\d\d\d\d)-(\d\d)-(\d\d)", re.ASCII)
_DAYS = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_TIME = re.compile(
    r"(\d\d):(\d\d):(\d\d(?:\.\d+)?)(z|([+-])(\d\d)(?::?(\d\d))?)?",
    re.ASCII | re.IGNORECASE)
_DATE_TIME_SEPARATOR = re.compile(r"t|\s", re.IGNORECASE)
_NOT_URI_FRAGMENT = re.compile(r"/|:")
_URI = re.compile(
    (
        r"(?:[a-z][a-z0-9+\-.]*:)(?:\/?\/(?:(?:[a-z0-9\-._~!$&'()*+,;=:]|%[0-9a-f]{2})*@)?(?:"
        r"\[(?:(?:(?:(?:[0-9a-f]{1,4}:){6}|::(?:[0-9a-f]{1,4}:){5}|(?:[0-9a-f]{1,4})?::(?:[0-9a"
        r"-f]{1,4}:){4}|(?:(?:[0-9a-f]{1,4}:){0,1}[0-9a-f]{1,4})?::(?:[0-9a-f]{1,4}:){3}|(?:(?"
        r":[0-9a-f]{1,4}:){0,2}[0-9a-f]{1,4})?::(?:[0-9a-f]{1,4}:){2}|(?:(?:[0-9a-f]{1,4}:){0,"
        r"3}[0-9a-f]{1,4})?::[0-9a-f]{1,4}:|(?:(?:[0-9a-f]{1,4}:){0,4}[0-9a-f]{1,4})?::)(?:[0-"
        r"9a-f]{1,4}:[0-9a-f]{1,4}|(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d"
        r"|[01]?\d\d?))|(?:(?:[0-9a-f]{1,4}:){0,5}[0-9a-f]{1,4})?::[0-9a-f]{1,4}|(?:(?:[0-9a-f"
        r"]{1,4}:){0,6}[0-9a-f]{1,4})?::)|[Vv][0-9a-f]+\.[a-z0-9\-._~!$&'()*+,;=:]+)\]|(?:(?:2"
        r"5[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)|(?:[a-z0-9\-._~!$&'"
        r"()*+,;=]|%[0-9a-f]{2})*)(?::\d*)?(?:\/(?:[a-z0-9\-._~!$&'()*+,;=:@]|%[0-9a-f]{2})*)*"
        r"|\/(?:(?:[a-z0-9\-._~!$&'()*+,;=:@]|%[0-9a-f]{2})+(?:\/(?:[a-z0-9\-._~!$&'()*+,;=:@]"
        r"|%[0-9a-f]{2})*)*)?|(?:[a-z0-9\-._~!$&'()*+,;=:@]|%[0-9a-f]{2})+(?:\/(?:[a-z0-9\-._~"
        r"!$&'()*+,;=:@]|%[0-9a-f]{2})*)*)(?:\?(?:[a-z0-9\-._~!$&'()*+,;=:@/?]|%[0-9a-f]{2})*)"
        r"?(?:#(?:[a-z0-9\-._~!$&'()*+,;=:@/?]|%[0-9a-f]{2})*)?"
    ),
    re.ASCII | re.IGNORECASE)


def _is_full_date(value: str) -> bool:
    match = _DATE.fullmatch(value)
    if match is None:
        return False
    year, month, day = (int(part) for part in match.groups())
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    return 1 <= month <= 12 and 1 <= day <= (29 if month == 2 and leap else _DAYS[month])


def _is_full_time(value: str) -> bool:
    match = _TIME.fullmatch(value)
    if match is None:
        return False
    hour, minute = int(match[1]), int(match[2])
    second = float(match[3])
    zone, sign = match[4], -1 if match[5] == "-" else 1
    zone_hour, zone_minute = int(match[6] or 0), int(match[7] or 0)
    if zone_hour > 23 or zone_minute > 59 or not zone:
        return False
    if hour <= 23 and minute <= 59 and second < 60:
        return True
    # A leap second is valid only at 23:59 UTC.
    utc_minute = minute - zone_minute * sign
    utc_hour = hour - zone_hour * sign - (1 if utc_minute < 0 else 0)
    return utc_hour in (23, -1) and utc_minute in (59, -1) and second < 61


def is_date_time(value: object) -> bool:
    """RFC 3339 date-time with a required offset, as ajv-formats checks it."""
    if not isinstance(value, str):
        return True
    parts = _DATE_TIME_SEPARATOR.split(value)
    return len(parts) == 2 and _is_full_date(parts[0]) and _is_full_time(parts[1])


def is_uri(value: object) -> bool:
    """An absolute RFC 3986 URI, as ajv-formats checks it."""
    if not isinstance(value, str):
        return True
    return bool(_NOT_URI_FRAGMENT.search(value)) and _URI.fullmatch(value) is not None


def core_format_checker() -> FormatChecker:
    """jsonschema's format checker, with Core's own date-time and uri checks."""
    checker = FormatChecker()
    checker.checks("date-time")(is_date_time)
    checker.checks("uri")(is_uri)
    return checker


def _schema_dir_stat_key(schema_dir: Path, *, strict: bool = True) -> _SchemaDirStatKey:
    """Single-pass os.scandir fingerprint of every *.schema.json in ``schema_dir``."""
    resolved = str(schema_dir.resolve())
    memo = _REQUEST_SCHEMA_STAT_MEMO.get()
    if memo is not None and resolved in memo:
        return memo[resolved]
    entries: list[_StatEntry] = []
    try:
        with os.scandir(schema_dir) as scan:
            for entry in scan:
                if not entry.name.endswith(".schema.json"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    if strict:
                        raise ContractValidationError(
                            f"cannot stat contract schema {entry.name}: {exc}"
                        ) from exc
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    if strict:
                        raise ContractValidationError(
                            f"contract schema must be a regular non-symlink file: {entry.name}"
                        )
                    continue
                entries.append(
                    (
                        entry.name,
                        st.st_dev,
                        st.st_ino,
                        st.st_size,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                    )
                )
    except FileNotFoundError:
        key: _SchemaDirStatKey = ()
    except OSError as exc:
        if strict:
            raise ContractValidationError(
                f"cannot read contract schema directory {schema_dir}: {exc}"
            ) from exc
        key = ()
    else:
        entries.sort(key=lambda row: row[0])
        key = tuple(entries)
    if memo is not None:
        memo[resolved] = key
    return key


def _file_stat_key(path: Path) -> _StatEntry:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ContractValidationError(
            f"contract schema must be a regular non-symlink file: {path.name}"
        )
    return (
        path.name,
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


@functools.lru_cache(maxsize=64)
def _cached_registry(
    resolved_dir: str,
    stat_key: _SchemaDirStatKey,
    *,
    strict: bool,
) -> Registry:
    schema_dir = Path(resolved_dir)
    registry = Registry()
    for name, *_rest in stat_key:
        candidate = schema_dir / name
        try:
            schema = json.loads(candidate.read_text(encoding="utf-8"))
            resource = Resource.from_contents(schema)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            if strict:
                raise ContractValidationError(
                    f"cannot register contract schema {name}: {exc}"
                ) from exc
            continue
        schema_id = schema.get("$id")
        if isinstance(schema_id, str) and schema_id:
            registry = registry.with_resource(schema_id, resource)
        alias = f"https://learningos.local/schema/{name}"
        if alias != schema_id:
            registry = registry.with_resource(alias, resource)
    return registry


@functools.lru_cache(maxsize=64)
def _cached_contract_validator(
    resolved_dir: str,
    schema_name: str,
    stat_key: _SchemaDirStatKey,
    use_format: bool,
    *,
    strict: bool,
    file_stat: _StatEntry | None = None,
) -> tuple[Draft202012Validator, str | None]:
    path = Path(resolved_dir) / schema_name
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractValidationError(
            f"cannot read contract schema {schema_name}: {exc}"
        ) from exc
    registry = _cached_registry(resolved_dir, stat_key, strict=strict) if stat_key else Registry()
    validator = Draft202012Validator(
        schema,
        registry=registry,
        format_checker=core_format_checker() if use_format else None,
    )
    title = schema.get("title")
    return validator, title if isinstance(title, str) and title else None


@functools.lru_cache(maxsize=64)
def _cached_definition_validator(
    resolved_dir: str,
    schema_name: str,
    definition: str,
    stat_key: _SchemaDirStatKey,
    use_format: bool,
    file_stat: _StatEntry,
) -> Draft202012Validator:
    path = Path(resolved_dir) / schema_name
    schema = json.loads(path.read_text(encoding="utf-8"))
    definitions = schema.get("$defs")
    if not isinstance(definitions, dict) or definition not in definitions:
        raise KeyError(f"{schema_name} defines no $defs.{definition}")
    document = {
        "$schema": schema.get(
            "$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$defs": definitions,
        "$ref": f"#/$defs/{definition}",
    }
    registry = _cached_registry(resolved_dir, stat_key, strict=False) if stat_key else Registry()
    return Draft202012Validator(
        document,
        registry=registry,
        format_checker=core_format_checker() if use_format else None,
    )


def clear_validator_caches() -> None:
    """Clear compiled JSON-Schema registries and validator LRUs."""
    _cached_registry.cache_clear()
    _cached_contract_validator.cache_clear()
    _cached_definition_validator.cache_clear()


_register_cache_clear("json_schema", clear_validator_caches)


def load_standalone_validator(
    schema_path: Path,
    *,
    format_checker: bool = False,
    local_references: bool = True,
) -> Draft202012Validator:
    """Compile a schema, registering sibling schemas only when they can be referenced."""
    resolved_dir = str(schema_path.parent.resolve())
    file_stat = _file_stat_key(schema_path)
    stat_key = _schema_dir_stat_key(schema_path.parent, strict=False) if local_references else ()
    validator, _ = _cached_contract_validator(
        resolved_dir,
        schema_path.name,
        stat_key,
        format_checker,
        strict=False,
        file_stat=file_stat,
    )
    return validator


def load_definition_validator(
    schema_path: Path,
    definition: str,
    *,
    format_checker: bool = False,
) -> Draft202012Validator:
    """Compile the validator for one named ``$defs`` entry of a schema file.

    The entry is wrapped in a document carrying the file's own ``$defs`` (and
    ``$schema``), so references between definitions keep resolving, and the
    directory snapshot is the same registry :func:`load_standalone_validator`
    uses. Raises :class:`KeyError` when the file does not define the entry.
    """
    resolved_dir = str(schema_path.parent.resolve())
    file_stat = _file_stat_key(schema_path)
    stat_key = _schema_dir_stat_key(schema_path.parent, strict=False)
    return _cached_definition_validator(
        resolved_dir,
        schema_path.name,
        definition,
        stat_key,
        format_checker,
        file_stat,
    )


def transaction_receipt_errors(
    schema_root: Path,
    receipt: Mapping[str, object],
    *,
    validator: Draft202012Validator | None = None,
) -> tuple[bool, list[ValidationError]]:
    """Return ``(schema_present, sorted_errors)`` for a transaction receipt."""
    if validator is None:
        schema_path = schema_root / "system" / "schema" / "transaction-receipt.schema.json"
        if not schema_path.is_file():
            return (False, [])
        validator = load_standalone_validator(schema_path, format_checker=True)
    errors = sorted(
        validator.iter_errors(receipt),
        key=lambda error: list(error.path),
    )
    return (True, errors)


class ContractValidationError(ValueError):
    """A value does not satisfy the producer-owned contract named by its schema."""


def schema_registry(schema_dir: Path) -> Registry:
    """Register every producer-owned schema so cross-schema refs fail closed."""
    stat_key = _schema_dir_stat_key(schema_dir, strict=True)
    return _cached_registry(str(schema_dir.resolve()), stat_key, strict=True)


def schema_dir_stat_key(root: Path, *, strict: bool = True) -> _SchemaDirStatKey:
    """Return the current stat signature of ``root/system/schema`` (request-memoized)."""
    return _schema_dir_stat_key(Path(root) / "system" / "schema", strict=strict)


def validate_contract(
    root: Path,
    schema_name: str,
    value: Any,
    *,
    label: str | None = None,
    registry: Registry | None = None,
) -> None:
    """Validate *value* against one schema under ``system/schema``.

    Public boundaries call this before emitting or persisting a value.  A
    missing schema is therefore a closed boundary, not an invitation to infer
    a shape from the current implementation.
    """
    path = root / "system" / "schema" / schema_name
    if not path.is_file():
        raise ContractValidationError(f"missing contract schema: {schema_name}")
    if registry is None:
        file_stat = _file_stat_key(path)
        stat_key = _schema_dir_stat_key(path.parent, strict=True)
        validator, title = _cached_contract_validator(
            str(path.parent.resolve()),
            schema_name,
            stat_key,
            True,
            strict=True,
            file_stat=file_stat,
        )
    else:
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ContractValidationError(
                f"cannot read contract schema {schema_name}: {exc}"
            ) from exc
        validator = Draft202012Validator(
            schema,
            registry=registry,
            format_checker=core_format_checker(),
        )
        raw_title = schema.get("title")
        title = raw_title if isinstance(raw_title, str) and raw_title else None

    try:
        errors = sorted(
            validator.iter_errors(value),
            key=lambda error: [str(part) for part in error.absolute_path],
        )
    except Unresolvable as exc:
        raise ContractValidationError(
            f"cannot resolve contract schema reference in {schema_name}: {exc}"
        ) from exc
    if not errors:
        return
    details = []
    for error in errors[:8]:
        location = "/".join(str(part) for part in error.absolute_path) or "<root>"
        details.append(f"{location}: {error.message}")
    name = label or title or schema_name
    raise ContractValidationError(f"{name} contract violation: {'; '.join(details)}")
