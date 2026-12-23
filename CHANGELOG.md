# Changelog / 更新记录

There has been no tagged release yet. Versions below are the package version in `pyproject.toml`.

目前还没有正式发布的版本，下面的版本号对应 `pyproject.toml`。

## 0.1.0.dev1 (unreleased)

### Reading and evidence / 阅读与证据
- Workbench reading view: quotations open at their place in the source, with folded source text and review details, and 44 px touch targets.
- Offline HTML report and evidence ZIP, with `scripts/verify-research-evidence.py` to check one on another computer.
- The maintainer's own Windows acceptance of this part, before it was merged with the Grok work: two runs of 1,229 tests, 184 quotation round trips in three browsers, install and rollback. Screen readers were not tried.

### Agents / 智能体
- X Search through Grok (`x.search`), an MCP server, and a Grok Build / Claude Code plugin with a `/pulse` command.
- MCP: `read_record`, `resume_job`, `cancel_job`; `search_saved` returns the matching passages; `status` lists backends, profiles and accounts; `collect_pages` fetches every listed page.
- MCP: `list_jobs`; saved proxies for web tools; waiting time separate from the job's time limit; results without internal statistics and marked as quoted material.
- `GET /api/records/{key}/{hash}` reads saved text in slices; `view=progress` and `view=brief` keep polling small.

### Security / 安全
- Pages from the web can no longer lead the program into a private network (`network_scope`), and its own ports are never collected.
- A site name with one harmless and one private address no longer passes the private-network check, and the address that was really reached is checked again.
- Local names such as `http://router.lan/` are refused behind a proxy too.
- The program's own port stays refused when a second copy fails to start.
- `research.answer` applies the private-network check to the pages it reads.
- A small packed page can no longer unpack into gigabytes of memory; unusual or repeated compression is refused.
- Addresses with a user name and password, and `cookies` parameters, are refused before anything is stored.
- MCP hosts can collect only `http` and `https` pages, on public addresses unless `RESEARCH_MCP_ALLOW_PRIVATE_NETWORK=1` is set.
- The program's own state folder and UNC paths are refused as inputs; custom headers are not sent on to another site after a redirect; request bodies are limited to 32 MB; the token file is private from the moment it is created.

### Fixed / 修正
- A site that refuses access stops only its own pages; the rest of the task goes on.
- Local text, Markdown and JSON files, and text pages read for an answer, are no longer cut at the first `<`.
- `search.local` finds English words written next to Chinese ones, and lists pages with every word in the title first. It no longer waits while two collections run.
- A site reached only through a link, redirect or search can no longer be closed for later tasks by a refusal.
- A compressed page that was cut off, and a page nested too deeply to read whole, are reported instead of being called complete.
- Built-in answers and their fixed notes follow the language of the question.
- Resuming retries failed pages, and their errors stay in the result when another site refuses access; ended tasks can no longer be cancelled into a state that cannot be resumed.
- A pause takes effect while a page is still loading.
- `collect` takes a plain file path, prints the task number and what to do next; `Ctrl+C` prints how to continue.
- `doctor` checks the program's files even when the library is elsewhere, and exits with an error when it finds one.
- `search.local` finds Chinese words inside longer text, no longer reads every saved page again for each search, and falls back to pages that match most of the words of a question.
- JSON, plain text and Markdown pages keep their full text; GBK, Big5 pages decode correctly, also when the server or the page declares the wrong one of these encodings; a damaged PDF fails that page, not the job.
- Two programs started at the same moment on a new library no longer fail with a locked database.
- Interrupted jobs are recovered when the command line starts; `Ctrl+C` and service stops leave a resumable job; `collect` exits with an error when nothing was saved.
- Common errors say what to do, and misspelled or mixed-up parameter names are reported.
- Cancelling a download on Windows no longer turns the job into a failure when the partial file is still held.
- A browser that stops answering while it closes can no longer hold a task open.
- Named browser profiles work on every Windows drive, not only `F:`.
- `doctor` works in a public clone and with a plain pip install.

### Removed / 移除
- Image generation, visual understanding, word clouds and the local answer model, with their setup scripts.

### Project / 项目
- The full test suite runs on Linux and Windows with real browsers for every change.
- Licence records for html2text (GPL-3.0) and the two signing scripts; see the open question in [LICENSE.md](LICENSE.md).

## 0.1.0.dev0 (2026-11-07)

First public source snapshot.
