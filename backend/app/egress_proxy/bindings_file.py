"""The rendered bindings file: every sealed workload the guard serves.

The backend writes it on the path that renders the fleet file (ADR-114 §2,
built in PR D); it is never committed. Shape::

    {"v": 1, "bindings": [<binding>, ...]}

with one binding per workload as ``binding.parse_binding()`` reads it. The
file is parsed by the same duplicate-key-refusing parser as request bodies.

A binding that fails (invalid, unknown profile, wrong hash, credential
variable empty) is left out and reported by index and fixed code — never by
value. The others are served (ADR-114 §7). A workload slug that appears
twice is refused every time it appears: two listeners must never claim one
identity.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Callable

from app.egress_proxy.binding import BindingError, WorkloadPolicy, build_workload
from app.egress_proxy.profile import Profile, load_profile
from app.egress_proxy.strict_json import StrictJsonError, loads_strict

BINDINGS_FILE_INVALID = "bindings_file_invalid"
BINDING_DUPLICATE_WORKLOAD = "binding_duplicate_workload"
MAX_BINDINGS = 64


@dataclass(frozen=True)
class LoadedBindings:
    workloads: list[WorkloadPolicy]
    # (index in the file, fixed code) of every binding that is not served
    refused: list[tuple[int, str]] = field(default_factory=list)


def load_bindings(
    raw: bytes,
    env: Mapping[str, str],
    *,
    profile_loader: Callable[[str], Profile] = load_profile,
) -> LoadedBindings:
    """Raises ``BindingError(BINDINGS_FILE_INVALID)`` when the file itself is
    unusable; a single bad binding only lands in ``refused``."""
    try:
        doc = loads_strict(raw)
    except StrictJsonError:
        raise BindingError(BINDINGS_FILE_INVALID) from None
    if not isinstance(doc, dict) or set(doc) != {"v", "bindings"}:
        raise BindingError(BINDINGS_FILE_INVALID)
    if type(doc["v"]) is not int or doc["v"] != 1:
        raise BindingError(BINDINGS_FILE_INVALID)
    entries = doc["bindings"]
    if not isinstance(entries, list) or len(entries) > MAX_BINDINGS:
        raise BindingError(BINDINGS_FILE_INVALID)

    built: list[tuple[int, WorkloadPolicy]] = []
    refused: list[tuple[int, str]] = []
    for index, entry in enumerate(entries):
        try:
            built.append((index, build_workload(entry, env, profile_loader=profile_loader)))
        except BindingError as exc:
            refused.append((index, exc.code))
    slugs = [w.workload for _, w in built]
    workloads: list[WorkloadPolicy] = []
    for index, workload in built:
        if slugs.count(workload.workload) > 1:
            refused.append((index, BINDING_DUPLICATE_WORKLOAD))
        else:
            workloads.append(workload)
    refused.sort()
    return LoadedBindings(workloads=workloads, refused=refused)
