# Crawl_for_agent

**从网页与平台内容，到有据可查的回答。**

[English](README.md) · [简体中文](README.zh-CN.md) · [开始使用](docs/GETTING_STARTED.md) · [使用说明](docs/USAGE.md) · [架构](docs/ARCHITECTURE.md) · [Grok](docs/GROK.md#中文说明)

![Crawl_for_agent](docs/assets/hero.png)

Crawl_for_agent 是给 AI 智能体用的本机研究工具。它把网页、中文平台和 X 上的帖子、本机文件收进你电脑上的同一个资料库；智能体可以搜这个资料库、据此回答，并指出每个结论出自哪一段原文。

程序只在你自己的电脑上运行，只监听 `127.0.0.1`。可以通过 MCP、命令行、本机 HTTP 接口或浏览器工作台使用。

> **先看许可。** 仓库里有来自 [Crawl4AI](https://github.com/unclecode/crawl4ai)（Apache-2.0，要求署名）和 [MediaCrawler](https://github.com/NanmiCoder/MediaCrawler)（**非商业学习许可证**）的代码，还有 html2text（GPL-3.0）。平台采集部分只能用于学习和研究，整个仓库没有统一的商用许可。详见 [LICENSE.md](LICENSE.md)。

## 快速开始

需要 Python 3.12 或更高版本。

```bash
git clone https://github.com/AresWei/Crawl_for_agent.git
cd Crawl_for_agent
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell：.venv\Scripts\Activate.ps1
pip install -e ".[mcp]"
python -m playwright install chromium   # 可选：只有需要浏览器的页面才用得到

research-crawler collect https://example.com --max-pages 1
research-crawler serve                  # 工作台：http://127.0.0.1:8946
```

Windows 上也可以用仓库里的脚本，运行环境、缓存和浏览器都会留在项目目录里。两种方式都写在[开始使用](docs/GETTING_STARTED.md)。

想让智能体调用，就保持 `research-crawler serve` 运行，再把 MCP 服务加进去，例如 Claude Code：

```bash
claude mcp add crawl-for-agent -- /path/to/Crawl_for_agent/.venv/bin/research-crawler-mcp
```

其他工具的配置和可用的工具清单见[智能体接入](docs/AGENT_INTEGRATION.md)。

## 能做什么

| 能力 | 可以做什么 |
|---|---|
| 网页采集 | 用 HTTP 或浏览器把网页存成 HTML 和 Markdown，提取字段，在预算内探索网站，截图，读取 PDF、纯文本和本机 HTML 文件 |
| 平台采集 | 小红书、抖音、快手、B站、微博、贴吧、知乎的搜索、详情、创作者内容和评论，使用你自己登录的账号 |
| X（通过 Grok） | 用 Grok 的 X Search 找帖子，保存每条帖子的公开原文作为证据；Grok 自己的概览单独存放，不当作引用 |
| 搜索与回答 | 搜索公网或已存资料，可选跨语言检索；回答里的每个结论都要对得上一段引文 |
| 阅读与证据 | 从引文跳回原文位置，导出可离线核对的报告和证据包 |
| 评论与媒体 | 给已采集的评论分类并出报告，下载媒体，在本机做 OCR 和语音转写 |
| 导出 | JSON、JSONL、CSV、Excel、SQLite，或你自己的 MySQL、PostgreSQL、MongoDB |

哪些在真实网站上试过、哪些只用构造样本测过，[能力矩阵](docs/CAPABILITIES.md)里逐条写明。简单说：小红书、B站、贴吧有真实样本；抖音、快手、微博、知乎还差登录后的真实采集；xAI、OpenAI 兼容接口和 Anthropic 的真实调用还没做过。

![平台研究](docs/assets/platform-research.png)

## 一个回答是怎么来的

**发现 → 采集 → 阅读 → 回答 → 复用**

搜索结果只是线索。程序会打开网页，把正文连同地址、时间和内容哈希存下来，再写出必须引用这些原文的回答。随后逐条核对，引文撑不住的结论会被去掉。网页打不开或预算用完时，任务以 `partial` 结束并说明缺了什么，之后可以接着跑，已经存下的不会重新抓。

![证据流程](docs/assets/evidence-flow.png)

也可以不用内置的回答步骤：让智能体通过工具采集和检索，再由它自己根据存下的原文来写。

## 接入 Grok

X 上的大部分帖子，普通网页搜索搜不到。`x.search` 用 Grok 的 X Search 找到它们，再把公开原文和网页、中文平台的帖子存在一起。Grok Build 插件包含 MCP 服务、研究 Skill 和 `/pulse` 命令，后者用来对比 X 和中文平台上的讨论。

![X、网页与中文平台的统一证据链](docs/assets/grok-x-research.png)

```bash
grok plugin marketplace add https://github.com/AresWei/Crawl_for_agent
grok plugin install crawl-for-agent --trust
```

配置、费用和还没验证的部分见 [Grok 集成说明](docs/GROK.md#中文说明)。

## 由谁来写回答

| 方式 | 怎么计费 | 目前情况 |
|---|---|---|
| 你的智能体，在它自己的对话里写 | 用它自己的套餐或 API | 已用标准 MCP 客户端测试，还没有在各个智能体工具里逐一验收 |
| `codex` 后端（内置回答的默认方式） | 用 ChatGPT 账号登录的 Codex CLI | 在 Windows 上有真实样本 |
| `api` 后端 | 你自己的 OpenAI 兼容、Anthropic 或 xAI 密钥 | 只用模拟接口测试过 |

程序不会自作主张从账号切换到付费 API。配置见[模型 API 指南](docs/MODEL_API.md)。

## 可以这样问

> 找到这项行为的官方文档，保存相关网页，再用原文引用解释它。

> 采集这个创作者近期的帖子和评论，大家反复在问什么？每一条都附上原帖。

> 只用我已经采集的资料：各个来源在哪里说法不一，还缺什么？

## 项目信息

- [更新记录](CHANGELOG.md) · [参与开发](CONTRIBUTING.md) · [安全说明](SECURITY.md) · [代码来源](docs/PROVENANCE.md)
- 文中插画是[生成的概念图](docs/ARTWORK.md)，不是产品截图。

## 许可证

仓库包含多种许可，其中有非商业条款。使用或再分发前请先读 [LICENSE.md](LICENSE.md) 和 [NOTICE.md](NOTICE.md)。
