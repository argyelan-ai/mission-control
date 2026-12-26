#!/bin/sh
# sudo, apt and apt-get for the agent in a chat's place (ADR-121 §8). The
# agent is not root and never becomes root; installing goes through MC
# (`mc install`), which runs apt as root on its behalf. Anything else that
# needs root says so in one sentence. Outside a place (MC_PLACE unset) the
# real apt runs unchanged.
set -eu
me=$(basename "$0")

if [ "$(id -u)" = 0 ] || [ "${MC_PLACE:-}" != 1 ]; then
    [ "$me" = sudo ] && { echo "sudo: not available here" >&2; exit 1; }
    exec "/usr/bin/$me" "$@"
fi

if [ "$me" = sudo ]; then
    while [ "$#" -gt 0 ]; do
        case "$1" in -E|-H|-n|-S|--preserve-env|--non-interactive) shift ;; --) shift; break ;; *) break ;; esac
    done
    me=${1:-}
    [ "$#" -gt 0 ] && shift
fi

case "$me" in
    apt|apt-get)
        cmd=''
        for a in "$@"; do
            case "$a" in -*) ;; *) cmd=$a; break ;; esac
        done
        case "$cmd" in
            install)
                names=''
                seen=''
                for a in "$@"; do
                    case "$a" in
                        -y|--yes|-q|-qq|--quiet|--no-install-recommends) ;;
                        -*) echo "Only plain installs work here: mc install NAME…" >&2; exit 1 ;;
                        install) [ -n "$seen" ] && names="$names $a"; seen=1 ;;
                        *) names="$names $a" ;;
                    esac
                done
                # shellcheck disable=SC2086
                exec mc install $names ;;
            update)
                echo "No need: mc install reads the package lists itself."; exit 0 ;;
            "")
                ;;
            *)  # apt list, apt show, apt-get source …: no root needed
                [ "$(basename "$0")" = sudo ] || exec "/usr/bin/$me" "$@"
                ;;
        esac
        ;;
esac
echo "No root here: only installing works, with mc install NAME… (or sudo apt install NAME…); everything else runs without sudo." >&2
exit 1
