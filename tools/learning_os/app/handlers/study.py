"""The study agent's save and take-back handlers (ADR-031; Step 3).

`study.save` and `study.take-back` are admitted only at the `study-chat`
ingress or with a normal approval. The handlers live here; package 3.2 fills
the save path and package 3.3 the take-back path.
"""

from __future__ import annotations

STUDY_DELEGATION = "system/contracts/delegations/study-agent.yaml"
STUDY_CAPABILITIES = frozenset({"study.save", "study.take-back"})
