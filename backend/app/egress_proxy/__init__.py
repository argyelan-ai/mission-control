"""Egress guard for sealed workloads (ADR-114).

A sealed workload is a container with no network interface. Its only way out
is one Unix socket to the egress guard, which forwards only what the
workload's policy allows, rebuilds every request itself, attaches the
credentials and writes an audit line before it forwards.

This package is the **policy core** (ADR-114 PR B): pure functions, no
sockets, no network, no caller yet.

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
