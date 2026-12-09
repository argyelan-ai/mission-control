# ADR-010 — Redis Cache for PBKDF2 Agent Token Verify

**Status:** Accepted
**Date:** 2025 (at the agent auth feature)
**Scope:** Backend/Auth

_Translated from German 2026-12; content unchanged._

## Context

Agent tokens are stored in the DB as **PBKDF2-SHA256 with 200,000 iterations** (salt + hash). The token must be verified on every agent request.

**Problem**: A PBKDF2 verify with 200k iterations takes ~200ms on the Mac Mini M4. With 10 agents, each polling every 5 seconds + posting heartbeats + posting comments → **easily 20+ requests/s**. Without a cache they would all block ~200ms = **~4s of CPU per second** just for token verification.

## Decision

**Redis cache** with the following key scheme:
```
Key:   mc:agent:token:{SHA256(token)}
Value: {agent_id}
TTL:   300 seconds (5 minutes)
```

Flow on an agent request:
1. Compute SHA256(token) (< 1ms)
2. Redis lookup — on hit → agent_id straight from the cache, DB get for the agent object, done
3. On miss → DB query of all agents → PBKDF2 verify for each → on match: store in Redis, return the agent

**Security design**:
- We store `SHA256(token)`, **never the token itself** (not even hashed, in Redis)
- The cache value is only the `agent_id`, not the whole agent
- TTL 5 min: an agent session lasts longer than 5 min, cache hits dominate
- On token reset: old cache entries simply expire (no explicit invalidate needed, because token resets are rare) — *superseded 2026-11-13, see Addendum: a reset now takes effect at once.*

## Alternatives

- **A: No cache, PBKDF2 verify on every request** → performance disaster, see Context
- **B: In-memory cache per worker** → rejected because:
  - A multi-worker deployment would have cache duplicates
  - Worker restart = cold cache
  - Redis is already in the stack anyway
- **C: Symmetric encryption instead of PBKDF2** → rejected because token compromise = all tokens compromised
- **D: JWT for agents** → rejected because:
  - Rotation is harder (JWT revoke needs an additional mechanism)
  - User JWT is already HS256 anyway, but for agents we wanted token-based auth (simpler in curl commands, no JWT library needed in the agent)
- **E: BCrypt instead of PBKDF2** → functionally equivalent, not tested, no big gain

## Consequences

### Positive
- **Performance**: 5ms instead of 200ms per request (40x faster)
- **Scalability**: Many agents + a high polling frequency possible without CPU collapse
- **Security stays intact**: The token hash only in the DB, the cache only contains the SHA256(token) → agent_id mapping
- **Simple implementation**: ~30 lines in `auth.py`, standard Redis calls
- **Graceful degradation**: Redis down → fallback to DB+PBKDF2 (slower but functional)

### Negative
- **5 min token invalidation lag**: After a token reset, the old cache entry stays valid for up to 5 min — **trade-off acceptable** (token resets are rare, and an explicit invalidate would be more complex) — *superseded 2026-11-13, see Addendum: a reset now takes effect at once.*
- **Redis dependency**: If Redis is down, performance collapses (but the system works)
- **Cache-miss storm possible**: If many agents poll at the same time after a Redis restart, all do DB+PBKDF2 at the same time → potential CPU spike (not observed so far)

## References

- Code: `backend/app/auth.py` (`verify_agent_token()`, `_cache_agent_token()`)
- Redis keys: `backend/app/redis_client.py` (`RedisKeys` helper)
- Related: ADR-009 (Agent-Scoped Router), [OWASP Password Storage](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)

## Addendum (2026-11-13) — a replaced token is refused at once

The decision above accepted that a cache entry of a replaced token "simply
expires" — up to five minutes in which the **old** token still worked. That
trade-off is withdrawn. Resetting the token is the only way to cut an agent's
access for good (ADR-101 names it as the way back for a worker on a machine
MC does not manage), so "reset" has to mean "gone now".

**What changed.** The cache value is no longer the agent id alone:

```
Key:   mc:agent-auth:{SHA256(token)}
Value: {agent_id}:{first 32 hex chars of SHA256(stored token hash)}
TTL:   300 seconds (unchanged)
```

A cache hit counts only while the agent's stored hash still produces the same
fingerprint. After a reset (or any other path that replaces the hash —
re-provision, bootstrap, terminal re-key) the entry no longer matches: it is
deleted and the token is verified with PBKDF2 again, which refuses it.

- **No explicit invalidation.** The reset route does not know the old raw
  token and so cannot name its cache key; binding the entry to the hash needs
  no knowledge of the old token and covers every path that replaces a hash,
  including ones added later.
- **Cost:** none on the hot path. A hit already loaded the agent row; the
  check adds one SHA256 over a short string. PBKDF2 still runs once per token
  per five minutes.
- **What Redis holds:** still neither the token nor the stored hash — only a
  one-way fingerprint of the stored hash.
- **Entries in the old format** (agent id only) fail the check and are
  verified again once. No migration, no flush at deploy.
- **Not changed:** a *paused* agent's token keeps working on the agent
  routes; pausing stops the delivery of cards, not the access.

The key name in "Decision" above (`mc:agent:token:…`) and the function
names in "References" were never the ones in the code. The code is
`_agent_token_cache_key`, `_agent_token_cache_value` and
`_resolve_agent_from_token` in `backend/app/auth.py`; the guard is
`backend/tests/test_agent_token_cache_revocation.py`.
