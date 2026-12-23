# Grok integration / Grok 集成

[Overview](../README.md) · [Model API](MODEL_API.md) · [Agent integration](AGENT_INTEGRATION.md) · [中文](#中文说明)

Crawl_for_agent works with Grok in three ways:

1. **`x.search`** uses Grok's server-side X Search to find posts. It then saves each post's public text, so X discussion can be searched and cited next to web pages and Chinese-platform posts.
2. **An xAI model profile** lets `research.answer` and `answer.model` write cited answers with Grok.
3. **A Grok Build plugin** gives the Grok Build CLI an MCP server, a research skill and a `/pulse` command. Claude Code and Codex can use the same MCP server.

![X, the web and Chinese platforms, in one evidence trail](assets/grok-x-research.png)

## Why X Search, and why it is not the evidence

Grok can search X posts, users and threads, which ordinary web search cannot do. The model still chooses which posts to cite and summarizes them in its own words. Crawl_for_agent therefore keeps the two apart:

| What | Stored as | Used in answers |
|---|---|---|
| Grok's overview | `grok / x_search_overview`, `source_usable: false` | No. Saved for orientation and audit only. |
| Each cited post | `x / post` with the post's public text, author, URL and an HTML hash | Yes |
| A post that is deleted, protected or unreachable | A `failure` entry in the job summary | No |

Post text comes from X's public oEmbed endpoint (`publish.x.com/oembed`). No X login or scraping is involved. Replies, quoted posts and media are not collected.

## Set up

1. **Save an xAI profile.** In the workbench, open **模型 API 配置** and choose **xAI Grok**. The base URL (`https://api.x.ai/v1`) and a default model are filled in; enter your API key from [console.x.ai](https://console.x.ai). The key stays in the private local store and never appears in jobs, logs or MCP responses.
2. **Install the MCP server** into the project's Python environment:
   ```powershell
   pip install -e ".[mcp]"
   ```
   This adds the `research-crawler-mcp` command, which finds the clone on its own. Set `RESEARCH_CRAWLER_HOME` only to point it at a different clone.
3. **Start the local service** with `research-crawler serve`, or `scripts/start-research.ps1` on Windows. The MCP server is a thin client of this service.
4. **If your network cannot reach `api.x.ai` or `x.com` directly**, save a proxy in the service and pass its name as `proxy_id`. The same proxy is used for the Grok call and for reading posts.

## Run an X search

Through the CLI, with a parameters file:

```json
{"query": "Grok Build plugin marketplace", "xai_profile": "grok", "limit": 8,
 "from_date": "2026-11-01", "to_date": "2026-12-01", "excluded_handles": ["spam_account"]}
```

```bash
research-crawler run x.search --params-file request.json
```

| Parameter | Meaning |
|---|---|
| `query` | 1–300 characters |
| `xai_profile` | Name of a saved profile whose provider is `xai` |
| `limit` | 1–20 posts to read (default 8) |
| `allowed_handles` / `excluded_handles` | Up to 20 handles, without `@`. Not both. |
| `from_date` / `to_date` | `YYYY-MM-DD`. `to_date` is exclusive. |
| `fetch_posts` | Default `true`. `false` keeps only the overview and the cited URLs. |
| `proxy_id` | Optional saved proxy |

**Cost and resume.** Each job makes one billed xAI Responses API call. Token counts and X Search usage (`x_search_calls`, `x_posts_fetched`) are recorded in the summary. If some posts could not be read, the job ends `partial`. Resuming it retries only those posts and never repeats the Grok call. If the Grok call itself fails, the job ends `partial` with `search_status: "grok_unavailable"` and the reason, and a resume tries the call again.

After the job, `search.local` and `answer.model` see the posts like any other saved source.

## Answer with Grok

Any saved `xai` profile also works as an answer backend:

```json
{"query": "...", "question": "...", "answer_backend": "api", "api_profile": "grok"}
```

It uses xAI's OpenAI-compatible Chat Completions endpoint. See the [Model API guide](MODEL_API.md) for the evidence budget and review steps.

## Grok Build plugin

The plugin lives in [`integrations/grok-build`](../integrations/grok-build) and contains:

- `plugin.json`: the manifest
- `.mcp.json`: starts `research-crawler-mcp`
- `skills/cross-platform-research`: when and how to combine X, web and Chinese-platform research, and the evidence rules
- `commands/pulse.md`: `/pulse <topic>` compares the X discussion with Xiaohongshu discussion

Install it from this repository's marketplace index (`.grok-plugin/marketplace.json`):

```bash
grok plugin marketplace add https://github.com/AresWei/Crawl_for_agent
grok plugin install crawl-for-agent --trust
```

Or point Grok Build at a local clone: `grok --plugin-dir ./integrations/grok-build`. Grok Build also reads the Claude Code layout, so `.claude-plugin/marketplace.json` makes the same plugin installable in Claude Code (`/plugin marketplace add AresWei/Crawl_for_agent`).

**The command must be findable.** The plugin starts `research-crawler-mcp` by name, and that command lives inside the project's virtual environment. Start Grok Build from a terminal where the environment is active, or add its `Scripts` (Windows) or `bin` folder to `PATH`.

**Other hosts** (Claude Code without the plugin, Codex, Cursor): see [MCP setup](AGENT_INTEGRATION.md#mcp-setup--mcp-配置).

| MCP tool | Job |
|---|---|
| `status` | Lists available capabilities |
| `x_search` | `x.search` |
| `list_jobs` | Recent jobs |
| `web_search`, `collect_pages` | `web.search`, `web.collect` |
| `platform_search` | `platform.collect` in search mode, with a saved account |
| `search_saved` | `search.local` |
| `research_answer` | `research.answer` |
| `read_record` | Full saved text behind a `record:` reference |
| `job_status`, `resume_job`, `cancel_job` | Follow, continue or stop an earlier job |

Tools return the job summary and short excerpts with `record:` references. Full text stays in the local library.

## Validation status

- `x.search`, the MCP server and the plugin layout are covered by local tests with simulated xAI and oEmbed responses (`tests/test_x_search.py`, `tests/test_mcp_server.py`, `tests/test_grok_plugin.py`).
- An end-to-end run (local service → MCP stdio → `x.search` → simulated xAI endpoint) passed on Linux.
- Post-text retrieval was checked against the live oEmbed endpoint on 2026-12-05; the recorded response is a test fixture.
- A call to the real xAI API and plugin installation in the Grok Build CLI have **not** yet been validated. The xAI request format follows the [X Search](https://docs.x.ai/developers/tools/x-search) and [citations](https://docs.x.ai/developers/tools/citations) documentation; the plugin layout follows Grok Build's manifest rules.

---

## 中文说明

Crawl_for_agent 通过三种方式接入 Grok：

1. **`x.search`**：用 Grok 服务端的 X Search 找帖子，再保存每条帖子的公开原文。这样 X 上的讨论可以和网页、中文平台内容放在一起检索、引用。
2. **xAI 模型配置**：`research.answer` 和 `answer.model` 可以用 Grok 生成带引用的回答。
3. **Grok Build 插件**：为 Grok Build CLI 提供 MCP 服务、研究 Skill 和 `/pulse` 命令。Claude Code、Codex 也可以用同一个 MCP 服务。

### Grok 负责发现，原文才是证据

Grok 能搜索 X 的帖子、用户和讨论串，这是普通网页搜索做不到的。但引用哪些帖子由模型决定，概览也是模型自己的话。所以程序把两者分开保存：

| 内容 | 存储方式 | 是否用于回答 |
|---|---|---|
| Grok 概览 | `grok / x_search_overview`，标记 `source_usable: false` | 否，仅供参考和审计 |
| 每条被引用的帖子 | `x / post`，含公开原文、作者、链接和 HTML 哈希 | 是 |
| 已删除、受保护或无法访问的帖子 | 任务摘要里的 `failure` | 否 |

帖子原文来自 X 的公开 oEmbed 接口，不需要登录 X，也不做页面抓取。回复、引用帖和图片视频不采集。

### 配置

1. **保存 xAI 配置**：在工作台打开 **模型 API 配置**，提供方选 **xAI Grok**，会自动填好服务地址和默认模型，再填入 [console.x.ai](https://console.x.ai) 的密钥。密钥只存在本机私密配置里，不会出现在任务、日志或 MCP 返回结果中。
2. **安装 MCP 服务**：在项目的 Python 环境里运行 `pip install -e ".[mcp]"`，会得到 `research-crawler-mcp` 命令，它会自动找到项目目录。只有要指向别的目录时才需要设置 `RESEARCH_CRAWLER_HOME`。
3. **启动本机服务**：运行 `research-crawler serve`，或 Windows 上的 `scripts/start-research.ps1`。MCP 服务只是它的轻量客户端。
4. **网络无法直连 `api.x.ai` 或 `x.com` 时**：在服务里保存代理，并通过 `proxy_id` 传入名称。Grok 调用和帖子读取会使用同一个代理。

### 参数

把参数写进文件，再运行 `research-crawler run x.search --params-file request.json`：

| 参数 | 含义 |
|---|---|
| `query` | 1–300 个字符 |
| `xai_profile` | 已保存的 xAI 配置的名称 |
| `limit` | 读取 1–20 条帖子，默认 8 |
| `allowed_handles` / `excluded_handles` | 最多 20 个账号名，两者只能用一个 |
| `from_date` / `to_date` | `YYYY-MM-DD`，不含 `to_date` 当天 |
| `fetch_posts` | 默认 `true`；`false` 只保留概览和链接 |
| `proxy_id` | 可选，已保存的代理名称 |

### 费用与续跑

每个任务调用一次 xAI Responses API（计费），摘要中会记录 token 数和 X Search 用量。部分帖子读取失败时任务为 `partial`，续跑只重试这些帖子，**不会重复调用 Grok**。Grok 调用本身失败时，任务为 `partial` 并记录 `grok_unavailable` 和原因，续跑时会重新调用。

### 安装插件

```bash
grok plugin marketplace add https://github.com/AresWei/Crawl_for_agent
grok plugin install crawl-for-agent --trust
```

插件按名字调用 `research-crawler-mcp`，这个命令装在项目的虚拟环境里：请在已激活该环境的终端里启动 Grok Build，或把环境的 `Scripts`（Windows）/ `bin` 目录加入 `PATH`。

也可以用本地目录：`grok --plugin-dir ./integrations/grok-build`。Grok Build 兼容 Claude Code 的插件格式，所以同一个插件也能在 Claude Code 里安装。

### 验证范围

`x.search`、MCP 服务和插件结构已通过本地模拟测试；Linux 上已跑通"本机服务 → MCP → `x.search` → 模拟 xAI 接口"的完整流程。帖子原文读取已于 2026-12-05 对真实 oEmbed 接口验证。**真实 xAI API 调用和 Grok Build CLI 中的插件安装尚未验证。**
