"""Check a document against its schema, and a large one part by part.

The registries and the published view hold thousands of records, and an
ordinary change touches one. What satisfied its schema satisfies it again when
neither has changed, so the answer is remembered by content: for a small
document as a whole, for a large one also for each record in it.

This says yes or nothing. "No" means "not proven here": the caller then runs the
complete check, which alone words the errors.
"""

from __future__ import annotations

import hashlib
import marshal
from collections.abc import Iterable
from typing import Protocol

from learning_os.store.derived.remembered import Remembered, content_key

#: Below this many bytes a document is one part: checking it costs a few
#: milliseconds, and splitting it would only make the memory longer.
_LARGE = 50_000
#: Keywords that describe and never decide.
_NOTES = frozenset({"$schema", "$id", "$defs", "$comment", "title", "description", "examples",
                    "default"})
#: The only keywords an object may have to be judged property by property.
_BY_PROPERTY = frozenset({"type", "required", "properties", "additionalProperties"})
#: The only keywords a list may have to be judged item by item.
_BY_ITEM = frozenset({"type", "items", "minItems", "maxItems", "uniqueItems"})


class SchemaValidator(Protocol):
    """What this needs of a ``jsonschema`` validator."""

    schema: object
    format_checker: object

    def evolve(self, *, schema: object) -> SchemaValidator: ...

    def is_valid(self, instance: object) -> bool: ...


def satisfies(
    validator: SchemaValidator, instance: object, *, schema_key: str, memory: Remembered,
    always_new: bool = False,
) -> bool:
    """Whether ``instance`` provably satisfies the schema of ``validator``.

    ``schema_key`` names the exact schema and everything it refers to. A
    document that differs on every run (``always_new``) goes straight to its
    parts.
    """
    place = schema_key if validator.format_checker is None else f"{schema_key}+formats"
    judge = _by_parts if always_new else _satisfies
    return judge(validator, validator.schema, instance, place, memory)


def _satisfies(validator: SchemaValidator, schema: object, value: object, place: str,
               memory: Remembered) -> bool:
    try:
        # Exact, unlike JSON: a tuple is not a list here, and 1 is not True.
        spelled = marshal.dumps(value, 2)  # type: ignore[arg-type]
    except ValueError:
        return False
    key = content_key(place, hashlib.sha256(spelled).hexdigest())
    if memory.knows(key):
        return True
    good = (_by_parts if len(spelled) > _LARGE else _at_once)(
        validator, schema, value, place, memory)
    if good:
        memory.put(key, True)
    return good


def _at_once(validator: SchemaValidator, schema: object, value: object, _place: str,
             _memory: Remembered) -> bool:
    return validator.evolve(schema=schema).is_valid(value)


def _by_parts(validator: SchemaValidator, schema: object, value: object, place: str,
              memory: Remembered) -> bool:
    rules = set(schema) - _NOTES if isinstance(schema, dict) else set()
    parts: Iterable[tuple[object, object, str]]
    if isinstance(schema, dict) and isinstance(value, dict) \
            and "properties" in rules and rules <= _BY_PROPERTY:
        rest = {name: schema[name] for name in ("type", "required") if name in schema}
        known, other = schema["properties"], schema.get("additionalProperties", True)
        parts = ((known[name], part, _step(place, name)) if name in known
                 else (other, part, f"{place}/~any") for name, part in value.items())
    elif isinstance(schema, dict) and isinstance(value, list) \
            and "items" in rules and rules <= _BY_ITEM:
        rest = {name: rule for name, rule in schema.items() if name != "items"}
        parts = ((schema["items"], item, f"{place}/~item") for item in value)
    else:
        return _at_once(validator, schema, value, place, memory)
    return _at_once(validator, rest, value, place, memory) and all(
        _satisfies(validator, rule, part, step, memory) for rule, part, step in parts)


def _step(place: str, name: object) -> str:
    """One pointer step; ``~`` stays free for the steps that are not names."""
    return f"{place}/{str(name).replace('~', '~0').replace('/', '~1')}"
