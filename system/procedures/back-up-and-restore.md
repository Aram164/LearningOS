---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Back up and restore (WORKFLOWS §31)

Executable transcript of the backup drill: manifest the three
roots, copy them beside the manifest, and verify the restore both
ways. The fixture ships Core and materials siblings but no UI
sibling, so the drill copies the pair's UI checkout (minus its
`.git`, which the manifest never inventories) and completes its
declared plugin set with a labeled `build-info.json` stand-in —
the checkout itself lacks that declared asset, and the UI stays
untouched. A tampered restored byte fails the drill.
`tests/test_procedures.py` runs it with Scrut; `<REPO>` comes from
the `LOS_REPO` environment variable the test sets.

## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## Stage the drill UI from the pair checkout

```scrut
$ mkdir -p "$TMPDIR/backup" && cp -a "$LOS_REPO/../obsidian-ui" "$TMPDIR/backup/ui-src" && rm -rf "$TMPDIR/backup/ui-src/.git" && cat > "$TMPDIR/backup/ui-src/plugin/build-info.json" <<'EOF'
> {"stand_in": true, "note": "S10 drill: the pair checkout lacks its declared build-info.json."}
> EOF
```

## Manifest the three roots outside every root

Take the backup:

1. run `los backup-manifest --out /path/outside/every/root/manifest.json`
   (`--ui-root` / `--materials-root` override the sibling defaults). The
   command refuses a path inside any backed-up root, writes atomically,
   and prints a short summary (roots, entry count, aggregate digest,
   path) instead of the megabyte of JSON — the full manifest stays
   available behind the explicit `--stdout` flag. If plugin `data.json`
   holds credentials or malformed JSON and you intentionally want a
   canonical-only degraded backup without plugin state, pass
   `--skip-plugin-state` (`plugin_state.coverage: "excluded-by-operator"`,
   excluded from inventory and restore);
2. copy the three roots beside the manifest (`cp -a` each authority);
   recovery pairs the restored data with a Core checkout at the commit
   the manifest's `provenance` records;
3. after any restore — and as a drill before relying on one — run
   `los backup-verify --manifest manifest.json --restored-core … --restored-ui …
   --restored-materials …`. `--checksums-only` checks integrity without
   executing restored code; the full form additionally runs the restored
   installer in dry-run mode with projection, validation, and restored UI
   bundle smoke checks.

Bind this drill's entry count: the paired UI's allowlisted source inventory
changes with its commit. Later reads and verification must agree with that
same count; the inventory check below also requires all three roots and the
declared plugin set.

```scrut {interpolated: true}
$ los backup-manifest --ui-root "$TMPDIR/backup/ui-src" --out "$TMPDIR/backup/manifest.json" > "$TMPDIR/backup/summary.json" && eval "$(cat "$TMPDIR/backup/summary.json" | $H/los-bind BACKUP_AGGREGATE '$.aggregate_sha256')" && eval "$(cat "$TMPDIR/backup/summary.json" | $H/los-bind BACKUP_ENTRIES '$.entries')" && cat "$TMPDIR/backup/summary.json" | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["ok"]); print(d["roots"]); print(d["entries"]); print(d["aggregate_sha256"])'
True
['core', 'materials', 'ui']
$BACKUP_ENTRIES
$BACKUP_AGGREGATE
```

## The inventory covers all three roots and the declared plugin set

```scrut
$ $LOS_REPO/.venv/bin/python - <<'PY'
> import json, os
> from pathlib import Path
> backup = Path(os.environ["TMPDIR"]) / "backup"
> manifest = json.loads((backup / "manifest.json").read_text())
> inventory = {(entry["root"], entry["path"]) for entry in manifest["entries"]}
> required = {("core", "system/contracts/backup-roots.yaml"), ("materials", "source-demo-book/book.pdf"), ("ui", "src/main.ts"), ("ui", "plugin-assets.json")}
> assets = json.loads((backup / "ui-src/plugin-assets.json").read_text())
> required.update(("ui", f"plugin/{name}") for name in assets["shipped"])
> assert required <= inventory, sorted(required - inventory)
> assert {root for root, _ in inventory} == {"core", "materials", "ui"}
> assert len(manifest["entries"]) == int(os.environ["BACKUP_ENTRIES"])
> print("three roots and declared plugin assets included")
> PY
three roots and declared plugin assets included
```

## The manifest binds data to Core's commit

Compare the manifest's data contract version with the fixture's declaration.

```scrut {interpolated: true}
$ $LOS_REPO/.venv/bin/python - <<'PY'
> import json, os
> from pathlib import Path
> import yaml
> manifest_path = Path(os.environ["TMPDIR"]) / "backup/manifest.json"
> contract_path = Path(os.environ["LOS_FX"]) / "system/contracts/data-contract.yaml"
> manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
> declared = yaml.safe_load(contract_path.read_text(encoding="utf-8"))["contract_version"]
> provenance = manifest["provenance"]
> recorded = provenance["data_contract_version"]
> assert recorded == declared, f"backup recorded data contract {recorded!r}, expected {declared!r}"
> print(len(manifest["entries"]))
> print(manifest["aggregate_sha256"])
> print(provenance["core"]["commit"] is not None, provenance["ui"]["commit"])
> PY
$BACKUP_ENTRIES
$BACKUP_AGGREGATE
True None
```

## The full manifest stays behind the explicit flag

```scrut {interpolated: true}
$ los backup-manifest --ui-root "$TMPDIR/backup/ui-src" --stdout | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(len(d["entries"])); print(sorted({e["root"] for e in d["entries"]})); print(d["aggregate_sha256"])'
$BACKUP_ENTRIES
['core', 'materials', 'ui']
$BACKUP_AGGREGATE
```

## Capture the pre-refusal state

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import glob,json,os,sys; sys.path.insert(0, os.environ["LOS_REPO"]+"/tools"); from learning_os.store.fingerprint import canonical_fingerprint; from pathlib import Path; st={"fp": canonical_fingerprint(Path(".")), "rc": sorted(glob.glob("operations/transactions/transaction-*.yaml"))}; json.dump(st, open(os.environ["TMPDIR"]+"/fp-refuse-manifest.json", "w")); print("captured", len(st["rc"]))'
captured 1
```

## A manifest path inside a backed-up root is refused

```scrut {output_stream: stderr}
$ los backup-manifest --ui-root "$TMPDIR/backup/ui-src" --out manifest.json
los: INVALID_REQUEST: refusing to write the manifest inside the backed-up core root: manifest.json
[2]
```

## The refusal added no receipt and moved no canonical byte

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import glob,json,os,sys; sys.path.insert(0, os.environ["LOS_REPO"]+"/tools"); from learning_os.store.fingerprint import canonical_fingerprint; from pathlib import Path; st=json.load(open(os.environ["TMPDIR"]+"/fp-refuse-manifest.json")); fp=canonical_fingerprint(Path(".")); rc=sorted(glob.glob("operations/transactions/transaction-*.yaml")); assert fp==st["fp"], (fp, st["fp"]); assert rc==st["rc"], (rc, st["rc"]); print("unchanged")'
unchanged
```

## Copy the three roots beside the manifest

```scrut
$ cp -a "$LOS_FX" "$TMPDIR/backup/restored-core" && cp -a "$(dirname "$LOS_FX")/materials" "$TMPDIR/backup/restored-materials" && cp -a "$TMPDIR/backup/ui-src" "$TMPDIR/backup/restored-ui"
```

## The copies match their authorities

```scrut
$ diff -r -q "$LOS_FX" "$TMPDIR/backup/restored-core" && diff -r -q "$(dirname "$LOS_FX")/materials" "$TMPDIR/backup/restored-materials" && diff -r -q "$TMPDIR/backup/ui-src" "$TMPDIR/backup/restored-ui" && echo "copies match"
copies match
```

## Verify the restore without executing restored code

```scrut {interpolated: true}
$ los backup-verify --manifest "$TMPDIR/backup/manifest.json" --restored-core "$TMPDIR/backup/restored-core" --restored-ui "$TMPDIR/backup/restored-ui" --restored-materials "$TMPDIR/backup/restored-materials" --checksums-only
{"ok":true,"checked":$BACKUP_ENTRIES,"issues":[]}
```

## Verify the restore in full

```scrut
$ los backup-verify --manifest "$TMPDIR/backup/manifest.json" --restored-core "$TMPDIR/backup/restored-core" --restored-ui "$TMPDIR/backup/restored-ui" --restored-materials "$TMPDIR/backup/restored-materials" | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["ok"]); [print(c["id"], c["ok"]) for c in d["checks"]]; print(d["manual_ui_open_required"])'
True
checksums True
restore-provenance True
plugin-state-coverage True
materials-alias-layer True
canonical-validation True
projection-regeneration True
ui-contract-lock True
ui-asset-declaration True
ui-install-preflight True
ui-bundle-smoke True
True
```

## A tampered restored byte fails the drill

```scrut {interpolated: true}
$ printf 'tamper' >> "$TMPDIR/backup/restored-materials/source-demo-book/book.pdf" && los backup-verify --manifest "$TMPDIR/backup/manifest.json" --restored-core "$TMPDIR/backup/restored-core" --restored-ui "$TMPDIR/backup/restored-ui" --restored-materials "$TMPDIR/backup/restored-materials" --checksums-only >"$TMPDIR/backup/tamper-out.txt" 2>&1; echo "exit=$?"; cat "$TMPDIR/backup/tamper-out.txt"
exit=1
{"ok":false,"checked":$BACKUP_ENTRIES,"issues":[{"root":"materials","path":"source-demo-book/book.pdf","issue":"checksum-mismatch"}]}
```

## The fixture itself still validates

```scrut
$ los validate | tail -n 1
0 error(s), 13 warning(s) — OK
```

## Stage verified plugin state before enabling the UI

Keep Obsidian closed on the restored vault until the copy passes full verification.
Before staging, run `backup-verify` on the restored tree and do not stage from
a backup that fails verification. If the manifest reports plugin state present,
create the private staging directory `.obsidian/learningos-ui-restore/` inside
the restored vault (outside the installed plugin directory, so `install:status`
stays strict about the plugin directory's own contents). Copy the verified
backup manifest there as `manifest.json` and move the restored copy of
`data.json` from the plugin directory into that staging directory. Leave
the backup source untouched. Enable the plugin with no active `data.json` in its
directory. The plugin strictly validates the staged manifest and state
(inventory and aggregate digests, provenance and data-contract binding,
no credential-bearing or malformed plugin state, and no
`excluded-by-operator` coverage), verifies the restored projection with Core,
reconciles the recorded intent, and saves the projected settings through its
normal settings queue. This verification trusts the local filesystem: an
attacker who can rewrite both the staged manifest and state can forge a
self-consistent pair, so stage only from media you trust. A subsequent launch with
an active `data.json` follows ordinary startup.

Use the restore notice and Diagnostics to review the resulting state. Core-proven
commits become history. A receipt miss with current guards allows an explicit
retry from Diagnostics. Stale or unverifiable intents remain attached as evidence
and have no retry action. The staging directory retains the verified input for
the operator's evidence review. A manifest that predates plugin-state coverage
provides no plugin state to stage.
