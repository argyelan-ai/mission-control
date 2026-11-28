---
name: web-search
description: "Search the web through Mission Control (`mc search` or the MCP tool web_search) and cite every source; never put private data in a query. Use when a task needs current facts, docs, versions, prices or news from the internet. · DE: Websuche über Mission Control (`mc search` oder MCP-Tool web_search), jede Quelle zitieren, keine privaten Daten in die Suche."
license: MIT
version: "1.0"
---

# Web search

Mission Control has a web search. You do not need a browser, an API key or a
network route to the search engine: MC asks its SearXNG engine for you and
gives back a short list — title, url, snippet.

## How to search

Command line (every agent with the `mc` CLI):

```
mc search "DGX Spark memory bandwidth"
mc search "fastapi lifespan" --lang en --n 5
mc search "Mietrecht Kündigungsfrist" --lang de
mc search "postgres 17 release notes" --json
```

- `--lang`: result language, e.g. `de` or `en` (default: the engine decides).
- `--n`: number of results, 1-20 (default 8).
- `--json`: the raw answer (`query`, `count`, `results[]` with `title`, `url`, `snippet`).

MCP (harnesses that use MC's MCP server): call the tool `web_search` with
`query`, optional `lang` and `n`. Same results.

## Rules

1. **Cite your sources.** Every fact you take from a result gets its url next
   to it (inline or in a "Sources" list). No url, no claim.
2. **Snippets are not proof.** A snippet is a teaser. For anything that
   matters (numbers, versions, quotes, legal or medical facts) open the page
   and read it before you rely on it — or say clearly that you only saw the
   snippet.
3. **No private data in a query.** The query leaves this machine and goes to
   public search engines. Never search for names of people, addresses,
   phone numbers, e-mail addresses, customer or patient data, internal host
   names, tokens or passwords. Search for the general question instead
   ("python error X" — not the file path or the server name around it).
4. **Few, good queries.** Start specific, then widen. Two or three searches
   are usually enough; do not loop the same query.
5. **Say when it did not work.** No results, or an error such as "not set
   up" / "not reachable": report that plainly and go on without inventing
   facts.

## When search is not available

`mc search` answers with a clear message when MC has no engine:

- "Web search is not set up" — the operator has switched web search off.
- "not reachable" / "did not answer in time" — the engine is down or slow.
- "Too many web searches" / "busy" (HTTP 429) — you searched too often. Wait
  the seconds it names, then search less: fewer, better queries.

Tell the operator in your report; do not try to reach search engines some
other way.
