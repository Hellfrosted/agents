---
name: firecrawl-local
description: >-
  Fetch web pages, map a site, crawl sections, or search the web with Firecrawl
  Local. Use when the user asks to scrape or read a URL, map or crawl a site,
  search the web, or use Firecrawl.
disable-model-invocation: true
---

Firecrawl Local fetches pages on this machine and returns clean markdown; JavaScript pages render through local Chrome. It has two front ends: the Firecrawl MCP tools when the host exposes them, and the `firecrawl-local` CLI.

## OpenWiki first for repository knowledge

When the question is about a repository that has an `openwiki/` wiki, search that wiki before scraping the web: `openwiki_search`, then `openwiki_read` for the matching sections; `openwiki_list_workspaces` or `openwiki_list_wikis` when workspace membership is unknown. Use Firecrawl for live pages the wiki does not cover, or when OpenWiki retrieval tools are not available.

## Pick the interface

- **MCP tools available** (`firecrawl_scrape`, `firecrawl_map`, `firecrawl_crawl`, `firecrawl_check_crawl_status`, `firecrawl_search`, ...): use them. They return structured results directly, with no shell quoting.
- **Otherwise, or for what MCP lacks**: use the CLI for `crawl --out <dir>` (one markdown file per page), several URLs in one scrape, `--public-only`, `--user-agent`, or regex `--include`/`--exclude`.
- **Neither available**: tell the user to install it (`cargo install firecrawl-local`) or wire the MCP server, and stop.

Scrape, map, and crawl run locally with no API key and cost no credits. `search`, `find-tools`, `data`, and `login` call Firecrawl Cloud and need a signed-in key.

## MCP tools

| Need | Tool |
| --- | --- |
| Read a known URL as markdown | `firecrawl_scrape` (`formats: ["markdown"]`, `onlyMainContent: true`) |
| List a site's URLs | `firecrawl_map` (`search` term to filter) |
| Crawl a section | `firecrawl_crawl`, then `firecrawl_check_crawl_status` for state and results |
| Search the web (cloud) | `firecrawl_search` |
| Credits and billing | `firecrawl_credit_usage` |

## CLI

```sh
firecrawl-local scrape https://example.com --markdown
firecrawl-local scrape https://example.com -f markdown,links
firecrawl-local map https://example.com --search docs --limit 200
firecrawl-local crawl https://example.com/docs --limit 50 --max-depth 3 --out ./pages
firecrawl-local crawl https://example.com --include '^/docs/' --exclude '/changelog' --out ./pages
```

- `--browser auto|never|always` controls Chrome rendering; `never` is faster for static pages.
- `--timeout <ms>` sets the per-page timeout on `scrape` (default 30000).
- `--public-only` refuses localhost and private-network targets; use it when the URL comes from untrusted input.
- `crawl --limit` defaults to 100 pages.

## Rules

- Don't run `firecrawl-local init`: it writes MCP entries into every AI coding tool on the machine.
- Don't start `firecrawl-local mcp` or `serve` by hand. The host runs the MCP server from its own config, and `serve` is only for when the user asks for the HTTP API.
- Write crawl output outside the repo unless the user names a target folder.
- A page that comes back empty or truncated: retry once with `--browser always`, then report the URL and the error.

## Checklist

- OpenWiki checked first when the task is about a repository wiki.
- Interface choice made: MCP when exposed, CLI otherwise or for CLI-only flags.
- Cloud commands (`search`, `find-tools`, `data`, `login`) used only when needed.
- Crawl output written to a scratch directory or the folder the user named.
