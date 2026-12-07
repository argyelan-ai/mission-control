#!/bin/bash
# mc-set-mtu.sh <interface> <mtu> — set the MTU of a network interface.
#
# Why a wrapper instead of `ip link set * mtu *` directly in sudoers: the two
# `*` match across word boundaries according to `man sudoers`, so the rule would also let through
#     ip link set eth0 down mtu 1500      (interface off)
#     ip link set eth0 netns 1 mtu 1500   (interface into another namespace)
# This wrapper is therefore the real argument boundary: EXACTLY
# two arguments, the interface only from the allowed character set AND present in
# /sys/class/net, the MTU only digits in the allowed range. Anything
# else ends with exit 2 before anything is executed.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). The limits are deliberately IDENTICAL
# to MTU_MIN/MAX in the agent and MTU_RANGE in the backend.
set -u

MIN=1500   # Ethernet standard — smaller only slows things down and breaks cluster traffic
MAX=9000   # jumbo frames

if [ "$#" -ne 2 ]; then
  echo "rejected: exactly two arguments expected (interface mtu), got: $#" >&2
  exit 2
fi
IFACE="$1"
MTU="$2"

# Interface name: Linux allows at most 15 characters (IFNAMSIZ-1). Allowed
# are only letters, digits, '-', '_' and '.' — no '/', no space,
# no option dash at the start (otherwise "-h" or similar would be read as an option).
case "$IFACE" in
  ''|-*|*[!A-Za-z0-9._-]*) echo "rejected: invalid interface name '$IFACE'" >&2; exit 2 ;;
esac
if [ "${#IFACE}" -gt 15 ] || [ "$IFACE" = "." ] || [ "$IFACE" = ".." ]; then
  echo "rejected: invalid interface name '$IFACE'" >&2
  exit 2
fi
if [ ! -e "/sys/class/net/$IFACE" ] && [ "${MC_DEVICE_DRY_RUN:-}" != "1" ]; then
  echo "rejected: interface '$IFACE' does not exist" >&2
  exit 2
fi

case "$MTU" in
  ''|*[!0-9]*) echo "rejected: '$MTU' is not an integer" >&2; exit 2 ;;
esac
if [ "${#MTU}" -gt 4 ] || [ "$MTU" -lt "$MIN" ] || [ "$MTU" -gt "$MAX" ]; then
  echo "rejected: MTU $MTU outside $MIN..$MAX" >&2
  exit 2
fi

IP=/usr/sbin/ip
[ -x "$IP" ] || IP=/sbin/ip
[ -x "$IP" ] || IP=/usr/bin/ip

# Only for tests without root (sudo resets the environment, env_reset — in
# real operation this variable never arrives here).
if [ "${MC_DEVICE_DRY_RUN:-}" = "1" ]; then
  echo "DRY-RUN: $IP link set dev $IFACE mtu $MTU"
  exit 0
fi
# `dev` explicit: so the name can never be read as a keyword (up/down/netns…)
# even if an interface were called that.
exec "$IP" link set dev "$IFACE" mtu "$MTU"
