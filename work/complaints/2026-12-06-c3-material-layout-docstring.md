On Core baseline `3bfd37a`, the docstring in `tools/build_materials_tree.py:24` says the tool rebuilds `.flat/` from scratch. The current implementation creates or refreshes wanted aliases, retains symlinks outside the requested set, and reports them after application (`tools/build_materials_tree.py:352–411,474–479`).

Reproduced on macOS with a disposable materials root containing a valid pre-existing `.flat/source-c3-probe` symlink to a folder outside `PLACEMENT`. Run `tools/build_materials_tree.py --apply --materials-root <disposable-tree>` and inspect the same link afterward. The command emitted `NOTE 1 stale .flat symlink(s) no longer in PLACEMENT; remove by hand: source-c3-probe`. The symlink remained present and kept its previous target.

Accurate operator-facing documentation matters when reviewing additions backed by those aliases. Update the description to match the actual create/refresh and retention policy, and make the conditions for any manual cleanup explicit. This issue concerns documentation accuracy. The layout behavior can be handled independently.

Filed as [LearningOS #111](https://github.com/Aram164/LearningOS/issues/111).
