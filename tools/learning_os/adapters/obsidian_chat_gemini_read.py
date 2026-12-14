"""Read-only stdio endpoint for the pinned Gemini chat runtime."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import IO

TOOL_NAME = "los_read"
DESCRIPTION = (
    "Read scoped LearningOS evidence. material-search and research-context take a query; "
    "material-span takes the material path returned by this turn's material-search and uses "
    "its verified digest and pages; research-inspect takes an observation id; inspect reads "
    "the current curriculum scope; proposal-schema takes an allowed capability id."
)
OPERATIONS = (
    "material-search", "material-span", "research-context", "research-inspect",
    "inspect", "proposal-schema",
)
INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "operation": {"type": "string", "enum": list(OPERATIONS)},
        "argument": {"type": "string", "maxLength": 500},
        "mode": {"type": "string", "enum": ["lexical", "hybrid"]},
    },
    "required": ["operation"],
    "additionalProperties": False,
}
_MAX_MESSAGE = 16_384
_MAX_REPLY = 65_536
_MAX_READS = 16
_ALLOWED_PROPOSALS = frozenset({
    "stage.progress.update", "learner.stage-result.append", "stage.note.write",
    "research.capture", "note.create", "module.attempt.record", "module.status.update",
    "module.sitting.update", "program.semester.update", "workspace.next-action.update",
})


class ReadRefusal(ValueError):
    """The endpoint cannot serve the requested read under its trusted scope."""


class ReadEndpoint:
    def __init__(self, root: Path, module: str, unit: str, workspace: str) -> None:
        self.root = root
        self.module = module
        self.unit = unit
        self.workspace = workspace
        self.lookups: dict[str, tuple[str, str]] = {}
        self.remaining = _MAX_READS

    def _invoke(self, argv: list[str]) -> str:
        command = [sys.executable, "-B", str(self.root / "tools/los.py"), *argv]
        try:
            result = subprocess.run(
                command, cwd=self.root, timeout=25, capture_output=True, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReadRefusal("The read did not complete.") from exc
        if result.returncode:
            raise ReadRefusal("Core refused the read. Check the returned scope and evidence identifiers.")
        if len(result.stdout) > _MAX_REPLY:
            raise ReadRefusal("The read exceeded its response budget. Use a narrower query.")
        return result.stdout.decode("utf-8")

    def read(self, raw: object) -> str:
        if not isinstance(raw, dict) or raw.keys() - {"operation", "argument", "mode"}:
            raise ReadRefusal("Expected operation, optional argument and optional mode.")
        operation = raw.get("operation")
        argument = raw.get("argument", "")
        mode = raw.get("mode", "lexical")
        if operation not in OPERATIONS or mode not in ("lexical", "hybrid"):
            raise ReadRefusal("Unknown read operation or retrieval mode.")
        if not isinstance(argument, str) or len(argument) > 500 or "\0" in argument:
            raise ReadRefusal("Expected a text argument of at most 500 characters.")
        if self.remaining <= 0:
            raise ReadRefusal("Read limit reached for this turn.")
        self.remaining -= 1

        if operation == "inspect":
            target = self.unit or self.module
            if argument or not target:
                raise ReadRefusal("Inspect is available only for the current trusted curriculum scope.")
            return self._invoke(["inspect", "--json", "--", target])
        if operation == "proposal-schema":
            if argument not in _ALLOWED_PROPOSALS:
                raise ReadRefusal("Unknown chat proposal capability.")
            return (self.root / "tools/learning_os/adapters/obsidian_chat_proposals" /
                    f"{argument}.schema.json").read_text(encoding="utf-8")
        if operation == "research-inspect":
            if not self.workspace or not re.fullmatch(r"obs-[a-f0-9]{24}", argument):
                raise ReadRefusal("Expected an observation id within the current research workspace.")
            return self._invoke(["research-inspect", "--json", "--", argument])
        if operation == "material-span":
            locator = self.lookups.get(argument)
            if locator is None:
                raise ReadRefusal("Use a verified material path from this turn's material-search.")
            pages, digest = locator
            return self._invoke(["material-span", "--compact", "--extract",
                                 f"--material={argument}", f"--pages={pages}", f"--file-sha256={digest}"])
        if not argument.strip():
            raise ReadRefusal("A search query is required.")
        query_args = ["--mode", str(mode)]
        if self.unit:
            query_args.extend(("--unit", self.unit))
        if operation == "research-context":
            if self.module and not self.unit:
                raise ReadRefusal("Research context cannot narrow primary passages to a module. Use material-search.")
            if self.workspace:
                query_args.extend(("--workspace", self.workspace))
            return self._invoke(["research-context", "--budget-chars", "14000", *query_args, "--", argument])
        if self.module and not self.unit:
            query_args.extend(("--module", self.module))
        response = self._invoke(["material-search", "--compact", "--limit", "5", *query_args, "--", argument])
        for hit in json.loads(response).get("hits", []):
            reference = hit.get("material_reference")
            if reference:
                self.lookups[reference["material"]] = (reference["pages"], reference["file_sha256"])
        return response

    def dispatch(self, method: object, params: object) -> dict[str, object]:
        if method == "initialize":
            return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "learningos", "version": "1"}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [{"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA}]}
        if method != "tools/call" or not isinstance(params, dict) or params.get("name") != TOOL_NAME:
            raise ReadRefusal("Unknown endpoint method or tool.")
        try:
            text = self.read(params.get("arguments"))
            is_error = False
        except ReadRefusal as exc:
            text, is_error = str(exc), True
        except (OSError, ValueError):
            text, is_error = "The trusted read could not be completed.", True
        return {"content": [{"type": "text", "text": text}], "isError": is_error}


def serve(endpoint: ReadEndpoint, stdin: IO[bytes], stdout: IO[str]) -> None:
    while line := stdin.readline(_MAX_MESSAGE + 1):
        if len(line) > _MAX_MESSAGE or not line.endswith(b"\n"):
            return
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            reply["result"] = endpoint.dispatch(request.get("method"), request.get("params"))
        except ReadRefusal:
            reply["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(reply, ensure_ascii=False), file=stdout, flush=True)


if __name__ == "__main__":
    core_root, module_id, unit_id, workspace_id = sys.argv[1:]
    serve(ReadEndpoint(Path(core_root), module_id, unit_id, workspace_id), sys.stdin.buffer, sys.stdout)
