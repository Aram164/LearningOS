Knowledge Consolidation III attached 15 PDFs through reviewed source revisions and synced the materials manifest through the gateway. The source-ingest procedure points at a Python placement map to give a new folder its `.flat/source-…` alias. The knowledge-only campaign created and verified those aliases without changing implementation.

On Core baseline `3bfd37a` (macOS), a disposable tree with one valid `.flat/source-c3-probe` alias to an existing folder absent from `PLACEMENT` reproduced this output from `tools/build_materials_tree.py --apply --materials-root <disposable-tree>`:

    NOTE 1 stale .flat symlink(s) no longer in PLACEMENT; remove by hand: source-c3-probe
    placed: 0/115; flat links: 1

The link is retained and resolves. In the campaign, removing the corresponding aliases would break the source bindings that were just attached (first and last receipts `transaction-20261206-090540-001` and `transaction-20261206-090932-001`). The live placement command was left untouched. Implementation evidence is `tools/build_materials_tree.py:66,352–411,474–479` and the placement step in `system/procedures/add-or-evaluate-a-source.md`.

Investigate a supported knowledge-only route to declare and preserve a checked placement. Acceptance: a valid reviewed alias survives repeat layout application, functional bindings are distinguished from truly stale links, and path and collision checks still refuse unsafe targets.

Filed as [LearningOS #110](https://github.com/Aram164/LearningOS/issues/110).
