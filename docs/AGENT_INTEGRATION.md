# Agent integration / 智能体接入

[Usage](USAGE.md) · [Architecture](ARCHITECTURE.md) · [Capabilities](CAPABILITIES.md)

Crawl_for_agent gives users a persistent collection and research workspace. Users can work through Codex, Claude Code, or another agent tool using the Skill, CLI, or local HTTP API, and choose a supported account subscription or model API for reasoning over the returned material.

Crawl_for_agent 为用户提供持久化的采集与研究工作空间。用户可以在 Codex、Claude Code 等智能体工具中，通过 Skill、命令行或本机 HTTP API 调用，并自主选择受支持的账号订阅或模型 API 来分析返回资料。

![Agent and research workspace](assets/agent-harness.png)

[Artwork notes / 插画说明](ARTWORK.md)

## Choose the connection / 选择接入方式

| Connection / 方式 | Setup / 配置 | Best fit / 适用场景 |
|---|---|---|
| Skill | Copy [the template](../skill/research-crawler/SKILL.md) into the host's supported skill location and provide the clone root / 复制模板到智能体工具支持的技能目录，并指定项目位置 | Conversational collection and research / 对话式采集研究 |
| MCP server | See [MCP setup](#mcp-setup--mcp-配置) below, or install the [Grok Build plugin](GROK.md#grok-build-plugin) / 见下方 MCP 配置，或安装 Grok Build 插件 | Grok Build, Claude Code, Codex and other MCP hosts / 支持 MCP 的智能体工具 |
| CLI | Allow the host to invoke the configured project entrypoint / 允许智能体工具调用已配置的项目入口 | Explicit jobs, local scripts and inspection / 明确任务、本机脚本与结果检查 |
| Local HTTP API | Start the local service and configure a private authenticated client / 启动本机服务，配置私密鉴权客户端 | Custom tools and local integrations / 自定义工具与本地集成 |

Use the clone root supplied by the user or `RESEARCH_CRAWLER_HOME`. An installed Skill copy reads documentation from that root. Installation and tool permissions follow the selected agent tool's configuration. Codex has live conversational and account-backend samples on Windows. The MCP server is tested over stdio against a running service, but not yet inside Claude Code, Grok Build or other hosts.

使用用户指定目录或 `RESEARCH_CRAWLER_HOME`。单独安装的 Skill 从该目录读取文档，安装位置与工具权限遵循所选智能体工具的配置。Codex 在 Windows 上已有对话和账号后端的真实样本；MCP 服务已通过 stdio 连接真实运行的本机服务测试，但还没有在 Claude Code、Grok Build 等工具里实际验收。

## MCP setup / MCP 配置

1. Install with the `mcp` extra: `pip install -e ".[mcp]"` in the project's environment.
2. Start the service and leave it running: `research-crawler serve`, or `scripts/start-research.ps1` on Windows. The MCP server is a thin client of that service.
3. Add the server to your host. Use the **full path** of `research-crawler-mcp`, because it lives inside the virtual environment and is usually not on `PATH`:

   | Install route | Path |
   |---|---|
   | pip, Linux | `/path/to/Crawl_for_agent/.venv/bin/research-crawler-mcp` |
   | pip, Windows | `C:\path\to\Crawl_for_agent\.venv\Scripts\research-crawler-mcp.exe` |
   | project scripts | `C:\path\to\Crawl_for_agent\runtime\venv\Scripts\research-crawler-mcp.exe` |

   ```bash
   claude mcp add crawl-for-agent -- /path/to/Crawl_for_agent/.venv/bin/research-crawler-mcp
   codex mcp add crawl-for-agent -- /path/to/Crawl_for_agent/.venv/bin/research-crawler-mcp
   ```

   Hosts with a JSON configuration use `{"mcpServers": {"crawl-for-agent": {"command": "<full path>"}}}`.

| Tool / 工具 | What it does / 作用 |
|---|---|
| `status` | Ready capabilities, answer backends, saved profiles and accounts, by name only / 可用能力、回答后端、已存配置和账号的名称 |
| `web_search` | Search the web; results are leads, not evidence / 搜索公网，结果只是线索 |
| `collect_pages` | Save up to 50 public `http`/`https` pages / 保存最多 50 个公开网页 |
| `platform_search` | Search one Chinese platform with a saved account / 用已存账号搜索一个中文平台 |
| `x_search` | Find X posts through Grok and save their text (billed by xAI) / 通过 Grok 找 X 帖子并保存原文，xAI 计费 |
| `search_saved` | Search the local library without new requests / 只搜本机资料库 |
| `read_record` | Read the full saved text behind a `record:` reference, page by page / 分段读取 `record:` 引用背后的完整原文 |
| `research_answer` | Search, collect and write a checked answer in one job / 一次完成搜索、采集和带核对的回答 |
| `list_jobs` | Recent jobs, to find one again after a call was cut off / 最近的任务，调用中断后用来找回 |
| `job_status`, `resume_job`, `cancel_job` | Follow, continue or stop a job / 查看、继续、停止任务 |

A call waits at most `wait_seconds` (50 by default) and then returns `running`; the job goes on in the service, and `job_status` follows it. `max_seconds`, where a tool has it, limits the job itself. `web_search`, `collect_pages`, `research_answer` and `x_search` take a saved proxy as `proxy_id`.

每次调用最多等 `wait_seconds` 秒（默认 50），到时返回 `running`，任务在服务里继续跑，用 `job_status` 查看。有些工具还有 `max_seconds`，限制的是任务本身。`web_search`、`collect_pages`、`research_answer` 和 `x_search` 可以用 `proxy_id` 指定已存的代理。

Local files and private network addresses are closed to MCP hosts, because a page your agent reads could try to use the tool to reach them. To let this server collect from your own network, start it with the environment variable `RESEARCH_MCP_ALLOW_PRIVATE_NETWORK=1`. Local files can be collected from the CLI or the workbench. What you saved that way is in the library afterwards, and the agent can then read it with `search_saved` and `read_record`.

安装时带上 `mcp` 这一组依赖，保持本机服务运行，再把 `research-crawler-mcp` 的**完整路径**写进智能体工具的配置：它装在虚拟环境里，一般不在 `PATH` 中。MCP 默认不能读本机文件，也不能访问内网地址，因为智能体读到的网页可能会诱导它这么做；确实要采集自己的内网时，给这个服务设置环境变量 `RESEARCH_MCP_ALLOW_PRIVATE_NETWORK=1`。本机文件请用命令行或工作台采集；这样存进资料库的内容，智能体之后能用 `search_saved` 和 `read_record` 读到。

## Research in your agent conversation / 在智能体对话中研究

1. The host interprets the question and selects a bounded collection or retrieval task.
2. Crawl_for_agent saves original material, source identity, coverage and errors.
3. The host reads the saved evidence and answers with source references.
4. Follow-up questions reuse the library or resume the relevant task.

1. 智能体工具理解问题，选择有界采集或检索任务。
2. Crawl_for_agent保存原文、来源身份、覆盖范围与错误。
3. 智能体工具读取证据并附来源回答。
4. 后续问题复用资料库或继续原任务。

Users choose and configure the model access supported by their agent tool, including an API connection or account subscription. The selected service determines billing and available allowance. Collecting a page does not require starting the application's independent answer backend.

用户在所选智能体工具中配置模型，可使用其支持的 API 连接或账号订阅；计费与可用额度由所选服务决定。采集网页本身不需要启动程序的独立回答后端。

For example, an agent can run `web.search`, `web.collect` or `search.local`, inspect saved records, and answer in the current conversation. This avoids a second model call for the same answer. Examples are in [Usage](USAGE.md).

例如，智能体可以执行 `web.search`、`web.collect` 或 `search.local`，读取记录后直接在当前对话回答，避免同一回答再次调用独立模型。示例见[使用方式](USAGE.md)。

## Local HTTP interface / 本机HTTP接口

The default address is `http://127.0.0.1:8946`. API requests require the `X-Research-Token` header. The service creates/reads its local token at `<configured-root>/state/api-token`; an integration should load it privately and keep it out of model messages, logs, command history and repository files.

默认地址为 `http://127.0.0.1:8946`。API请求使用 `X-Research-Token` 请求头；服务在 `<配置目录>/state/api-token` 创建／读取本地令牌。接入程序应私密加载，不把值放入模型消息、日志、命令历史或仓库。

| Request / 请求 | Purpose / 用途 |
|---|---|
| `GET /api/status` | Registered handlers and runtime availability / 已注册能力及运行状态 |
| `POST /api/jobs` | Submit `{"kind":"web.collect","params":{...}}`; HTTP202 returns the job / 提交任务，202返回新任务 |
| `GET /api/jobs/{job_id}` | Status, counts, records and resume limits / 状态、计数、记录及可提高上限 |
| `GET /api/jobs/{job_id}?view=progress` or `view=brief` | Small answers for polling: progress only, or records with short excerpts / 适合轮询的精简返回 |
| `GET /api/records/{record_key}/{content_hash}?offset=0&limit=8000` | Saved text of one record version, in slices of up to 40,000 characters / 分段读取某条记录某个版本的原文 |
| `POST /api/jobs/{job_id}/resume` | Resume with existing settings or an explicit supported record increase / 按原配置或明确提高条数继续 |
| `POST /api/jobs/{job_id}/pause` | Request a running task to pause / 请求暂停运行任务 |
| `POST /api/jobs/{job_id}/cancel` | Request cancellation / 请求取消 |

The API checks loopback host and request origin as well as the token. Keep integrations local. Jobs run asynchronously; inspect persisted status instead of treating HTTP202 as completion. Poll at a reasonable interval and honor concurrency limits.

接口同时检查本机主机、请求来源和令牌，集成保持本机访问。任务异步执行，HTTP202表示已提交，应继续查看持久状态；合理设置查询间隔并遵守并发上限。

## Application answer configuration / 程序内回答配置

Use this route when the application itself should persist generation, quotation review and eligible repair, independently of the host conversation.

需要程序独立保存生成、引文审核及有限修正流程时，使用这条路线。

| Setting / 配置 | Current behavior / 当前行为 |
|---|---|
| `research.answer` | Search, fetch, select context, generate and review / 搜索、采集、组织上下文、生成与审核 |
| `answer.model` | Model answer over stored material / 基于已存资料进行模型回答 |
| `answer_backend:"codex"` | Existing Codex CLI with ChatGPT login; network and account allowance / 已有Codex CLI及ChatGPT登录，使用网络和账户额度 |
| `answer_backend:"api"`, `api_profile:"my-model"` | User-configured OpenAI-compatible or Anthropic API / 用户配置的 OpenAI 兼容接口或 Anthropic API |
| `evidence_selection:"context"` | Bounded source context with recorded ranges for Codex or API research / Codex 或 API 研究使用有界来源正文并记录范围 |

New answer jobs default to `codex`; historical parameters remain unchanged on resume. Users can explicitly choose `api` with a saved profile. The former `local` model backend was removed; old jobs that used it end as unavailable. Configure API credentials in the local workbench, then use only the profile name in jobs. See the [Model API guide](MODEL_API.md) for setup, protocol selection, and interface details.

新建回答任务默认 `codex`，历史任务恢复不改原参数。用户可以明确选择 `api` 并指定已保存配置。原来的本地模型后端 `local` 已移除，用过它的旧任务会显示后端不可用。在本机工作台配置 API 凭据后，任务只填写配置别名。配置、协议选择与接口说明见[模型 API 指南](MODEL_API.md)。

The `codex` backend specifically requires ChatGPT-account login, not a Codex CLI API-key login. The `api` backend uses its saved provider key; the project does not convert account subscription allowance into API access. Anthropic Messages support is an API implementation, not a Claude Code or Claude-subscription backend. API configuration, protocols and failure handling have local simulated evidence; real-provider execution remains unvalidated.

`codex` 后端明确要求 ChatGPT 账号登录，不接受 Codex CLI 的 API Key 登录方式。`api` 后端使用已保存的提供方密钥，项目不会将账号订阅额度转换为 API 访问。Anthropic Messages 支持属于 API 实现，不是 Claude Code 或 Claude 订阅账号后端。API 配置、协议和失败处理已有本机模拟证据，真实提供方执行仍未验收。

The Codex route requires an installed CLI with its supported ChatGPT-account login. If an executable location is needed, configure `RESEARCH_CODEX_EXE` before starting the service. This backend does not use an API key. Quota or network errors preserve sources and an incomplete outcome, with no automatic paid-API fallback.

Codex路线需要已安装CLI及其支持的ChatGPT账号登录；需明确程序位置时，在启动服务前设置 `RESEARCH_CODEX_EXE`。该后端不使用API Key。额度或网络错误保留来源及未完成状态，不自动转用付费API。

## Operating contract / 调用约定

Use user-selected sources and accounts, bounded requests, and the shared task lifecycle. Read original text for factual claims. Preserve `partial` and `auth_required` outcomes, and keep session secrets out of model input. Platform login and extension permissions remain user actions.

使用用户选定来源和账号、明确预算及共同任务生命周期；事实结论基于原文，保留 `partial` 和 `auth_required` 状态。会话秘密不进入模型输入；平台登录与扩展权限由用户操作。
