#!/bin/sh
# place-install — runs as root in a chat's place, started by MC only
# (`docker exec -u 0 … timeout … place-install -- NAME…`, ADR-121 §8); the
# agent cannot reach it as root. MC has checked the names; they are checked
# here once more, so this file holds on its own.
#
# Through the place's own way out (the forwarder to the place guard), no
# questions asked, no recommended extras. What an install that was ended
# left half done is finished first.
set -eu
[ "${1:-}" = "--" ] && shift
[ "$#" -ge 1 ] && [ "$#" -le 20 ] || { echo "place-install: 1 to 20 package names" >&2; exit 2; }
for name in "$@"; do
    case "$name" in *[!A-Za-z0-9.+~:=-]*) echo "place-install: not a package name" >&2; exit 2 ;; esac
    printf '%s\n' "$name" | grep -Eqx '[a-z0-9][a-z0-9+.-]{0,61}[a-z0-9+.](=[A-Za-z0-9.+~:-]{1,64})?' \
        || { echo "place-install: not a package name: $name" >&2; exit 2; }
done

export DEBIAN_FRONTEND=noninteractive
proxy=${http_proxy:-${HTTP_PROXY:-}}
[ -n "$proxy" ] || { echo "place-install: no way out (http_proxy is empty)" >&2; exit 3; }
names=$*  # checked above: no blanks, no wildcards
set -- -o "Acquire::http::Proxy=$proxy" -o "Acquire::https::Proxy=$proxy" \
       -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -- "$@"

dpkg --configure -a
apt-get -q -o "Acquire::http::Proxy=$proxy" -o "Acquire::https::Proxy=$proxy" update
# Only exact names: apt reads "lib.+" as a pattern for hundreds of packages
# and "jq+" as an instruction.
known=$(apt-cache pkgnames)
for name in $names; do
    printf '%s\n' "$known" | grep -Fxq -- "${name%%=*}" \
        || { echo "place-install: no such package: ${name%%=*}" >&2; exit 100; }
done
apt-get -q -y --no-install-recommends install "$@"
