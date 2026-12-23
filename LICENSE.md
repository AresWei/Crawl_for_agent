# License and component notices / 许可与组件声明

Component licenses apply to the corresponding code in this repository. Full license texts and required notices are linked below.

- **Crawl4AI-derived code:** the full upstream [license](licenses/crawl4ai/LICENSE), including its Apache License 2.0 text and additional attribution requirement, is retained with its [notice](licenses/crawl4ai/NOTICE.md).
- **MediaCrawler-derived code:** the full bilingual [NON-COMMERCIAL LEARNING LICENSE 1.1](licenses/mediacrawler/LICENSE) and [notice](licenses/mediacrawler/NOTICE.md) are retained. Its learning/research, non-commercial and non-disruption conditions remain applicable.
- **html2text** (`src/research_crawler/web/html2text/`, version 2024.2.26, vendored through Crawl4AI): Copyright (C) 2004-2008 Aaron Swartz and html2text contributors, [GNU GPL version 3](licenses/html2text/LICENSE).
- **Douyin signing script** (`src/research_crawler/platforms/douyin_sign.js`, from [ShilongLee/Crawler](https://github.com/ShilongLee/Crawler) through MediaCrawler): Copyright (c) 2024 lishilong0101@gmail.com, [Non-Commercial License 1.0](licenses/shilonglee-crawler/LICENSE).
- **Zhihu signing script** (`src/research_crawler/platforms/zhihu/zhihu.js`, from [tiam-bloom/zhihuQuestionAnswer](https://github.com/tiam-bloom/zhihuQuestionAnswer) through MediaCrawler): the file header allows learning and exchange only and forbids commercial use. No separate licence file was found upstream.
- Existing per-file copyright notices, source manifests and third-party terms remain in force. This notice does not replace them or grant additional rights over upstream work.
- **Open question.** GPL-3.0 does not allow extra restrictions, while MediaCrawler and the two signing scripts forbid commercial use. Until html2text is replaced or the parts are separated, do not redistribute a combined build on the assumption that every licence is satisfied at once. This is a description of the situation, not legal advice.
- This notice does not assign a new blanket license to original integration code, documentation or generated artwork. No unrestricted commercial-use permission is claimed.

The independently developed project architecture, integration, documentation and publication packaging are maintained by AresWei.

本仓库包含适用不同条款的上游代码，**不能将整仓视为统一的 MIT 或 Apache 项目**。Crawl4AI 的完整许可及额外署名要求、MediaCrawler 的完整非商业学习许可证，以及逐文件声明均予保留。`web/html2text/` 是 GPL-3.0 的 html2text；抖音、知乎的签名脚本分别来自 ShilongLee/Crawler（非商业使用许可证 1.0）和 tiam-bloom/zhihuQuestionAnswer（文件头写明仅供学习交流，上游没有单独的许可证文件）。GPL-3.0 不允许附加限制，与上述非商业条款存在冲突，这个问题尚未解决，再分发前请自行评估。

本声明不替换上游条款、不增加上游授权，也不对原创集成代码、文档及生成配图另行授予整仓统一许可或无限制商用许可。

See [NOTICE.md](NOTICE.md) and [publication provenance](docs/PROVENANCE.md).

