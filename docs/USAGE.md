# Usage / 使用方式

[English overview](../README.md) · [中文概览](../README.zh-CN.md) · [Capabilities](CAPABILITIES.md) · [Agent integration](AGENT_INTEGRATION.md)

Start from a configured environment and use `status` to check available capabilities. Choose small page and record limits for the first task.

准备好环境后，用 `status` 查看可用能力。首次任务建议设置较小的页面与记录上限。

## Ask an agent / 在智能体中提出任务

> Find the official documentation for this behavior, save the relevant pages, and answer using quotations from the saved sources. Mark any inaccessible page or uncertain interpretation.

> 查找这项行为的官方文档，保存相关网页，再用原文引用回答。打不开的来源和不确定的解释分别说明。

> Search only the material already collected for this topic. Do not browse again. Show the source passages behind the conclusion.

> 只查这个主题已采集的资料，不重新联网。给出结论对应的原文片段。

Users can choose their agent tool's supported subscription or API connection, or configure a model API directly in the local workbench, to answer from saved sources. See [Agent integration](AGENT_INTEGRATION.md) and [Model API setup](MODEL_API.md).

用户可以选择智能体工具支持的账号订阅或 API，也可以直接在本机工作台配置模型 API，根据保存的来源回答。具体见[智能体接入](AGENT_INTEGRATION.md)与[API 配置](MODEL_API.md)。

## Collect first / 先采集原文

```bash
research-crawler collect https://example.com --max-pages 1
```

With the Windows project scripts, write `.\scripts\research.ps1` instead of `research-crawler` in every command on this page.

使用 Windows 项目脚本时，把本页命令里的 `research-crawler` 换成 `.\scripts\research.ps1`。

For structured task parameters, save JSON to a local file and pass that path:

```json
{
  "urls": ["https://example.com"],
  "max_pages": 1,
  "max_seconds": 60
}
```

```bash
research-crawler run web.collect --params-file request.json
```

`example.com` is a syntax example, not a research source. Read the resulting task status, coverage and errors rather than treating a saved file as proof of complete collection.

`example.com` 仅演示语法，不是研究来源。查看任务状态、覆盖范围和错误，不能仅凭文件存在判断采集完整。

## Search and answer / 搜索后回答

Save this task description to a parameters file and run `research.answer`:

```json
{
  "query": "Python TaskGroup cancellation official documentation",
  "question": "Why should a coroutine normally propagate cancellation after cleanup?",
  "limit": 5,
  "fetch_top": 3,
  "max_seconds": 300
}
```

This example uses the default Codex account backend. To use a saved API profile, explicitly add `"answer_backend":"api"` and `"api_profile":"your-profile"`; saving a profile alone does not change the default. Search results are fetched before answering; missing sources or conditions produce partial coverage or an insufficient-evidence result. Inspect the recorded read ranges with the answer.

此示例使用默认的 Codex 账号后端。使用已保存的 API 配置时，须明确添加 `"answer_backend":"api"` 和 `"api_profile":"配置别名"`；仅保存配置不会改变默认方式。搜索后采集原文再回答；来源或关键条件缺失时保留部分覆盖或证据不足。查看回答时一并核对实际读取范围。

## Choose a session deliberately / 明确选择会话

**Normal login** opens the selected platform so you can log in and save that session. It does not require the extension. **Extension import** reads the supported cookie subset from a deliberately selected site tab after pairing and a permission gesture. They are alternative account-preparation routes, not two mandatory steps.

**登录并保存会话**：打开所选平台，由用户正常登录并保存，不需要扩展。**通过 Chrome 扩展导入**：配对后，由用户授权读取明确选定站点页的受支持 Cookie 子集。这是两种账号准备方式，不是必须连续操作的两步。

For extension import, select the intended destination account, generate a local pairing code, open the extension from the actual platform tab, and follow its persistent authorization page. Verify the destination before import: it replaces that selected account's saved state. Never put session cookies or pairing tokens in task descriptions, source files or issue reports.

扩展导入前选择目标账号并生成本机配对码，从真实平台页点击扩展，再在持久授权页操作。先核对目标：导入会替换该账号保存的状态。不要把 Cookie、配对令牌写进任务说明、源码或问题反馈。

## Start with a bounded platform request / 从有限平台任务开始

Ask your agent for a small Xiaohongshu search and comment sample:

> Use my selected Xiaohongshu account to search for museum visits. Collect at most 2 posts, at most 3 root comments per post and one page. Keep the post links, original text and coverage status.

> 使用我选定的小红书账号搜索“博物馆”，最多2篇帖子，每篇最多3条根评论、最多1页。保存帖子链接、原文及覆盖状态。

Use this object with `platform.collect`:

```json
{"platform":"xhs","account":"your-saved-account","mode":"search","keywords":["博物馆"],"max_posts":2,"max_comments":3,"max_replies":0,"max_pages":1,"max_seconds":120}
```

For one known post with root comments:

> Read this Xiaohongshu post with my selected account: [full link]. Save at most 20 root comments across at most 2 pages; keep any remaining comment coverage explicit.

> 用我选定的账号读取这篇小红书帖子：[完整链接]。最多20条根评论、最多2页，未读部分明确标出。

```json
{
  "platform": "xhs",
  "account": "your-saved-account",
  "mode": "detail",
  "ids": ["YOUR_AUTHORIZED_NOTE_URL"],
  "max_posts": 1,
  "max_comments": 20,
  "max_replies": 0,
  "max_pages": 2,
  "max_seconds": 120,
  "signing_backend": "local"
}
```

Run it with `platform.collect` and replace the account and source placeholders. Keep the full post URL, including access parameters. `signing_backend:"service"` selects the separately configured local signing component; the default is local signing. A login challenge pauses access for normal user verification.

使用 `platform.collect` 执行，替换账号与来源占位内容，保留完整帖链及访问参数。`service` 选择已配置的本机签名组件，默认直接本地签名；遇登录验证时由本人正常完成。

## Inspect, resume, export / 查看、恢复与导出

- Read `partial`, `auth_required`, and errors as meaningful outcomes. Keep the records already obtained.
- Resume a compatible task to reuse saved source versions and eligible reviewed answers. Raising a record limit does not remove authentication or network requirements.
- Export only the selected task's records. Optional remote database export writes to the destination you explicitly configure.
- Treat model labels and semantic ranks as derived analysis. Keep original text and media available for review.

认真处理部分完成、需要登录和错误状态，保留已取得记录。恢复可复用兼容的来源版本与已审核回答；提高数量上限不会消除账号或网络条件。导出仅针对所选任务，数据库写入必须选择已配置目标。模型标签和相似度是派生分析，应保留原始材料供回查。

## Task parameters / 任务参数

The most used parameters of each task. A name the program does not know is not used, and is listed in the result as `ignored_parameters`, so a typo shows up.

每类任务最常用的参数。程序不认识的参数名不会生效，并会列在结果的 `ignored_parameters` 里，写错了能看出来。

| Task / 任务 | Main parameters / 主要参数 |
|---|---|
| `web.collect` | `urls`, `max_pages` (8), `max_depth` (0), `render` (`auto`, `http`, `browser`), `wait_for`, `css_selector`, `screenshot`, `scroll_steps`, `exclude_domains`, `account`, `proxy_id` |
| `web.seed`, `web.map` | One site: `urls`, `sources` (`robots`, `sitemap`, `cc`; `web.map` also `homepage`, `feed`, …), `respect_robots` (true) |
| `web.search` | `query`, `limit`, `fetch_top` |
| `research.answer` | `query`, `question`, `limit`, `fetch_top` (3), `answer_backend` (`codex`, `api`), `api_profile`, `evidence_selection` |
| `answer.model` | `query`, `question`, `limit` (1–10), `retrieval` (`lexical`, `semantic`), `answer_backend`, `api_profile` |
| `search.local`, `search.semantic` | `query`, `limit` |
| `platform.collect` | `platform` (`xhs`, `dy`, `ks`, `bili`, `wb`, `tieba`, `zhihu`), `mode` (`search`, `detail`, `creator`), `account`, `keywords` / `ids` / `creators`, `max_posts`, `max_comments`, `max_replies`, `interval` |
| `platform.discover` | `platform`, `mode` (for example `homefeed`), `account`, `max_items` |
| `x.search` | See [Grok](GROK.md#run-an-x-search) / 见 Grok 说明 |
| `comments.analyze` | `source_job_id`, `mode`, `max_comments` (100), `batch_size`, `stance_target` |
| `report.build` | `source_job_id`, `title`, `formats` (`markdown`, `html`, `pdf`) |

Every collecting task also accepts the limits `max_requests`, `max_seconds` and, where pages apply, `max_pages`. Requests to the same site run one after another, so a longer list of pages from one site takes proportionally longer.

所有采集任务都可以设 `max_requests`、`max_seconds` 和 `max_pages` 上限。同一个网站的请求是逐个发出的，所以同站页面越多，用时越长。

## Network scope / 网络范围

A page can link to, or redirect to, an address inside your own network. `network_scope` decides what happens then:

| Value / 值 | Behaviour / 行为 |
|---|---|
| `seeded` (default) | Public addresses, plus the private hosts you listed in `urls` yourself / 公网地址，以及你自己写在 `urls` 里的内网主机 |
| `public` | Public addresses only. `research.answer`, `web.search` and the MCP server use this / 只允许公网，回答、搜索和 MCP 默认如此 |
| `any` | No restriction, for crawling a private site that spans several hosts / 不限制，用于采集跨多个主机的内网站点 |

The program's own ports are always refused. One gap remains: a hostile DNS server can answer with a public address during the check and a private one during the request.

网页可能链接或跳转到你自己网络里的地址，`network_scope` 决定这时怎么办。程序自己的端口始终拒绝访问。还有一个没堵上的口子：恶意 DNS 可以在检查时返回公网地址、在请求时返回内网地址。

## Site rules / 网站规则

`web.seed` and `web.map` follow `robots.txt` by default. `web.collect` fetches the addresses you give it and does **not** read `robots.txt`; check that you may collect a site before you point it there. When a site answers with a block or a rate limit, the program stops for that site instead of trying another route.

`web.seed` 和 `web.map` 默认遵守 `robots.txt`。`web.collect` 按你给的地址采集，**不读取** `robots.txt`，采集前请先确认网站允许。网站拒绝访问或限流时，程序会停下来，不会换路绕过。

## Reading report and evidence ZIP / 阅读报告与证据包

Open an answer in the workbench and follow a quotation to its place in the source. From the same page you can save an evidence ZIP. It holds an offline HTML report and a manifest, and can be checked on another computer:

在工作台打开回答，可以从引文跳到原文位置，也可以导出证据包。里面是离线报告和清单，换一台电脑也能核对：

```bash
python scripts/verify-research-evidence.py evidence.zip
```

The check proves that the report and its quotations belong together and were not changed afterwards. It does not prove that the source was right.

校验只能说明报告与引文一致、之后没有被改过，不能证明来源本身正确。

See [Capabilities](CAPABILITIES.md) for current platform and media validation, and [License](../LICENSE.md) for component use and redistribution terms.

当前平台与媒体验证范围见[能力矩阵](CAPABILITIES.md)，组件使用和再分发条件见[许可](../LICENSE.md)。
