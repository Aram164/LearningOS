"""Single source of truth for the atomic batch-note shape.

``note.analysis.save_batch`` validates the same bundle in two places: the
gateway payload schema (derived, so agents can discover the contract) and
the handler (for direct CLI use and defense in depth). Both import these
definitions, so a future edit touches this module and regenerates — never
two hand-kept copies. The generated
``system/schema/capabilities/note.analysis.save_batch.schema.json`` remains
an output of ``tools/generate_capability_schemas.py``, not a third place
to edit.
"""

from __future__ import annotations

#: Fields the handler accepts at each bundle level; anything else refuses.
#: The ordered tuple is the published order for refusals and discovery.
ANALYSIS_FIELDS_ORDERED = ("id", "title", "path", "binding", "concepts", "claims")
ANALYSIS_FIELDS = frozenset(ANALYSIS_FIELDS_ORDERED)
BATCH_FIELDS = frozenset({"notes"})
BATCH_ITEM_FIELDS = frozenset({"analysis", "body_file", "body_file_sha256"})

#: Stored-record fields the handler sets on every saved analysis; the role
#: is always ``reference``. Sending them refuses, so the refusal names them
#: alongside the accepted input fields.
ANALYSIS_HANDLER_OWNED = ("type", "created", "state", "authorship", "semantic_review")

#: Keys the gateway schema requires at each level, in published order.
BUNDLE_REQUIRED = ("notes",)
BATCH_ITEM_REQUIRED = ("analysis", "body_file", "body_file_sha256")
ANALYSIS_REQUIRED = ("id", "title", "path", "binding")

#: Notes per batch, enforced by schema and handler alike.
BATCH_MIN_NOTES = 1
BATCH_MAX_NOTES = 20

#: What a binding IS, in one sentence. Annotation-only: the boundary also
#: accepts the read surface's own spellings (``material://`` URIs,
#: ``sha256:``-prefixed digests) and normalizes them before any check, so a
#: validating inline shape would refuse at the gateway what the handler
#: accepts. Kept identical to the ``note.analysis.save`` payload_records
#: binding description in ``system/contracts/capabilities.yaml``.
BINDING_DESCRIPTION = (
    "Provenance binding per the material_analysis record in "
    "system/schema/note.schema.json (frozen_input_sha256/bytes are "
    "derived by note-analysis-prepare, never drafted)."
)

#: What ``claims`` is: annotation-only, for the same reason as the binding.
CLAIMS_DESCRIPTION = (
    "Canonical claims per the claims record in system/schema/note.schema.json, "
    "as note-analysis-prepare resolved them from claim drafts (anchors verified "
    "against live bytes, claim_sha256 derived, no judgments)."
)


def bundle_schema() -> dict:
    """The nested ``bundle`` subschema, built from the constants above.

    Binding internals stay an opaque object here: the ``material_analysis``
    contract already has exactly one copy in ``note.schema.json`` plus the
    handler's semantic checks, and this module must not become a second.
    The description points there instead of inlining.
    """
    return {
        "type": "object",
        "required": list(BUNDLE_REQUIRED),
        "additionalProperties": False,
        "properties": {
            "notes": {
                "type": "array",
                "minItems": BATCH_MIN_NOTES,
                "maxItems": BATCH_MAX_NOTES,
                "items": {
                    "type": "object",
                    "required": list(BATCH_ITEM_REQUIRED),
                    "additionalProperties": False,
                    "properties": {
                        "analysis": {
                            "type": "object",
                            "required": list(ANALYSIS_REQUIRED),
                            "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string"},
                                "title": {"type": "string"},
                                "path": {"type": "string"},
                                "binding": {"type": "object",
                                            "description": BINDING_DESCRIPTION},
                                # Spellings, not ids: the handler canonicalizes
                                # each entry against the registry, so the schema
                                # must not narrow what a legitimate alias is.
                                "concepts": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {"type": "string", "minLength": 1},
                                },
                                "claims": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {"type": "object"},
                                    "description": CLAIMS_DESCRIPTION,
                                },
                            },
                        },
                        "body_file": {"type": "string", "minLength": 1},
                        "body_file_sha256": {
                            "type": "string",
                            "pattern": "^sha256:[a-f0-9]{64}$",
                        },
                    },
                },
            },
        },
    }
