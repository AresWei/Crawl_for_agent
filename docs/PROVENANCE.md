# Source and publication scope / 来源与发布范围

This public source package was first prepared on 2026-11-07 from the Research Crawler project and has been updated since (see the [changelog](../CHANGELOG.md)). The public repository name is **Crawl_for_agent**; the Python package, CLI command and Skill keep the existing **research-crawler** identity. The project began with a new engineering foundation and a shared research workflow, selectively incorporating source implementations recorded below.

## Source pins

| Component | Frozen revision | Records |
|---|---|---|
| Crawl4AI | `838869bdda93f25e6d50b3f50ae9577d9b19a586` (v0.9.5) | [Freeze record](../source-freeze-crawl4ai.json), [license](../licenses/crawl4ai/LICENSE) |
| MediaCrawler | `54a3d92412f4b20c06b45f1d542b78dd92049d6d` | [Freeze record](../source-freeze-mediacrawler.json), [license](../licenses/mediacrawler/LICENSE) |

Three smaller components came in through those two projects:

| Component | Where | Licence |
|---|---|---|
| html2text 2024.2.26 (Aaron Swartz and contributors), through Crawl4AI | `src/research_crawler/web/html2text/` | [GPL-3.0](../licenses/html2text/LICENSE) |
| `douyin_sign.js` from ShilongLee/Crawler, through MediaCrawler | `src/research_crawler/platforms/` | [Non-Commercial License 1.0](../licenses/shilonglee-crawler/LICENSE) |
| `zhihu.js` from tiam-bloom/zhihuQuestionAnswer, through MediaCrawler | `src/research_crawler/platforms/zhihu/` | Learning and exchange only, by its file header; no licence file upstream |

The freeze records describe upstream acquisition, including historical archive locations. Archives and complete upstream checkouts are not bundled. Incorporated code and its source manifests are retained under `src/`. A manifest gives the hash of the upstream file, and the hash of the file here only while that file is unchanged since it was brought in; later changes are in the Git history. A test compares every hash that is given.

## Included

- Integrated Python application and required frontend/JavaScript/GraphQL assets.
- Selected runtime entry scripts, scoped Chrome extension, and a portable Skill template.
- English-first documentation, Chinese translation, capability status and six generated concept illustrations.
- Upstream licenses, attribution and source provenance.
- The `migrate_*.py` and `adaptive_migration.py` scripts that produced the incorporated files. They are kept as a record and need the full upstream trees to run.

## Deliberately excluded

Accounts, cookies, API tokens, proxy credentials, browser profiles, local databases, private collected posts/comments, task histories, raw acceptance artifacts, private audit notes, runtime executables, caches, model weights, downloaded upstream archives, and temporary diagnostics.

This publication does not rerun platform tasks or transfer the maintainer's authenticated accounts to readers. Validation statements summarize bounded prior work on a configured Windows installation. They are not a guarantee that a fresh clone has every optional worker or model installed. Account-bearing acceptance records are not bundled. The published test suite runs without them; eight tests that compare the code with the full upstream trees, and three test modules for private tools, are left out and say so in the report.

## Packaging-only difference

`intelligence/codex_model.py` resolves an explicitly supplied executable first, then `RESEARCH_CODEX_EXE`, then the system PATH, instead of a personal machine path. No feature expansion was performed for publication.

## 中文

本仓库为 2026-11-07 整理的公开源码。项目从新的工程基础和统一研究工作流起步，选择性参考并复用了本页记录的部分实现。仓库名为 Crawl_for_agent，内部包、CLI 与 Skill 名保留 research-crawler。完整上游归档只存在于开发工作区；公开仓库保留实际使用的源码、来源清单及许可声明。

账号、Cookie、密钥、代理凭据、浏览器资料、采集数据、任务历史、私人审计、运行时、模型权重、缓存与临时诊断均未发布。已有实测来自配置完成的 Windows 安装，不代表首次克隆已具备所有可选依赖。带账号的验收记录没有随仓库分发；公开的测试不依赖它们，另有八项需要完整上游源码的对照测试和三个私有工具的测试模块不运行，测试报告里会注明。发布时仅将专属 Codex 路径改为可配置/PATH 发现，不扩展功能。

