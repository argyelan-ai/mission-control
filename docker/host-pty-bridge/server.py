#!/usr/bin/env python3
"""WS-PTY bridge for host-side agents (Boss + Hermes + future ones).

Listens on 127.0.0.1:7682 and attaches via pty to a tmux session.
Default `boss-host:0` (custom socket for backwards compat); via
`?session=<name>&socket=<path>` query params it can be redirected to other
host tmux sessions (e.g. Hermes -> hermes-worker on the user's default socket).

Bidirectional bytes — no ttyd protocol. Resize via JSON
{"type":"resize","cols":N,"rows":N}.

Second mode `?mode=keys` (2026-09-05): NO pty, no attach. The client
sends {"type":"send_keys","keys":[{"literal":"text"},{"named":"Enter"}]},
the bridge runs `tmux send-keys` per entry and answers with
{"type":"ack","ok":true,"sent":N} or {"ok":false,"error":...}. Reason: the
pty path lost bytes that arrived during the attach handshake or right before
closing (-> tmux client is terminated) — depending on load, the chat text to
Boss arrived sometimes without Enter, sometimes not at all, while here it
said "wrote N bytes". send-keys goes straight to the tmux server and the ack
only comes once tmux is back.

Security: session name + socket path are strictly validated
(regex / path whitelist) before they are passed on to `tmux`.
Phase 24 / HERM-01.
"""
import asyncio
import fcntl
import json
import os
import pty
import re
import struct
import sys
import termios
from urllib.parse import parse_qs

import websockets

# ── Boss-Default (Backwards-Compat) ─────────────────────────────────────────
# If no ?session= comes along, we attach to the Boss session via the
# Boss's own custom socket. This path stays unchanged.
_HOME = os.environ.get("HOME_HOST", os.path.expanduser("~"))
DEFAULT_SOCKET = f"{_HOME}/.mc/agents/boss-host/.tmux.sock"
DEFAULT_SESSION = "boss-host:0"
CLAUDE_LOG = f"{_HOME}/.mc/agents/boss-host/logs/claude.log"
HOST = "127.0.0.1"
PORT = 7682

# Session-Name: alphanumerisch + - _ optional :<N> (Window-Index).
# Rejects shell metacharacters, slashes, whitespace.
_SESSION_RE = re.compile(r"^[a-zA-Z0-9_-]+(?::[0-9]+)?$")

# Socket must be an absolute path below /tmp/tmux-* or $TMPDIR/tmux-*.
# Prevents ?socket=/etc/passwd & co.
def _socket_allowed(path: str) -> bool:
    if not path or not path.startswith("/"):
        return False
    if ".." in path.split("/"):
        return False
    if path.startswith("/tmp/tmux-"):
        return True
    tmpdir = os.environ.get("TMPDIR", "").rstrip("/")
    if tmpdir and path.startswith(f"{tmpdir}/tmux-"):
        return True
    # macOS: TMPDIR defaults to /var/folders/.../T/. Fallback allows
    # /var/folders/*/tmux-* if TMPDIR is not set.
    if path.startswith("/var/folders/") and "/tmux-" in path:
        return True
    # Boss-Custom-Socket explizit whitelisten (legacy, vor Phase 24)
    if path == DEFAULT_SOCKET:
        return True
    return False


def resolve_target(query_string: str) -> tuple[str, str]:
    """Parses ?session= + ?socket= from the path query.

    Returns: (session_name, socket_path).
    Raises ValueError for invalid values (-> 400 for the caller).
    """
    qs = parse_qs(query_string or "")
    session_values = qs.get("session", [])
    socket_values = qs.get("socket", [])

    if session_values:
        session_name = session_values[0]
        if not _SESSION_RE.match(session_name):
            raise ValueError(f"invalid session name: {session_name!r}")
    else:
        session_name = DEFAULT_SESSION

    if socket_values:
        socket_path = socket_values[0]
        if not _socket_allowed(socket_path):
            raise ValueError(f"invalid socket path: {socket_path!r}")
    else:
        socket_path = DEFAULT_SOCKET

    return session_name, socket_path


# Scrollback replay: send the last N bytes of claude.log to new clients
# before attaching live to tmux. Reason: claude clears the screen on
# every start (after task done + auto-restart by the wrapper), so the tmux
# history only shows the current idle banner. claude.log (via pipe-pane)
# persists the full PTY stream — we replay the latest activity
# so the user can see what Boss did.
_MODES = ("pty", "keys")


def resolve_target_and_mode(query_string: str) -> tuple[str, str, str]:
    """Wie resolve_target, plus ?mode=pty|keys (Default pty)."""
    session_name, socket_path = resolve_target(query_string)
    mode_values = parse_qs(query_string or "").get("mode", [])
    mode = mode_values[0] if mode_values else "pty"
    if mode not in _MODES:
        raise ValueError(f"invalid mode: {mode!r}")
    return session_name, socket_path, mode


# Spiegel von backend/app/services/agent_chat_input._TMUX_NAMED_KEYS — die
# Bridge prueft selbst, damit ein Client nie beliebige tmux-Argumente setzt.
NAMED_KEYS = frozenset({"Escape", "Enter", "Up", "Down", "C-u"})
TMUX_TIMEOUT = 5


def send_keys_argv(socket_path: str, session_name: str, item) -> list[str]:
    """One entry of the keys list -> tmux call. ValueError for anything that
    is not exactly {"literal": str} or {"named": <allowlist>}."""
    if not isinstance(item, dict) or len(item) != 1:
        raise ValueError(f"invalid key item: {item!r}")
    base = ["tmux", "-S", socket_path, "send-keys", "-t", session_name]
    if "literal" in item:
        text = item["literal"]
        if not isinstance(text, str):
            raise ValueError("literal must be a string")
        return base + ["-l", "--", text]
    if "named" in item:
        name = item["named"]
        if name not in NAMED_KEYS:
            raise ValueError(f"key not allowlisted: {name!r}")
        return base + [name]
    raise ValueError(f"invalid key item: {item!r}")


async def run_tmux(argv: list[str]) -> str:
    """Runs a tmux call; RuntimeError on exit != 0, otherwise stdout."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TMUX_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"tmux timed out after {TMUX_TIMEOUT}s")
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="replace").strip() or f"tmux exit {proc.returncode}")
    return out.decode(errors="replace")


def pane_mode_argv(socket_path: str, session_name: str) -> list[str]:
    """Copy-mode detection: empty output = no mode, otherwise e.g. 'copy-mode'.
    In copy mode tmux swallows send-keys silently with rc=0 — the text
    never reaches the TUI, so the bridge must NOT send a success ack here."""
    return [
        "tmux", "-S", socket_path, "display-message", "-p",
        "-t", session_name, "#{pane_mode}",
    ]


async def keys_handler(ws, session_name: str, socket_path: str, run=run_tmux) -> None:
    """?mode=keys: one send_keys batch per frame, exactly one ack per batch.
    Aborts the batch at the first tmux error — an Enter without the text
    before it would be worse than nothing. Rejects the whole batch if the
    target pane is in a mode (copy-mode): send-keys would be a silent
    rc=0 swallow, and the ack would have reported success where nothing arrived."""
    async def ack(ok: bool, **fields) -> None:
        await ws.send(json.dumps({"type": "ack", "ok": ok, **fields}))

    async for msg in ws:
        try:
            d = json.loads(msg)
        except (json.JSONDecodeError, TypeError, ValueError):
            await ack(False, error="frame is not JSON")
            continue
        if not isinstance(d, dict) or d.get("type") != "send_keys" or not isinstance(d.get("keys"), list):
            await ack(False, error="expected {type:'send_keys', keys:[...]}")
            continue
        try:
            argvs = [send_keys_argv(socket_path, session_name, item) for item in d["keys"]]
        except ValueError as e:
            await ack(False, error=str(e))
            continue
        try:
            pane_mode = (await run(pane_mode_argv(socket_path, session_name))).strip()
        except Exception:  # noqa: BLE001 — Probe unmoeglich: send-keys entscheidet selbst
            pane_mode = ""
        if pane_mode:
            print(f"[bridge] send_keys refused: pane in {pane_mode!r} (session={session_name})", file=sys.stderr)
            await ack(False, pane_mode=pane_mode,
                      error=f"pane is in {pane_mode!r}; keys would be swallowed — leave copy-mode first")
            continue
        sent = 0
        try:
            for argv in argvs:
                await run(argv)
                sent += 1
        except Exception as e:  # noqa: BLE001 — jeder Fehler gehoert ins Ack
            print(f"[bridge] send_keys failed after {sent}/{len(argvs)} (session={session_name}): {e}", file=sys.stderr)
            await ack(False, error=str(e), sent=sent)
            continue
        print(f"[bridge] send_keys: {sent} key(s) delivered (session={session_name}, pane_mode={pane_mode!r})", file=sys.stderr)
        await ack(True, sent=sent)


SCROLLBACK_BYTES = 128 * 1024  # 128 KB is enough for several task cycles


def read_scrollback() -> bytes:
    """Reads the last SCROLLBACK_BYTES from claude.log.

    Defensive: if the log is missing or unreadable -> empty, do not crash.
    """
    try:
        size = os.path.getsize(CLAUDE_LOG)
    except OSError:
        return b""
    if size == 0:
        return b""
    try:
        with open(CLAUDE_LOG, "rb") as f:
            if size > SCROLLBACK_BYTES:
                f.seek(-SCROLLBACK_BYTES, os.SEEK_END)
                # Skip the first (probably partial) ANSI escape start,
                # so xterm.js does not get stuck on half an escape code.
                chunk = f.read()
                esc = chunk.find(b"\x1b")
                if esc > 0 and esc < 256:
                    chunk = chunk[esc:]
                return chunk
            return f.read()
    except OSError as e:
        print(f"[bridge] scrollback read failed: {e}", file=sys.stderr)
        return b""


async def handler(ws):
    # Parse query params (validation raises ValueError on bad input)
    # `path` is deprecated, newer websockets versions expose it via ws.request.path
    raw_path = getattr(ws, "path", None) or getattr(getattr(ws, "request", None), "path", "")
    query_string = raw_path.split("?", 1)[1] if "?" in raw_path else ""
    try:
        session_name, socket_path, mode = resolve_target_and_mode(query_string)
    except ValueError as e:
        print(f"[bridge] rejecting client: {e}", file=sys.stderr)
        try:
            await ws.close(code=1008, reason=str(e)[:120])
        except Exception:
            pass
        return

    if mode == "keys":
        print(f"[bridge] keys client connected (session={session_name})", file=sys.stderr)
        try:
            await keys_handler(ws, session_name, socket_path)
        except websockets.ConnectionClosed:
            pass
        return

    is_boss_default = (
        session_name == DEFAULT_SESSION and socket_path == DEFAULT_SOCKET
    )
    print(
        f"[bridge] new client connected, attaching to tmux "
        f"session={session_name} socket={socket_path}",
        file=sys.stderr,
    )

    master_fd, slave_fd = pty.openpty()

    # Scrollback replay only for the Boss default (claude.log belongs to Boss).
    # Other sessions (Hermes etc.) have their own replay mechanism
    # or live purely in tmux history.
    if is_boss_default:
        scrollback = read_scrollback()
        if scrollback:
            header = (
                b"\r\n\x1b[38;5;246m"
                b"--- History Replay (latest activity from claude.log) ---"
                b"\x1b[0m\r\n"
            )
            footer = (
                b"\r\n\x1b[38;5;246m"
                b"--- End of history | live session follows ---"
                b"\x1b[0m\r\n\r\n"
            )
            try:
                await ws.send(header + scrollback + footer)
                print(f"[bridge] sent {len(scrollback)} bytes scrollback", file=sys.stderr)
            except websockets.ConnectionClosed:
                return

    # tmux braucht ein bekanntes TERM um attach durchzufuehren
    # ("open terminal failed: terminal does not support clear" sonst).
    # xterm-256color matched was xterm.js im Browser ohnehin emuliert.
    env = {**os.environ, "TERM": "xterm-256color"}

    proc = await asyncio.create_subprocess_exec(
        "tmux", "-S", socket_path, "attach-session", "-dt", session_name,
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        env=env,
    )
    os.close(slave_fd)

    async def pty_to_ws():
        loop = asyncio.get_running_loop()
        try:
            while True:
                data = await loop.run_in_executor(None, lambda: os.read(master_fd, 4096))
                if not data:
                    break
                await ws.send(data)
        except (OSError, websockets.ConnectionClosed):
            pass
        except Exception as e:
            print(f"[bridge] pty_to_ws stopped: {e}", file=sys.stderr)

    async def ws_to_pty():
        # Phase 26 / HERM-13 (F7): byte-counter diagnostics so silent drops
        # become visible in the bridge log.
        written_total = 0
        frames_total = 0
        try:
            async for msg in ws:
                wrote = 0
                if isinstance(msg, (bytes, bytearray)):
                    wrote = os.write(master_fd, bytes(msg))
                else:
                    # text — could be JSON resize/input or raw keystroke
                    handled = False
                    try:
                        d = json.loads(msg)
                        if isinstance(d, dict):
                            if d.get("type") == "resize":
                                cols = int(d.get("cols", 80))
                                rows = int(d.get("rows", 24))
                                fcntl.ioctl(
                                    master_fd, termios.TIOCSWINSZ,
                                    struct.pack("HHHH", rows, cols, 0, 0),
                                )
                                handled = True
                            elif d.get("type") == "input":
                                wrote = os.write(master_fd, d.get("data", "").encode())
                                handled = True
                    except (json.JSONDecodeError, ValueError):
                        pass
                    if not handled:
                        wrote = os.write(master_fd, msg.encode())
                if wrote:
                    written_total += wrote
                    frames_total += 1
                    print(
                        f"[bridge] ws_to_pty: wrote {wrote} bytes to pty "
                        f"(session={session_name} frames={frames_total} "
                        f"total_bytes={written_total})",
                        file=sys.stderr,
                    )
        except (OSError, websockets.ConnectionClosed):
            pass
        except Exception as e:
            print(
                f"[bridge] ws_to_pty stopped after {frames_total} frames / "
                f"{written_total} bytes: {e}",
                file=sys.stderr,
            )

    try:
        await asyncio.gather(pty_to_ws(), ws_to_pty())
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        print(f"[bridge] client disconnected, pty closed", file=sys.stderr)


async def main():
    print(
        f"[bridge] starting on {HOST}:{PORT} "
        f"(default tmux {DEFAULT_SESSION} via {DEFAULT_SOCKET}, "
        f"override via ?session=&socket=)",
        file=sys.stderr,
    )
    async with websockets.serve(handler, HOST, PORT, max_size=10 * 1024 * 1024):
        await asyncio.Future()  # run forever


if __name__ == "__main__":
    asyncio.run(main())
