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
research-crawler collect https://example.com --max-pages 20 --max-depth 1   # also follow its links, one step deep
```

With the Windows project scripts, write `.\scripts\research.ps1` instead of `research-crawler` in every command on this page.

使用 Windows 项目脚本时，把本页命令里的 `research-crawler` 换成 `.\scripts\research.ps1`。

A file on your computer works too: `research-crawler collect notes.html`. In task parameters, write it as an address, such as `file:///C:/notes/page.html` or `file:///home/me/page.html`.

本机文件也可以直接采集：`research-crawler collect notes.html`。写在任务参数里时要用地址形式，例如 `file:///C:/notes/page.html`。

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

Every task prints its number when it ends, and the workbench lists them. With that number:

每个任务结束时会显示任务编号，工作台里也能看到。拿到编号后：

```bash
research-crawler job TASK_ID --records          # status, errors and the first 100 records
research-crawler resume TASK_ID                 # continue where it stopped; saved pages are not fetched again
research-crawler resume TASK_ID --max-items 50  # platform tasks: also raise the total record limit
research-crawler run export.records --params-file export.json
```

```json
{"source_job_id": "TASK_ID", "formats": ["csv", "excel"]}
```

The files are written under `runs/` and listed in the export task's records; the workbench offers them for download. `export.remote` writes to a database you saved first with `research-crawler export-target save --name NAME --backend postgresql` (also `mysql`, or `mongodb` with `--database DATABASE`), which asks for the connection address without showing it; its parameters are `source_job_id` and `target_name`.

文件写在 `runs/` 下面，导出任务的记录里有清单，也可以在工作台下载。`export.remote` 写入数据库：先用 `research-crawler export-target save --name 名称 --backend postgresql`（或 `mysql`；`mongodb` 还要加 `--database 库名`）保存连接地址，输入时不显示，再用 `source_job_id` 和 `target_name` 提交任务。

- Read `partial`, `auth_required`, and errors as meaningful outcomes. Keep the records already obtained.
- Resume a compatible task to reuse saved source versions and eligible reviewed answers. Raising a record limit does not remove authentication or network requirements.
- Export only the selected task's records. Optional remote database export writes to the destination you explicitly configure.
- Treat model labels and semantic ranks as derived analysis. Keep original text and media available for review.

认真处理部分完成、需要登录和错误状态，保留已取得记录。恢复可复用兼容的来源版本与已审核回答；提高数量上限不会消除账号或网络条件。导出仅针对所选任务，数据库写入必须选择已配置目标。模型标签和相似度是派生分析，应保留原始材料供回查。

## Task parameters / 任务参数

The most used parameters of each task. Names that no task knows, and common mix-ups such as `depth` for `max_depth`, are not used and are listed in the result as `ignored_parameters`. A name that belongs to a different task can still go unmentioned, so check the table when a setting seems to have no effect.

每类任务最常用的参数。所有任务都不认识的名字，以及常见的混淆（比如把 `max_depth` 写成 `depth`），不会生效，并会列在结果的 `ignored_parameters` 里。属于别的任务的参数名不一定有提示，设置没起作用时请对照下表。

| Task / 任务 | Main parameters / 主要参数 |
|---|---|
| `web.collect` | `urls`, `max_pages` (8), `max_depth` (0), `render` (`auto`, `http`, `browser`; settings such as `wait_for`, `screenshot` and `scroll_steps` always use a browser), `wait_for`, `css_selector`, `screenshot`, `scroll_steps`, `exclude_domains`, `account`, `proxy_id` |
| `web.seed`, `web.map` | One site: `url` (or `domain`), `sources` (`robots`, `sitemap`, `cc`; `web.map` also `homepage`, `feed`, …), `respect_robots` (true) |
| `web.search` | `query`, `limit`, `fetch_top` |
| `research.answer` | `query`, `question`, `limit`, `fetch_top` (3), `answer_backend` (`codex`, `api`), `api_profile`, `evidence_selection` |
| `answer.model` | `query`, `question`, `limit` (1–10), `retrieval` (`lexical`, `semantic`), `answer_backend`, `api_profile` |
| `search.local`, `search.semantic` | `query`, `limit` |
| `platform.collect` | `platform` (`xhs`, `dy`, `ks`, `bili`, `wb`, `tieba`, `zhihu`), `mode` (`search`, `detail`, `creator`), `account`, `keywords` / `ids` / `creators`, `max_posts`, `max_comments`, `max_replies`, `interval` |
| `platform.discover` | `platform`, `mode` (for example `homefeed`), `account`, `max_items` |
| `x.search` | See [Grok](GROK.md#run-an-x-search) / 见 Grok 说明 |
| `comments.analyze` | `source_job_id` of a platform task; `mode`: `rules` (no model), or `local_model` together with `answer_backend: "codex"` (an old name: it uses your Codex account); `max_comments` (100), `batch_size` (1–3), `stance_target` |
| `report.build` | `source_job_id` of a `comments.analyze` task, `title`, `formats` (`markdown`, `html`, `pdf`) |
| `export.records` | `source_job_id`, `formats` (`json`, `jsonl`, `csv`, `excel`, `sqlite`, `sqlite_native`), `max_records` |
| `export.remote` | `source_job_id`, `target_name`, `batch_size` |
| `media.download` | `source_job_id` or `urls`, `max_files` (20), `max_bytes`, `account` |
| `media.ocr`, `media.transcribe` | `files` or `source_job_id`, `language`; both need the [optional models](GETTING_STARTED.md#optional-parts) |

Every collecting task also accepts the limits `max_requests`, `max_seconds` and, where pages apply, `max_pages`. Requests to the same site run one after another, so a longer list of pages from one site takes proportionally longer.

所有采集任务都可以设 `max_requests`、`max_seconds` 和 `max_pages` 上限。同一个网站的请求是逐个发出的，所以同站页面越多，用时越长。

## Network scope / 网络范围

A page can link to, or redirect to, an address inside your own network. `network_scope` decides what happens then:

| Value / 值 | Behaviour / 行为 |
|---|---|
| `seeded` (default) | Public addresses, plus the private hosts you listed in `urls` yourself / 公网地址，以及你自己写在 `urls` 里的内网主机 |
| `public` | Public addresses only. The MCP server uses this, and so do `research.answer`, `web.search` and downloads from saved posts / 只允许公网，回答、搜索、按已存帖子下载媒体和 MCP 默认如此 |
| `any` | No restriction, for crawling a private site that spans several hosts / 不限制，用于采集跨多个主机的内网站点 |

A private host counts as listed only when you wrote it as a local name or address (`http://192.168.1.10/`, `http://localhost:3000/`, `http://wiki/`). A public name such as `wiki.example.com` that points inside your network needs `any`. The program's own ports are always refused. The address is checked before every request; for plain HTTP it is checked again on the open connection, before anything is saved. What remains open is described in [Security](../SECURITY.md#known-limits--已知限制).

网页可能链接或跳转到你自己网络里的地址，`network_scope` 决定这时怎么办。只有写成本地名字或地址（如 `http://192.168.1.10/`、`http://localhost:3000/`、`http://wiki/`）才算你指定了内网主机；像 `wiki.example.com` 这样的公开域名如果指向内网，要用 `any`。程序自己的端口始终拒绝访问。每次请求前都检查地址；普通 HTTP 请求连上以后还会再核对一次，核对通过才保存。还没有堵上的情况写在[安全说明](../SECURITY.md#known-limits--已知限制)里。

## Site rules / 网站规则

`web.seed` and `web.map` follow `robots.txt` by default. `web.collect` fetches the addresses you give it and does **not** read `robots.txt`; check that you may collect a site before you point it there. When a site answers with a refusal or a rate limit, the program stops for that site instead of trying another route, and the other sites in the task go on.

A site you named yourself then stays closed to later tasks too; one that was only reached through a link, a redirect or a search is left alone for the rest of that task. To go on with a closed site, open it in your own browser first. If you may use it, press **Resume** in the workbench and confirm, or run `research-crawler resume TASK_ID --confirm-access`. Agents cannot confirm this for you.

`web.seed` 和 `web.map` 默认遵守 `robots.txt`。`web.collect` 按你给的地址采集，**不读取** `robots.txt`，采集前请先确认网站允许。网站拒绝访问或限流时，程序会对这个网站停下来，不会换路绕过，同一任务里的其他网站照常继续。

你自己指定的网站，之后的任务也不会再访问；只是通过链接、跳转或搜索碰到的网站，只在本次任务里不再访问。要继续采集被停下的网站，请先用自己的浏览器打开看看，确认可以访问后，在工作台点"继续"并确认，或运行 `research-crawler resume 任务编号 --confirm-access`。智能体不能替你确认。

## Reading report and evidence ZIP / 阅读报告与证据包

This works for answers from `research.answer`. Open one in the workbench and follow a quotation to its place in the source. From the same page you can save an evidence ZIP. It holds an offline HTML report and a manifest, and can be checked on another computer:

适用于 `research.answer` 的回答。在工作台打开后，可以从引文跳到原文位置，也可以导出证据包。里面是离线报告和清单，换一台电脑也能核对：

```bash
python scripts/verify-research-evidence.py evidence.zip
```

The check proves that the report and its quotations belong together and were not changed afterwards. It does not prove that the source was right.

校验只能说明报告与引文一致、之后没有被改过，不能证明来源本身正确。

See [Capabilities](CAPABILITIES.md) for current platform and media validation, and [License](../LICENSE.md) for component use and redistribution terms.

当前平台与媒体验证范围见[能力矩阵](CAPABILITIES.md)，组件使用和再分发条件见[许可](../LICENSE.md)。
