"""First-class projects, workspaces and transaction receipts."""

from __future__ import annotations

import yaml

from learning_os.derive.validation.advisories import workspace_neglect_issues
from learning_os.derive.validation.receipt_cache import receipt_file_issues
from learning_os.derive.validation.revision_ledger import revision_ledger_issues
from learning_os.domain.failures import TransactionFailure
from learning_os.domain.validation import REQUIRED_WORKSPACE_SECTIONS
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.revisions import load_revisions


class ChecksProjects:
    """Mixed into Validator; see rules/core.py."""
    def check_projects(self):
        r = self.repo
        canonical = {**dict.fromkeys(r.units, "unit"),
                     **dict.fromkeys(r.workspaces, "workspace"),
                     **{key: "module" for key, row in r.modules.items()
                        if not row.get("compatibility_only")}}
        shadowed = set(canonical)

        def remember_identities(value):
            if isinstance(value, dict):
                if isinstance(value.get("id"), str):
                    shadowed.add(value["id"])
                for child in value.values():
                    remember_identities(child)
            elif isinstance(value, list):
                for child in value:
                    remember_identities(child)

        for old_id, target_id in r.project_aliases.items():
            where = self._rel(r.project_aliases_path) if r.project_aliases_path else "projects/aliases.yaml"
            if target_id not in canonical:
                self.err("REF-PROJECT",
                         f"compatibility alias '{old_id}' targets unknown canonical owner '{target_id}'", where)
            if old_id == target_id or target_id in r.project_aliases:
                self.err("PROJECT-ALIAS",
                         f"compatibility alias '{old_id}' must be a direct owner redirect", where)
            if old_id in shadowed:
                self.err("PROJECT-ALIAS",
                         f"compatibility alias '{old_id}' shadows a canonical owner", where)

    def check_workspaces(self):
        r = self.repo
        for ws in r.active_workspaces():
            where = self._rel(ws.path)
            for heading in REQUIRED_WORKSPACE_SECTIONS:
                if ws.section(heading) is None:
                    self.err("WS-SECTION",
                             f"workspace '{ws.id}' is missing required body section '## {heading}'",
                             where)
        non_standing = [w for w in r.active_workspaces() if not w.standing]
        if len(non_standing) > 7:
            self.warn("WS-COUNT",
                      f"{len(non_standing)} non-standing active workspaces (target 3-7; finish or "
                      "archive something first)")
        # Neglect signal: active non-standing workspace untouched (per Git) for 21+ days
        self.issues.extend(workspace_neglect_issues(r))

    def check_transaction_receipts(self):
        # DEFERRED (JF-13 rebuild, 2026-09-26): detection is here, but
        # rebuilding the ledgers from receipts stays unbuilt. Audited then:
        # 301 receipts, 63 without idempotency keys (idempotency is not
        # rebuildable from receipts alone), and one real chain hole
        # (unit/study-map-aml-l10 1→2 on 2026-08-22) that naive max-after
        # replay would launder. The unblocker is recording idempotency
        # keys on every receipt going forward, plus quarantine-token
        # enforcement on the commit path — a write-path change, not a
        # reader. Until then a rebuild tool would be a false recovery.
        directory = self.repo.root / "operations" / "transactions"
        if not directory.is_dir():
            return
        try:
            load_revisions(self.repo.root)
        except TransactionFailure as exc:
            self.err(
                "TRANSACTION-REVISIONS",
                str(exc),
                "operations/transactions/revisions.yaml",
            )
        # The idempotency ledger is replay's only memory: an unreadable one
        # fails closed at commit time, but validate stayed silent over it
        # (JF-13/L2). A missing file is fine (no gateway writes yet).
        from learning_os.store.evidence import load_idempotency_entries as _load_idempotency_entries
        try:
            _load_idempotency_entries(self.repo.root)
        except TransactionFailure as exc:
            self.err(
                "TRANSACTION-IDEMPOTENCY",
                str(exc),
                "operations/transactions/idempotency.yaml",
            )
        # Committed history against the live ledger: the receipt pass hands
        # back each receipt's cached revision claims (and parsed body when
        # schema-clean), so neither this nor the ledger pass re-parses it.
        claims = receipt_file_issues(self)
        revision_ledger_issues(self, claims)
        parsed_receipts = {
            claim.rel: claim.parsed
            for claim in claims
            if claim.parsed is not None
        }

        # Per-path SHA-256 chain continuity across plan/module/program/source-map
        # records, sharing core analysis with tools/receipt_drift.py.
        from learning_os.store.receipt_chain import (
            CHAIN_BASELINE_RELATIVE,
            CHAIN_BASELINE_SCHEMA,
            analyze_receipt_chain,
            is_learner_prose_path,
        )

        def _check_baseline_schema(data: dict) -> bool:
            before = len(self.issues)
            self._schema_check(CHAIN_BASELINE_SCHEMA, data, CHAIN_BASELINE_RELATIVE)
            return len(self.issues) == before

        chain_analysis = analyze_receipt_chain(
            self.repo.root, schema_check=_check_baseline_schema,
            targets_root=self.receipt_targets_root, parsed=parsed_receipts,
        )
        for error in chain_analysis.baseline.errors:
            self.err("TRANSACTION-CHAIN-BASELINE", error, CHAIN_BASELINE_RELATIVE)
        for brk in chain_analysis.active_chain_breaks:
            if not brk.get("gated"):
                continue
            self.err(
                "TRANSACTION-CHAIN-BREAK",
                f"receipt chain break on '{brk['path']}': sha256_before "
                f"{brk['actual_sha256_before']} does not match prior receipt "
                f"{brk['previous_receipt']} sha256_after {brk['expected_sha256_before']}",
                f"operations/transactions/{brk['receipt']}.yaml",
            )
        for drift in chain_analysis.unbaselined_drift:
            note = drift.get("note") or "bytes differ from the last receipt"
            message = (
                f"unbaselined on-disk drift on '{drift['path']}' since receipt "
                f"{drift['receipt']} ({note}: expected {drift['expected']}, "
                f"actual {drift['actual']})"
            )
            if is_learner_prose_path(str(drift["path"])) and drift["actual"] is not None:
                # The learner's own Markdown, edited in place: say so, never
                # freeze the gateway over it (D-03, amended 2026-11-20).
                self.warn("TRANSACTION-DRIFT-PROSE", message, str(drift["path"]))
            else:
                self.err("TRANSACTION-DRIFT", message, str(drift["path"]))

        # Cross-check every idempotency ledger entry against its receipt.
        from learning_os.store.evidence import verify_idempotency_ledger_rows

        try:
            idempotency_errors, unverified_delegations = verify_idempotency_ledger_rows(
                self.repo.root, check_catalog_scopes=False,
                targets_root=self.receipt_targets_root,
                parsed_receipts=parsed_receipts,
            )
        except TransactionFailure:
            idempotency_errors, unverified_delegations = [], []
        for key, message in idempotency_errors:
            self.err(
                "TRANSACTION-IDEMPOTENCY",
                f"idempotency row '{key}': {message}",
                "operations/transactions/idempotency.yaml",
            )
        for key in unverified_delegations:
            self.warn(
                "TRANSACTION-DELIVERY-UNVERIFIED",
                f"idempotency row '{key}': delegated authority is unverified "
                "because the approved delivery bundle is absent",
                "operations/transactions/idempotency.yaml",
            )

    def check_ai_action_requests(self):
        from learning_os.store.ai_actions.support import REQUEST_ID_PATTERN, REQUEST_ID_RE
        directory = self.repo.root / "operations" / "ai-actions" / "requests"
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("*/request.yaml")):
            try:
                data = yaml.load(
                    path.read_text(encoding="utf-8"), Loader=UniqueKeySafeLoader,
                ) or {}
            except Exception as exc:  # noqa: BLE001 - report as validation issue
                self.err("AI-REQUEST-BUNDLE", f"cannot parse request bundle: {exc}",
                         self._rel(path))
                continue
            if not isinstance(data, dict):
                self.err("AI-REQUEST-BUNDLE", "request bundle must contain a mapping",
                         self._rel(path))
                continue
            request_id = data.get("id")
            # The projection publishes this id verbatim into the manifest,
            # whose schema only accepts the ai-request pattern: anything else
            # breaks every projection read while validating clean (JF-08).
            if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
                self.err("AI-REQUEST-ID",
                         f"request id {request_id!r} does not match {REQUEST_ID_PATTERN!r}; "
                         "remove or rename the bundle so reads can publish the manifest",
                         self._rel(path))
