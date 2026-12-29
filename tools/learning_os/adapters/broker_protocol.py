"""Pure-stdlib wire constants shared by the study broker client and server.

Kept free of server-side, parser, schema, and YAML dependencies so confined
CLI invocations over ``LOS_GATE_SOCK`` pay minimal process startup cost.
"""

from __future__ import annotations

GATE_SOCK_ENV = "LOS_GATE_SOCK"
EXPECTED_CORE_ROOT_ENV = "LOS_EXPECTED_CORE_ROOT"

DEFAULT_READ_TIMEOUT_S = 5.0
DEFAULT_WRITE_TIMEOUT_S = 5.0
DEFAULT_MAX_REQUEST_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_WORKERS = 32
DEFAULT_CORE_TIMEOUT_S = 120.0
DEFAULT_LOCK_WAIT_S = 30.0
#: Client deadline for one broker round trip: lock acquisition plus Core
#: execution plus send slack — derived from the server's own budgets, never
#: an arbitrary socket timeout, so legitimate long executions still fit.
DEFAULT_CLIENT_DEADLINE_S = DEFAULT_LOCK_WAIT_S + DEFAULT_CORE_TIMEOUT_S + 30.0
#: Client response cap, symmetric with the server's maximum request size:
#: no legitimate broker answer is larger than the largest request the
#: server itself accepts.
DEFAULT_MAX_RESPONSE_BYTES = DEFAULT_MAX_REQUEST_BYTES
