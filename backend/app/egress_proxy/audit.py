"""The two audit records per request (ADR-114 §6).

- the **decision line**, written before anything is forwarded:
  ``ts, id, workload, profile, profile_hash, upstream, rule, method, path,
  decision, reason``;
- the **completion line**, written after: ``ts, id, status, bytes_in,
  bytes_out, ms, reason`` (+ ``framing: "close"`` when the upstream answer
  ended by closing the connection).
- the **aggregate line** (socket proxy): a workload that refuses faster than
  its refusal budget gets one line per interval instead of one per refusal —
  ``ts, workload, event, count, reasons`` (code → count). Allow lines are
  never aggregated.

Never bodies, headers, query values or a token. ``path`` is the request path
without its query, cut at ``PATH_CAP`` characters; ``reason`` is a fixed
code. Each record is one line of ASCII JSON: a hostile path cannot break the
line or forge a field. Writing the line (stdout and the audit file) and
refusing the request when it cannot be written is the socket proxy's job
(PR C).
"""
from __future__ import annotations

import json
from typing import Any

from app.egress_proxy import codes
from app.egress_proxy.binding import WorkloadPolicy
from app.egress_proxy.policy import Decision

PATH_CAP = 256
METHOD_CAP = 16
ID_CAP = 64
TS_CAP = 64


def _line(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _short(value: Any, cap: int) -> str:
    if not isinstance(value, str):
        raise ValueError("audit field must be a string")
    return value[:cap]


def _count(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("audit count must be a non-negative integer")
    return value


def decision_line(decision: Decision, workload: WorkloadPolicy, *, request_id: str, ts: str) -> bytes:
    if decision.reason not in codes.ALL_CODES:
        raise ValueError("audit reason must be a fixed code")
    if decision.workload != workload.workload:
        raise ValueError("decision belongs to another workload")
    return _line({
        "ts": _short(ts, TS_CAP),
        "id": _short(request_id, ID_CAP),
        "workload": workload.workload,
        "profile": workload.profile.id,
        "profile_hash": workload.profile.hash,
        "upstream": decision.upstream,
        "rule": decision.rule,
        "method": _short(decision.method, METHOD_CAP),
        "path": _short(decision.path.split("?", 1)[0], PATH_CAP),
        "decision": decision.decision,
        "reason": decision.reason,
    })


# ``framing: "close"`` on a completion line: the upstream answer had no length
# and no chunking and ended when the upstream closed — a stream cut by the
# upstream looks the same as a finished one. Absent for framed answers.
COMPLETION_FRAMINGS = (None, "close")


def completion_line(
    *,
    request_id: str,
    status: int,
    bytes_in: int,
    bytes_out: int,
    ms: int,
    ts: str,
    reason: str | None = None,
    framing: str | None = None,
) -> bytes:
    if reason is not None and reason not in codes.ALL_CODES:
        raise ValueError("audit reason must be a fixed code")
    if framing not in COMPLETION_FRAMINGS:
        raise ValueError("audit framing must be a fixed value")
    record = {
        "ts": _short(ts, TS_CAP),
        "id": _short(request_id, ID_CAP),
        "status": _count(status),
        "bytes_in": _count(bytes_in),
        "bytes_out": _count(bytes_out),
        "ms": _count(ms),
        "reason": reason,
    }
    if framing is not None:
        record["framing"] = framing
    return _line(record)


AGGREGATE_EVENT = "refusals_aggregated"


def aggregate_line(*, workload: str, count: int, reasons: dict[str, int], ts: str) -> bytes:
    if not reasons or any(code not in codes.ALL_CODES for code in reasons):
        raise ValueError("audit reason must be a fixed code")
    if sum(_count(n) for n in reasons.values()) != _count(count):
        raise ValueError("aggregate count must equal the sum of its reasons")
    return _line({
        "ts": _short(ts, TS_CAP),
        "workload": _short(workload, ID_CAP),
        "event": AGGREGATE_EVENT,
        "count": count,
        "reasons": dict(sorted(reasons.items())),
    })
