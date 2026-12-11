---
id: note-demo-claims
type: note
role: reference
title: Demo book, page 1 — canonical claims
created: '2026-12-11'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
material_analysis:
  resolution: resolved
  material: source-demo-book/book.pdf
  source_id: source-demo-book
  recorded_source_digest: 61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6
  live_source_digest: 61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6
  inspected_range:
    start: 1
    end: 1
  frozen_input_sha256: bc2244d553cc2f4b887527a2e811ca857b892145723e7d7bb22c0b845c7eef50
  frozen_input_bytes: 638
claims:
- claim_id: claim-fixture-names-source
  statement: The fixture book names its source.
  evidence_anchors:
  - anchor_id: anchor-0207cf20d1c9079923f2b789
    anchor_sha256: 0207cf20d1c9079923f2b789890dc29201815bb1eb7f61d90297478248d59cb6
    source_id: source-demo-book
    material_relpath: source-demo-book/book.pdf
    material_sha256: 61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6
    evidence_type: text-quote
    normalization_version: nfc-ws-v1
    locator:
      kind: pdf-pages
      page_start: 1
      page_end: 1
    evidence:
      exact_quote: Fixture book for source-demo-book
      quote_sha256: 72263cf2ca9ed9c8e9aaa7598b77e64a6c284dba69945490626f59b24c9bd248
    admission_verification:
      status: text-matched
      extractor: pypdf
      checked_at: '2026-12-11T11:00:00Z'
  assessments:
  - assessment_id: assess-82de5d57432269c3d948fbdd
    claim_sha256: 05f7d8576e03f1ecf725b84bac1e06df4f7b87bb5a7dc96402dcf2d16a66fda1
    evidence_digests:
    - 0207cf20d1c9079923f2b789890dc29201815bb1eb7f61d90297478248d59cb6
    - 61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6
    recorded_at_note_revision: 1
    support_verdict: supports
    method: human-review
    reviewer_kind: human
    reviewer_id: aram
    assessed_at: '2026-12-11T12:00:00Z'
    rationale: The quoted line names the source.
  claim_sha256: 05f7d8576e03f1ecf725b84bac1e06df4f7b87bb5a7dc96402dcf2d16a66fda1
- claim_id: claim-fixture-is-demo
  statement: The fixture book is a demonstration text.
  evidence_anchors:
  - anchor_id: anchor-0207cf20d1c9079923f2b789
    anchor_sha256: 0207cf20d1c9079923f2b789890dc29201815bb1eb7f61d90297478248d59cb6
    source_id: source-demo-book
    material_relpath: source-demo-book/book.pdf
    material_sha256: 61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6
    evidence_type: text-quote
    normalization_version: nfc-ws-v1
    locator:
      kind: pdf-pages
      page_start: 1
      page_end: 1
    evidence:
      exact_quote: Fixture book for source-demo-book
      quote_sha256: 72263cf2ca9ed9c8e9aaa7598b77e64a6c284dba69945490626f59b24c9bd248
    admission_verification:
      status: text-matched
      extractor: pypdf
      checked_at: '2026-12-11T11:00:00Z'
  assessments: []
  claim_sha256: 2317d995d5c6c5421649308a23eab7103c371b2664a4d6fd11a96d45cf95ce17
---

# Fixture book, page 1

What the page says.

## Claims

<!-- los-claim:begin id=claim-fixture-names-source -->
> **Statement:** The fixture book names its source.
- *Primary evidence:* `source-demo-book` · `source-demo-book/book.pdf` · physical p. 1 · “Fixture book for source-demo-book”
<!-- los-claim:end id=claim-fixture-names-source -->

<!-- los-claim:begin id=claim-fixture-is-demo -->
> **Statement:** The fixture book is a demonstration text.
- *Primary evidence:* `source-demo-book` · `source-demo-book/book.pdf` · physical p. 1 · “Fixture book for source-demo-book”
<!-- los-claim:end id=claim-fixture-is-demo -->
