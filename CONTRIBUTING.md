# Contributing / 参与开发

Bug reports and small fixes are welcome. For a new platform or a larger feature, please open an issue first.

欢迎反馈问题和提交小的修正。想加新平台或较大的功能，请先开 issue 说一下。

## Set up

```bash
git clone https://github.com/AresWei/Crawl_for_agent.git
cd Crawl_for_agent
python -m venv .venv && source .venv/bin/activate
pip install -e ".[test,mcp,databases,browser]" -c constraints.txt
python -m playwright install chromium firefox webkit
python -m patchright install chromium
python -m pytest
```

The whole suite takes a few minutes. It uses only fixtures and local servers: it needs no account, no key and no public website.

- Without the browsers, tests marked `browser` are skipped and the report says why. `pytest -m "not browser"` leaves them out.
- Tests marked `upstream_source`, and three modules for private tools, need files that are not published. They never run in a public clone.
- CI runs everything on Linux and Windows and does not allow browser tests to be skipped.

## Pull requests

- Add a test that fails without your change.
- Keep the evidence rules: search results and model summaries are never stored as evidence, and a job that missed something ends `partial`.
- If you tried something on a real site, say when and with what limits. If you did not, leave the [capability matrix](docs/CAPABILITIES.md) as it is.
- Files listed in `.gitattributes` with `-text` keep their exact bytes, Windows line endings included. If you change a file named in a `*source-manifest.json`, update its `target_sha256`.
- Never commit cookies, tokens, account names or collected personal data, also not in fixtures.

## Licence of contributions

This repository has no single licence (see [LICENSE.md](LICENSE.md)). Please contribute only code you wrote yourself, or name its source and licence in the pull request.

## 中文要点

- 测试只用构造样本和本机服务，不需要账号、密钥或公网。没装浏览器时，相关测试会跳过并说明原因；GitHub 上的自动测试不允许跳过。
- 修 bug 请附上能复现它的测试。在真实网站上试过的，写明日期和范围；没试过就不要改能力矩阵的状态。
- 不要提交 Cookie、令牌、账号名或采集到的个人数据。
