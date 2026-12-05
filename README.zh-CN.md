# Crawl_for_agent

**从网页与平台内容，到有据可查的回答。**

[English](README.md) · [简体中文](README.zh-CN.md) · [环境准备](docs/GETTING_STARTED.md) · [架构](docs/ARCHITECTURE.md)

![Crawl_for_agent](docs/assets/hero.png)

Crawl_for_agent 是一个自主构建、面向智能体的研究程序。初版用**两天一夜**从零搭建项目工程与统一架构，贯通来源采集、会话管理、证据保存和研究回答。

网页、平台内容、搜索与分析共用一套任务系统。可以通过智能体、本机工作台或命令行使用；采集的资料会留下来，继续服务下一个问题。

## 核心能力

| 能力 | 可以做什么 |
|---|---|
| 网页采集 | 通过 HTTP 或浏览器保存 HTML、Markdown，提取结构化字段，在预算内探索网站并保存截图 |
| 平台研究 | 接入小红书、抖音、快手、B站、微博、贴吧、知乎适配器，按各平台支持范围采集搜索、详情、创作者内容和评论 |
| 搜索与回答 | 联网发现来源，检索已采集资料，可选跨语言语义检索，使用关联原文的引用回答 |
| 会话与签名 | 选择已保存账号，正常登录或导入所选站点会话，将账号与已有代理配对，按支持范围选择本地或独立服务签名 |
| 媒体与分析 | 下载媒体，按需使用 OCR、转写、视觉理解，并分析已采集评论 |
| 研究输出 | 保存版本化记录、恢复任务、生成报告，导出到文件或已配置数据库 |

![平台研究](docs/assets/platform-research.png)

## 一条连贯的研究流程

**发现 → 采集 → 阅读 → 回答 → 复用**

搜索找到候选来源，采集保存真实材料及来源信息。回答从记录中选择原文引用，再逐条检查结论是否获得支持。留下的研究资料库可以继续检索、导出或用于后续任务。

![证据流程](docs/assets/evidence-flow.png)

任务共用预算、断点和资源管理。来源暂时不可用或任务达到上限时，程序保留已取得的材料与已审核结论，并说明实际覆盖范围。

## 接入 Grok

Grok 的 X Search 能搜到普通网页搜索覆盖不到的内容：X 上的帖子、用户和讨论串。`x.search` 用它找到帖子，再保存帖子原文，让 X 上的讨论和网页、小红书、抖音、微博内容进入同一个证据库。xAI 配置也可以用来生成带引用的回答；Grok Build 插件（MCP 服务、研究 Skill、`/pulse` 命令）把这些能力带进 Grok Build CLI，同一个 MCP 服务也能在 Claude Code 和 Codex 中使用。

![X、网页与中文平台的统一证据链](docs/assets/grok-x-research.png)

```bash
grok plugin marketplace add https://github.com/AresWei/Crawl_for_agent
grok plugin install crawl-for-agent --trust
```

配置、费用与验证范围见 [Grok 集成说明](docs/GROK.md#中文说明)。

## 面向 Agent Harness

用户可以通过 [Skill 模板](skill/research-crawler/SKILL.md)、CLI 或本机 HTTP API 接入智能体工具。智能体负责组织研究，程序负责采集、保存和返回证据。**Codex 已有本机 Windows 环境的真实使用样本；Claude Code 等 Agent Harness 可按这些接口进行接入，其端到端配置尚未验收。**

![智能体接入](docs/assets/agent-harness.png)

用户自主选择研究回答方式。在智能体对话中，模型访问遵循用户在该工具中的配置。程序内的 `codex` 后端通过 Codex CLI 使用 ChatGPT 账号登录及其可用额度；`api` 后端使用用户另行配置的 API 密钥和接口，按提供方规则计量，不使用 ChatGPT 或 Claude 的订阅登录。程序尚无内置的 Claude 订阅账号后端。

新建 `research.answer` 和 `answer.model` 任务默认使用 Codex；用户明确选择 API 后才使用已保存配置，不自动切换。OpenAI 兼容、Anthropic 与 xAI API 实现已通过本机模拟验证，尚未验收真实提供方调用。接入方式与配置步骤见 [Agent 接入指南](docs/AGENT_INTEGRATION.md)和[模型 API 指南](docs/MODEL_API.md)。

## 用自然语言提出任务

> 找到这项行为的官方文档，保存相关网页，再用原文引用解释它。

> 采集选定创作者近期的帖子和评论，总结反复出现的问题，并把每项发现关联到原始内容。

> 只使用我已经采集的资料，比较不同解释，指出哪些地方证据还不充分。

任务参数与示例见[使用说明](docs/USAGE.md)。

## 环境准备

按照[环境准备指南](docs/GETTING_STARTED.md)配置 Windows、Python 依赖、Node.js，以及任务需要的浏览器组件。模型辅助任务由用户选择智能体工具或程序内回答方式；本地模型按需要启用的可选功能准备。

在已配置的项目目录运行：

```powershell
.\scripts\research.ps1 status
.\scripts\start-research.ps1
```

在 `http://127.0.0.1:8946` 打开工作台。

## 能力状态

[能力矩阵](docs/CAPABILITIES.md)分别列出已实现功能、本地验证与真实平台样本，包括小红书授权采集流程、采集与回答验证，以及各平台剩余工作。

共享任务系统和证据流程见[架构说明](docs/ARCHITECTURE.md)。

## 许可证

[License](LICENSE.md)
