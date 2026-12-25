"""Egress guard for sealed workloads (ADR-114).

A sealed workload is a container with no network interface. Its only way out
is one Unix socket to the egress guard, which forwards only what the
workload's policy allows, rebuilds every request itself, attaches the
credentials and writes an audit line before it forwards.

The **policy core** (ADR-114 PR B) is pure functions, no sockets, no
network. The **socket proxy** (PR C) is its one caller:

- ``server``               — one Unix-socket listener per workload, request
  reading, the guard's own upstream request, streaming, the audit log
- ``bindings_file``        — the rendered bindings file → the served workloads
- ``__main__``             — ``python -m app.egress_proxy``, the guard process
- ``places``               — the place guard (ADR-121 §4), a second service:
  ``python -m app.egress_proxy.places``; the sealed ``Guard`` plus a control
  socket, per-place listeners, ``CONNECT`` and plain requests to the internet
- ``place_policy``         — profile ``place`` (in code), authority, name and
  address rules, the control list

The core:

- ``policy.decide()``      — request in, decision (and the rebuilt request) out
- ``request_hygiene``      — method, framing, target, path and query rules
- ``headers``              — header allow-lists in both directions, token injection
- ``body_filters``         — the ``openai.text_only`` body rule
- ``strict_json``          — duplicate-key-refusing JSON parse, canonical dump
- ``profile``              — profile loader and content hash (``profiles/*.json``)
- ``binding``              — one workload's binding, its credentials, its identity
- ``audit``                — the decision line and the completion line
- ``codes``                — every fixed reason code and its HTTP status
- ``vectors``              — the shared allow/refuse matrix (``vectors/*.json``)

Import rule (tested): nothing here imports the database, the settings, a
router, Redis or Docker. The guard runs in its own container with none of
them (ADR-114 §2).
"""
