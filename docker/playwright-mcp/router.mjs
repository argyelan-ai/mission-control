#!/usr/bin/env node
// playwright-mcp router (ADR-088 router step) — one playwright-mcp child per
// browser session, so everything a session opens goes over its own gateway
// address and belongs to it.
//
// Why: a single playwright-mcp serves every Claude agent as ONE unidentified
// client of the shared browser. playwright-mcp itself has a single
// --cdp-endpoint, so per-session addresses need one child each.
//
// Routes (port 8931):
//   /s/<token>/mcp   child on <gateway>/s/<token>/   (a browser session, ADR-088)
//   /a/<slug>/mcp    child on <gateway>/a/<slug>/    (an agent's address)
//   /mcp             the shared child on the legacy endpoint (the gateway
//                    without a prefix) — for every existing MCP config
//   GET /healthz     router alive (starts no child)
//   DELETE /_router/sessions/<token>   stop that session's child (MC's control
//                    path when a session ends; needs the token)
// Everything else is 404. A child is started on first use, listens on
// 127.0.0.1 only, is stopped after `idleMs` without an open request (an open
// event stream counts as activity) and started again when it died. A session
// child is only started for a token the gateway knows (GET
// <gateway>/s/<token>/json/version != 404), so made-up tokens start nothing.
// The shared child is never stopped for idleness and does not count against
// `maxChildren`: every existing agent depends on it. Requests and responses
// (incl. event streams) are piped through unchanged; only the path loses its
// /s/<token> or /a/<slug> prefix. A response whose child dies mid-way is
// aborted, never left hanging.
//
// The browser is not a client of this router: a request with an `Origin` header
// is refused (403). Browsers send one with every POST and DELETE; MCP clients
// and MC are plain HTTP clients and send none.
//
// A client proves who it is with the `X-MC-Browser-Token` header (ADR-088
// addendum), on any route. The token goes to that client's own child, which
// sends it to the gateway; whether a missing or unknown one matters is the
// gateway's decision (CDP_GATEWAY_AUTH), asked before a child is started. So
// `/mcp` plus the header is a client of its own, without a name in the address.
//
// Tokens are credentials: they never appear in this process's log, and the
// children's own output is forwarded with every token replaced.
//
// Standard library only (http, child_process, net), so the image stays the
// pinned playwright-mcp plus this file.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import http from "node:http";
import net from "node:net";
import { pathToFileURL } from "node:url";

const TOKEN_RE = /^[A-Za-z0-9_-]{32,128}$/;
const SLUG_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
const TOKEN_HEADER = "x-mc-browser-token";
const SHARED = "_shared";
const REDACTED = "<REDACTED>";

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function isListening(port) {
  return new Promise((resolve) => {
    const sock = net.connect(port, "127.0.0.1");
    sock.once("connect", () => {
      sock.destroy();
      resolve(true);
    });
    sock.once("error", () => {
      sock.destroy();
      resolve(false);
    });
  });
}

// GET <cdp endpoint>/json/version, as the child will: 404 = the gateway knows
// no such session, 401 = it wants a (better) proof. Anything else but 2xx is
// an error.
export async function gatewayAccess(cdpUrl, token, timeoutMs = 5000) {
  const res = await fetch(`${cdpUrl.replace(/\/$/, "")}/json/version`, {
    headers: token ? { [TOKEN_HEADER]: token } : {},
    signal: AbortSignal.timeout(timeoutMs),
  });
  await res.body?.cancel();
  if (res.status === 404) return "unknown";
  if (res.status === 401) return "refused";
  if (res.ok) return "ok";
  throw new Error(`gateway answered ${res.status}`);
}

// `gaveUp()` true = the caller stopped waiting (the child exited): no more polling.
function waitForPort(port, deadline, gaveUp = () => false) {
  return new Promise((resolve, reject) => {
    const attempt = () => {
      if (gaveUp()) return reject(new Error("gave up"));
      const sock = net.connect(port, "127.0.0.1");
      sock.once("connect", () => {
        sock.destroy();
        resolve();
      });
      sock.once("error", () => {
        sock.destroy();
        if (Date.now() > deadline) reject(new Error("child did not start listening"));
        else setTimeout(attempt, 50);
      });
    };
    attempt();
  });
}

// "/s/<token>/mcp" -> { key, kind, id, rest: "/mcp" }; null = not a route.
export function parseRoute(url) {
  const [pathname, query = ""] = url.split("?");
  const suffix = query ? `?${query}` : "";
  if (pathname === "/mcp" || pathname.startsWith("/mcp/")) {
    return { kind: "shared", id: SHARED, rest: pathname + suffix };
  }
  const m = /^\/(s|a)\/([^/]+)(\/mcp(?:\/.*)?)$/.exec(pathname);
  if (!m) return null;
  const [, kind, id, rest] = m;
  if (kind === "s" && !TOKEN_RE.test(id)) return null;
  if (kind === "a" && !SLUG_RE.test(id)) return null;
  return { kind: kind === "s" ? "session" : "agent", id, rest: rest + suffix };
}

export function createRouter({
  gatewayUrl,
  legacyCdpEndpoint,
  childCommand = ["playwright-mcp"],
  childArgs = [],
  idleMs = 30 * 60 * 1000,
  maxChildren = 16,
  startTimeoutMs = 20000,
  startAttempts = 3,
  log = (line) => process.stderr.write(line + "\n"),
  allocatePort = freePort,
  checkAccess = gatewayAccess,
}) {
  const children = new Map(); // key -> { proc, port, ready, timer, label, active, open, live, stopped }
  const tokens = new Set(); // tokens of sessions with a child (or being checked), for redaction
  const usedPorts = new Set(); // ports our children hold or are about to bind
  let server;

  const redact = (text) => {
    let out = String(text);
    for (const token of tokens) out = out.split(token).join(REDACTED);
    return out;
  };
  const say = (line) => log(redact(line));

  const hashOf = (token) => createHash("sha256").update(token).digest("hex");
  // Two tokens never share a child, whatever the address says.
  const keyOf = (route) => `${route.kind}:${route.id}${route.token ? `#${hashOf(route.token)}` : ""}`;
  const secretsOf = (route) => [route.kind === "session" ? route.id : null, route.token].filter(Boolean);
  const SHARED_KEY = `shared:${SHARED}`;
  const countedChildren = () => children.size - (children.has(SHARED_KEY) ? 1 : 0);
  const forgetToken = (route) => {
    if (!children.has(keyOf(route))) for (const secret of secretsOf(route)) tokens.delete(secret);
  };
  // A credential is named by a short hash in the log, never by itself.
  const labelOf = (route) =>
    (route.kind === "session" ? `session #${hashOf(route.id).slice(0, 8)}` : `${route.kind} ${route.id}`) +
    (route.token ? ` client #${hashOf(route.token).slice(0, 8)}` : "");
  const cdpOf = (route) => {
    if (route.kind === "shared") return legacyCdpEndpoint;
    const prefix = route.kind === "session" ? "s" : "a";
    return `${gatewayUrl.replace(/\/$/, "")}/${prefix}/${route.id}/`;
  };

  function stop(key, why) {
    const child = children.get(key);
    if (!child) return false;
    children.delete(key);
    clearTimeout(child.timer);
    child.stopped = true;
    child.proc?.kill("SIGTERM");
    // Open responses end with the child; a client must not wait on a stream
    // nobody will ever finish.
    for (const res of child.open) res.destroy();
    say(`router: stopped child for ${child.label} (${why})`);
    return true;
  }

  // The idle timer only runs while no request or stream is open; the shared
  // child has none at all.
  function arm(key, child) {
    clearTimeout(child.timer);
    child.timer = null;
    if (key === SHARED_KEY || child.active > 0 || children.get(key) !== child) return;
    child.timer = setTimeout(() => stop(key, "idle"), idleMs);
    child.timer.unref?.();
  }

  // A port no child of ours holds or is about to bind, and nobody listens on:
  // two children on one port would let one session's requests reach the
  // other session's browser.
  async function reservePort() {
    for (let i = 0; i < 20; i++) {
      const port = await allocatePort();
      // Checked again after the await: another start may have taken it meanwhile.
      if (usedPorts.has(port) || (await isListening(port)) || usedPorts.has(port)) continue;
      usedPorts.add(port);
      return port;
    }
    throw new Error("no free port for a child");
  }

  async function startOnce(key, route, child) {
    const port = await reservePort();
    if (child.stopped) {
      usedPorts.delete(port);
      throw new Error("stopped while starting");
    }
    const [cmd, ...pre] = childCommand;
    const args = [...pre, "--cdp-endpoint", cdpOf(route), "--port", String(port), "--host", "127.0.0.1", ...childArgs];
    // In the environment, not in the arguments: those show up in process lists.
    const env = { ...process.env };
    if (route.token) env.PLAYWRIGHT_MCP_CDP_HEADERS = `${TOKEN_HEADER}: ${route.token}`;
    const proc = spawn(cmd, args, { stdio: ["ignore", "pipe", "pipe"], env });
    child.proc = proc;
    child.port = port;
    for (const stream of [proc.stdout, proc.stderr]) {
      stream.on("data", (chunk) => {
        for (const line of String(chunk).split("\n")) if (line.trim()) say(`[${child.label}] ${line}`);
      });
    }
    // The port stays reserved until the process (and its output) is gone.
    proc.on("close", () => {
      usedPorts.delete(port);
      forgetToken(route);
    });
    const ended = new Promise((_, reject) => {
      proc.once("error", (err) => {
        usedPorts.delete(port);
        reject(err);
      });
      proc.once("exit", (code, signal) => reject(new Error(`child exited while starting (${signal || code})`)));
    });
    proc.on("exit", (code, signal) => {
      if (child.live && child.proc === proc && children.get(key) === child) {
        children.delete(key);
        clearTimeout(child.timer);
        for (const res of child.open) res.destroy();
        say(`router: child for ${child.label} exited (${signal || code})`);
      }
    });
    proc.on("error", (err) => say(`router: child for ${child.label}: ${err.message}`));
    say(`router: started child for ${child.label}`);
    try {
      await Promise.race([waitForPort(port, Date.now() + startTimeoutMs, () => proc.exitCode !== null || proc.signalCode !== null), ended]);
      if (proc.exitCode !== null || proc.signalCode !== null) throw new Error("child exited while starting");
    } catch (err) {
      proc.kill("SIGTERM");
      throw err;
    }
    child.live = true;
  }

  async function spawnChild(key, route, child) {
    for (let attempt = 1; ; attempt++) {
      try {
        await startOnce(key, route, child);
        return;
      } catch (err) {
        if (child.stopped || attempt >= startAttempts) throw err;
        say(`router: start of ${child.label} failed (${err.message}), retrying`);
      }
    }
  }

  // The entry is registered BEFORE anything is awaited, so a burst of first
  // requests for one session shares one child instead of starting several.
  async function ensureChild(route) {
    const key = keyOf(route);
    let child = children.get(key);
    if (!child) {
      if (key !== SHARED_KEY && countedChildren() >= maxChildren) return null;
      child = {
        proc: null, port: null, label: labelOf(route), timer: null, ready: null,
        active: 0, open: new Set(), live: false, stopped: false,
      };
      children.set(key, child);
      child.ready = spawnChild(key, route, child);
      child.ready.catch(() => {
        if (children.get(key) === child) stop(key, "start failed");
        forgetToken(route);
      });
    }
    await child.ready;
    return child;
  }

  function proxy(req, res, key, child, rest) {
    child.active += 1;
    child.open.add(res);
    arm(key, child);
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      child.open.delete(res);
      child.active -= 1;
      arm(key, child);
    };
    const headers = { ...req.headers, host: `127.0.0.1:${child.port}` };
    delete headers[TOKEN_HEADER];
    const upstream = http.request(
      { host: "127.0.0.1", port: child.port, method: req.method, path: rest, headers },
      (up) => {
        res.writeHead(up.statusCode || 502, up.headers);
        up.pipe(res);
        // The child went away mid-response (crash, stop): abort the client's
        // response instead of leaving it open forever.
        up.on("error", () => res.destroy());
        up.on("close", () => {
          if (!up.complete) res.destroy();
        });
      },
    );
    upstream.on("error", (err) => {
      say(`router: upstream error for ${child.label}: ${err.message}`);
      if (res.headersSent) {
        res.destroy();
        return;
      }
      res.writeHead(502, { "content-type": "text/plain" });
      res.end("router: playwright-mcp unavailable");
    });
    req.pipe(upstream);
    res.on("close", () => {
      upstream.destroy();
      finish();
    });
  }

  // A child only for a client the gateway lets in; checked once per child
  // start, not per request.
  async function admitted(route, res) {
    if (children.has(keyOf(route))) return true;
    for (const secret of secretsOf(route)) tokens.add(secret);
    try {
      const access = await checkAccess(cdpOf(route), route.token);
      if (access === "refused") {
        // Not 401: MCP clients answer that with a sign-in flow.
        res.writeHead(403, { "content-type": "text/plain" });
        res.end("router: browser access needs proof - send this client's X-MC-Browser-Token header");
        forgetToken(route);
        return false;
      }
      if (access === "ok" || route.kind !== "session") return true;
      res.writeHead(404, { "content-type": "text/plain" });
      res.end("router: unknown browser session");
    } catch (err) {
      // Without a session the child may start: it connects on its first tool
      // call, and the browser may be back by then.
      if (route.kind !== "session") return true;
      say(`router: gateway check for ${labelOf(route)} failed: ${err.message}`);
      res.writeHead(502, { "content-type": "text/plain" });
      res.end("router: cdp-gateway unavailable");
    }
    forgetToken(route);
    return false;
  }

  async function handle(req, res) {
    const url = req.url || "/";
    if (req.method === "GET" && url === "/healthz") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: true, children: children.size }));
      return;
    }
    if (req.headers.origin !== undefined) {
      res.writeHead(403, { "content-type": "text/plain" });
      res.end("router: not available to web pages");
      return;
    }
    const control = /^\/_router\/sessions\/([^/?]+)$/.exec(url);
    if (control) {
      const token = control[1];
      if (req.method !== "DELETE" || !TOKEN_RE.test(token)) {
        res.writeHead(404).end();
        return;
      }
      const own = [...children.keys()].filter((key) => key.split("#")[0] === `session:${token}`);
      const stopped = own.map((key) => stop(key, "session ended")).some(Boolean);
      res.writeHead(stopped ? 200 : 404, { "content-type": "application/json" });
      res.end(JSON.stringify({ stopped }));
      return;
    }
    const route = parseRoute(url);
    if (!route) {
      res.writeHead(404, { "content-type": "text/plain" });
      res.end("router: unknown route");
      return;
    }
    const token = req.headers[TOKEN_HEADER];
    if (typeof token === "string" && TOKEN_RE.test(token)) route.token = token;
    if (!(await admitted(route, res))) return;
    let child;
    try {
      child = await ensureChild(route);
    } catch (err) {
      say(`router: could not start child for ${labelOf(route)}: ${err.message}`);
      res.writeHead(502, { "content-type": "text/plain" });
      res.end("router: playwright-mcp did not start");
      return;
    }
    if (!child) {
      forgetToken(route);
      res.writeHead(503, { "content-type": "text/plain" });
      res.end("router: too many browser sessions at once");
      return;
    }
    proxy(req, res, keyOf(route), child, route.rest);
  }

  return {
    listen(port, host) {
      server = http.createServer((req, res) => {
        handle(req, res).catch((err) => {
          say(`router: ${err.message}`);
          if (!res.headersSent) res.writeHead(500);
          res.end();
        });
      });
      return new Promise((resolve) => server.listen(port, host, resolve));
    },
    get port() {
      return server?.address()?.port;
    },
    childCount: () => children.size,
    tokenCount: () => tokens.size,
    async close() {
      for (const key of [...children.keys()]) stop(key, "router closing");
      if (server) await new Promise((resolve) => server.close(resolve));
    },
  };
}

// CLI: router.mjs --gateway <url> --legacy-cdp-endpoint <url> [--listen 8931]
//                 [--idle-minutes 30] [--max-children 16] -- <playwright-mcp args>
// --max-children counts session and agent children; the shared one is extra.
const OWN_FLAGS = new Set(["--listen", "--host", "--gateway", "--legacy-cdp-endpoint", "--idle-minutes", "--max-children"]);

export function parseCli(argv) {
  const sep = argv.indexOf("--");
  const own = sep >= 0 ? argv.slice(0, sep) : argv;
  const childArgs = sep >= 0 ? argv.slice(sep + 1) : [];
  // Every router flag takes a value; anything else is a mistake (e.g. a
  // playwright-mcp flag placed before `--`) and must not start a server.
  for (let i = 0; i < own.length; i += 2) {
    if (!OWN_FLAGS.has(own[i]) || own[i + 1] === undefined) {
      throw new Error(`unknown router flag: ${own[i]} (playwright-mcp flags go after --)`);
    }
  }
  const get = (name, fallback) => {
    const i = own.indexOf(name);
    return i >= 0 ? own[i + 1] : fallback;
  };
  return {
    listen: Number(get("--listen", "8931")),
    host: get("--host", "0.0.0.0"),
    gatewayUrl: get("--gateway", "http://cdp-browser:9300"),
    legacyCdpEndpoint: get("--legacy-cdp-endpoint", "http://cdp-browser:9300"),
    idleMs: Number(get("--idle-minutes", "30")) * 60 * 1000,
    maxChildren: Number(get("--max-children", "16")),
    childArgs,
  };
}

if (import.meta.url === pathToFileURL(process.argv[1] || "").href) {
  let cli;
  try {
    cli = parseCli(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`router: ${err.message}\n`);
    process.exit(2);
  }
  const router = createRouter(cli);
  await router.listen(cli.listen, cli.host);
  process.stderr.write(`router: listening on ${cli.host}:${cli.listen}\n`);
  for (const sig of ["SIGTERM", "SIGINT"]) {
    process.on(sig, async () => {
      await router.close();
      process.exit(0);
    });
  }
}
