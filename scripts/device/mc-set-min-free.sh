#!/bin/bash
# mc-set-min-free.sh <kbytes> — set the memory reserve (vm.min_free_kbytes).
#
# Why a wrapper instead of `sysctl -w vm.min_free_kbytes=*` directly in sudoers:
# a `*` in a sudoers rule also matches ACROSS
# word boundaries according to `man sudoers`. The rule would therefore also let through
#     sysctl -w vm.min_free_kbytes=65536 kernel.core_pattern=|/tmp/x
# — and that would be root. This wrapper is therefore the real
# argument boundary: EXACTLY one argument, digits only, only in the allowed range.
# Anything else ends with exit 2 before anything is executed.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). The limits are deliberately IDENTICAL
# to MIN_FREE_KBYTES_MIN/MAX in the agent and MIN_FREE_KBYTES_RANGE in the backend.
set -u

MIN=65536       # 64 MB — below that the kernel does nothing sensible any more
MAX=16777216    # 16 GB — more reserve makes the box unusable

if [ "$#" -ne 1 ]; then
  echo "rejected: exactly one argument expected (kbytes), got: $#" >&2
  exit 2
fi
VALUE="$1"
# Digits only, 5-8 places (65536 has 5, 16777216 has 8). No sign,
# no space, no equals sign, no second key.
case "$VALUE" in
  ''|*[!0-9]*) echo "rejected: '$VALUE' is not an integer" >&2; exit 2 ;;
esac
if [ "${#VALUE}" -gt 8 ] || [ "$VALUE" -lt "$MIN" ] || [ "$VALUE" -gt "$MAX" ]; then
  echo "rejected: $VALUE outside $MIN..$MAX" >&2
  exit 2
fi

SYSCTL=/usr/sbin/sysctl
[ -x "$SYSCTL" ] || SYSCTL=/sbin/sysctl

# Only for tests without root (sudo resets the environment, env_reset — in
# real operation this variable never arrives here).
if [ "${MC_DEVICE_DRY_RUN:-}" = "1" ]; then
  echo "DRY-RUN: $SYSCTL -w vm.min_free_kbytes=$VALUE"
  exit 0
fi
exec "$SYSCTL" -w "vm.min_free_kbytes=$VALUE"
