#!/bin/sh
# Migrate-then-serve: the standard for self-hosted products.
#
# Without it a fresh stack crashes in a chicken-and-egg: `docker compose up`
# starts the backend on an empty DB (scheduler startup needs tables
# -> Application startup failed -> unhealthy), while the migrations
# are documented to run only AFTER the up — and the frontend waits via
# depends_on for a healthy backend that never comes (CI finding 2026-07-02).
#
# Alembic is idempotent (no-op when current); since architecture E part 2
# there is also the mc-worker container, which sets MC_SKIP_MIGRATIONS=1
# — migrations are run by the backend container alone (the worker starts
# only at service_healthy of the backend), so no migration race.
# Postgres is already reachable via depends_on:service_healthy, a short
# retry absorbs residual latency. MC_SKIP_MIGRATIONS=1 turns the behavior
# off (e.g. for deliberately hand-managed deployments).
set -e

# ── Host-UID-Angleich (PUID/PGID) ────────────────────────────────────────────
# ~/.mc is a bind mount and belongs to the host user. On Linux the real uid
# counts: if the container runs as mcuser (1000) and the host user has a
# different uid (NAS, company account, second user — e.g. 1001), the backend
# may not write into ~/.mc (migration 0112 crashed, backend stayed unhealthy).
# Docker Desktop (macOS/Windows) maps every container uid to the host user,
# so it was never visible there.
#
# The image starts as root ONLY for this block and drops privileges immediately
# (setpriv, util-linux; same role as gosu):
#   * PUID/PGID set (setup.sh writes them on Linux from `id -u`/`id -g`):
#     mcuser gets this uid/gid, only root-owned MC folders that Docker itself
#     created on first start are given to the host user (not recursive,
#     no user data).
#   * PUID/PGID empty (macOS, Windows, existing installs): nothing is
#     changed — the process runs as before as mcuser 1000.
# If the container already runs non-root (compose `user:` or similar), everything
# stays as it is.
if [ "$(id -u)" = "0" ]; then
  _mc_uid="${PUID:-}"
  _mc_gid="${PGID:-}"
  _cur_uid="$(id -u mcuser)"
  _cur_gid="$(id -g mcuser)"
  if [ -n "$_mc_uid" ] || [ -n "$_mc_gid" ]; then
    [ -n "$_mc_uid" ] || _mc_uid="$_cur_uid"
    [ -n "$_mc_gid" ] || _mc_gid="$_mc_uid"
    case "$_mc_uid$_mc_gid" in
      *[!0-9]*)
        echo "FATAL: PUID/PGID must be numbers (got PUID='$_mc_uid' PGID='$_mc_gid') — fix .env (PUID=\$(id -u), PGID=\$(id -g))" >&2
        exit 1 ;;
    esac
    if [ "$_mc_uid" = "0" ]; then
      echo "FATAL: PUID=0 (root) is not supported — set PUID to your login user's \`id -u\` in .env" >&2
      exit 1
    fi
    # gid 0 = Gruppe root: jede root-Gruppen-Datei im Container waere
    # schreibbar — genauso abgelehnt wie PUID=0.
    if [ "$_mc_gid" = "0" ]; then
      echo "FATAL: PGID=0 (root group) is not supported — set PGID to your login user's \`id -g\` in .env" >&2
      exit 1
    fi
    if [ "$_mc_gid" != "$_cur_gid" ]; then
      sed -i "s/^mcuser:x:[0-9]*:/mcuser:x:${_mc_gid}:/" /etc/group
    fi
    if [ "$_mc_uid" != "$_cur_uid" ] || [ "$_mc_gid" != "$_cur_gid" ]; then
      # passwd direkt statt usermod: usermod chownt rekursiv alles unter dem
      # Home — inklusive dort eingehaengter Host-Ordner (SSH-Keys,
      # free-code-projects). find -xdev bleibt im Image-Dateisystem.
      sed -i "s/^mcuser:x:[0-9]*:[0-9]*:/mcuser:x:${_mc_uid}:${_mc_gid}:/" /etc/passwd
      find /home/mcuser /app/config -xdev \( -user "$_cur_uid" -o -group "$_cur_gid" \) \
        -exec chown -h "${_mc_uid}:${_mc_gid}" {} + 2>/dev/null || true
      echo "[entrypoint] mcuser runs as uid ${_mc_uid} gid ${_mc_gid} (PUID/PGID)" >&2
    fi
    # Folders Docker creates as root for missing bind-mount sources
    # (~/.mc itself, deliverables/<slug>, mcp-screenshots): only the directory
    # itself, only if it is owned by root.
    # HOME_HOST = host $HOME (compose); catalog installs mount ~/.mc at
    # /home/mcuser/.mc and leave HOME_HOST unset.
    _mc_home="${HOME_HOST:-/home/mcuser}/.mc"
    if [ -d "$_mc_home" ]; then
      for _d in "$_mc_home" "$_mc_home/deliverables" "$_mc_home/mcp-screenshots" "$_mc_home"/deliverables/*; do
        if [ -d "$_d" ] && [ ! -L "$_d" ] && [ "$(stat -c %u "$_d")" = "0" ]; then
          chown "${_mc_uid}:${_mc_gid}" "$_d" && echo "[entrypoint] gave root-owned $_d to ${_mc_uid}:${_mc_gid}" >&2 || true
        fi
      done
    fi
  fi
  _run_uid="$(id -u mcuser)"
  _run_gid="$(id -g mcuser)"
  export HOME=/home/mcuser USER=mcuser LOGNAME=mcuser
  exec setpriv --reuid="$_run_uid" --regid="$_run_gid" --init-groups -- "$0" "$@"
fi

if [ "${MC_SKIP_MIGRATIONS:-0}" != "1" ]; then
  tries=0
  until alembic upgrade head; do
    tries=$((tries + 1))
    if [ "$tries" -ge 5 ]; then
      echo "FATAL: migrations failed after $tries attempts" >&2
      exit 1
    fi
    echo "migrations not applied yet (db warming up?) — retry $tries/5 in 3s" >&2
    sleep 3
  done
fi

# ── Proxy-Trust: welchen Absendern glauben wir X-Forwarded-For? ──────────────
# Uvicorn reads FORWARDED_ALLOW_IPS from the environment (uvicorn/config.py). We
# set it here to "own container network WITHOUT the gateway addresses": Caddy
# (container IP) is trusted, a host process through the published port
# 127.0.0.1:8000 (arrives as the gateway IP) is not. Rationale + measurement:
# app/proxy_trust.py (PR #404 review, HIGH-1).
#
# MC_FORWARDED_ALLOW_IPS overrides this by hand (exotic network setups).
# If the computation fails, we loudly fall back to "*" — that is the
# previous behavior and never worse than now; a silent fallback to
# uvicorn's default 127.0.0.1 would instead unnoticed throw all clients
# into one shared rate-limit bucket again.
if [ -n "${MC_FORWARDED_ALLOW_IPS:-}" ]; then
  FORWARDED_ALLOW_IPS="$MC_FORWARDED_ALLOW_IPS"
  echo "[entrypoint] forwarded-allow-ips (set manually): $FORWARDED_ALLOW_IPS" >&2
elif FORWARDED_ALLOW_IPS=$(python3 -m app.proxy_trust 2>/dev/null) && [ -n "$FORWARDED_ALLOW_IPS" ]; then
  echo "[entrypoint] forwarded-allow-ips (container network without gateway): $FORWARDED_ALLOW_IPS" >&2
else
  FORWARDED_ALLOW_IPS="*"
  echo "[entrypoint] WARNING: could not determine container network — forwarded-allow-ips falls back to '*'. Host processes can forge X-Forwarded-For (affects rate-limit buckets and IP logs)." >&2
fi
export FORWARDED_ALLOW_IPS

exec "$@"
