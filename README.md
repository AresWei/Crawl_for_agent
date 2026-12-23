# Crawl_for_agent

**From the open web to answers you can trace.**

[English](README.md) · [简体中文](README.zh-CN.md) · [Get started](docs/GETTING_STARTED.md) · [Usage](docs/USAGE.md) · [Architecture](docs/ARCHITECTURE.md) · [Grok](docs/GROK.md)

![Crawl_for_agent](docs/assets/hero.png)

Crawl_for_agent is a local research tool for AI agents. It collects web pages, posts from Chinese platforms and X, and local files into one library on your computer. Your agent can then search that library, answer from it, and point to the exact passage behind each claim.

It runs on your own machine, listens only on `127.0.0.1`, and can be used through MCP, the command line, a local HTTP API or a browser workbench (the workbench is in Chinese only).

> **Licence first.** This repository contains code from [Crawl4AI](https://github.com/unclecode/crawl4ai) (Apache-2.0 with attribution) and [MediaCrawler](https://github.com/NanmiCoder/MediaCrawler) (**non-commercial learning licence**), plus html2text (GPL-3.0). The platform adapters may be used for learning and research only. There is no blanket licence for commercial use. Details: [LICENSE.md](LICENSE.md).

## Quick start

You need Python 3.12 or later.

```bash
git clone https://github.com/AresWei/Crawl_for_agent.git
cd Crawl_for_agent
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[mcp]"
python -m playwright install chromium   # optional: only for pages that need a browser

research-crawler collect https://example.com --max-pages 1
research-crawler serve                  # workbench at http://127.0.0.1:8946
```

On Windows you can use the scripts instead; they keep the runtime, caches and browsers inside the project folder. Both routes are in [Getting started](docs/GETTING_STARTED.md).

To give an agent access, keep `research-crawler serve` running and add the MCP server to the host:

```bash
claude mcp add crawl-for-agent -- /path/to/Crawl_for_agent/.venv/bin/research-crawler-mcp
```

Other hosts, and the tools you get, are listed in [Agent integration](docs/AGENT_INTEGRATION.md).

## What it does

| Capability | What you can do |
|---|---|
| Web collection | Save pages as HTML and Markdown over HTTP or with a browser, extract fields, explore a site within a budget, take screenshots, read PDFs, plain text and local HTML files |
| Platform collection | Search, detail, creator and comment collection for Xiaohongshu, Douyin, Kuaishou, Bilibili, Weibo, Tieba and Zhihu, with an account you have logged in to yourself |
| X via Grok | Find posts with Grok's X Search and save each post's public text as evidence; Grok's own summary is stored apart and never cited |
| Search and answers | Search the web or your saved library, optionally across languages, and get answers in which every claim is checked against a quotation |
| Reading and evidence | Open a cited quotation in its source text, and export an offline report with a verifiable evidence ZIP |
| Comments and media | Classify and report on collected comments, download media, and run local OCR and speech transcription |
| Export | JSON, JSONL, CSV, Excel, SQLite, or your own MySQL, PostgreSQL and MongoDB |

What has been tried on real sites, and what has only been tested with fixtures, is listed line by line in the [capability matrix](docs/CAPABILITIES.md). In short: Xiaohongshu, Bilibili and Tieba have live samples; Douyin, Kuaishou, Weibo and Zhihu still need a real logged-in run; real xAI, OpenAI-compatible and Anthropic calls have not been made yet.

![Platform research](docs/assets/platform-research.png)

## How an answer is built

**Discover → Collect → Read → Answer → Reuse**

Search results are only leads. The program fetches the pages, saves the text with its address, time and content hash, and drafts an answer that must quote that text. A second pass checks each claim against its quotation and drops the ones that do not hold. If a page cannot be opened or the budget runs out, the job ends as `partial` and says what is missing, and you can resume it later without fetching everything again.

![Evidence workflow](docs/assets/evidence-flow.png)

Your agent can also skip the built-in answer step: let it collect and search through the tools, then write the answer itself from the saved text.

## Works with Grok

Ordinary web search does not reach most posts on X. `x.search` uses Grok's X Search to find them, then saves the public text of each post next to your web pages and Chinese-platform posts. A Grok Build plugin adds the MCP server, a research skill and a `/pulse` command that compares the X discussion with the Chinese one.

![X, the web and Chinese platforms, in one evidence trail](docs/assets/grok-x-research.png)

```bash
grok plugin marketplace add https://github.com/AresWei/Crawl_for_agent
grok plugin install crawl-for-agent --trust
```

Setup, cost and what is still unverified: [Grok integration](docs/GROK.md).

## Choosing who writes the answer

| Option | How it is paid | Status |
|---|---|---|
| Your agent, in its own conversation | Your agent's plan or API | Tested with a standard MCP client; not yet accepted inside each agent tool |
| `codex` backend (default for built-in answers) | Codex CLI signed in with a ChatGPT account | Live samples on Windows |
| `api` backend | Your own key for an OpenAI-compatible, Anthropic or xAI endpoint | Tested against simulated endpoints only |

The program never switches from an account to a paid API by itself. See the [Model API guide](docs/MODEL_API.md).

## Try asking

> Find the official documentation for this behaviour, save the relevant pages, and explain it with quotations from them.

> Collect this creator's recent posts and comments. Which questions keep coming up? Link each one to the original.

> Use only what I have already collected. Where do the sources disagree, and what is still missing?

## Project

- [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Where the code comes from](docs/PROVENANCE.md)
- The illustrations are [generated concept art](docs/ARTWORK.md), not screenshots.

## License

Mixed licences, including non-commercial terms. Read [LICENSE.md](LICENSE.md) and [NOTICE.md](NOTICE.md) before you use or redistribute this code.
