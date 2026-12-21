"""One strict JSON decoder for LearningOS trust boundaries (#123).

Python's ``json.loads`` keeps the *last* value of a duplicated object key and
accepts ``NaN``/``Infinity``; it also lets an exponent literal overflow to an
infinite float (``1e999``). Two parsers that disagree on such a document can
read different meanings from the same bytes, so every boundary where another
process, a provider stream or a caller hands Core JSON decodes it here: chat
protocol requests and gateway results, provider event streams, research and
keeper ingress, the study broker, and gateway capability inputs.

``StrictJSONError`` subclasses ``ValueError``, so callers that already treat a
malformed document as ``ValueError`` keep exactly that behaviour: a duplicated
key is malformed, never "the last one wins".
"""

from __future__ import annotations

import json
import math


class StrictJSONError(ValueError):
    """A JSON document is malformed, has a duplicated key, or a non-finite number."""


def _finite_float(token: str) -> float:
    """A JSON float literal, refusing one that overflows to +/-infinity (#R04)."""
    value = float(token)
    if not math.isfinite(value):
        raise StrictJSONError(f"non-finite JSON number: {token}")
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJSONError(f"duplicate JSON object key: {key!r}")
        out[key] = value
    return out


def _reject_constant(token: str) -> object:
    raise StrictJSONError(f"non-standard JSON constant: {token}")


def loads_strict(document: str | bytes | bytearray) -> object:
    """Decode one JSON document, refusing duplicate keys and non-finite numbers.

    Bytes must be strict UTF-8 without a BOM. Any
    decode or syntax error is re-raised as ``StrictJSONError``. A float literal
    that overflows to infinity is refused like a literal ``NaN``.
    """
    try:
        if isinstance(document, (bytes, bytearray)):
            # The bytes overload of json.loads auto-detects UTF-16/32 and strips BOMs.
            document = document.decode("utf-8", errors="strict")
        return json.loads(
            document, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except StrictJSONError:
        raise
    except (ValueError, RecursionError) as exc:
        raise StrictJSONError(str(exc)) from exc
