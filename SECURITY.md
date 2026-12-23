# Security / 安全说明

## Reporting a problem / 反馈问题

Please do not put exploit details, cookies or tokens in a public issue. If the repository's **Security** tab offers **Report a vulnerability**, use it. If it does not, open an issue that says only that you have a security report, without details, and the maintainer will arrange a private way to send it.

请不要在公开 issue 里写漏洞细节、Cookie 或令牌。仓库的 **Security** 页面如果有 **Report a vulnerability**，请用它提交；没有的话，开一个只说明"有安全问题要反馈"的 issue，不写细节，维护者会另约私下的渠道。

Only the latest `main` is maintained. / 只维护最新的 `main`。

## What the program protects / 程序做了哪些保护

- The service listens only on `127.0.0.1`, checks the `Host` and origin of every request, and requires a token for the API.
- Web pages cannot lead the collector into a private network by default ([network scope](docs/USAGE.md#network-scope--网络范围)).
- Saved sessions and API keys are encrypted with the Windows account (DPAPI). On other systems they are files that only you can read. They are not written to jobs, logs, exports or MCP answers.
- MCP hosts cannot read local files or, by default, private addresses.

## Known limits / 已知限制

- **One user per computer.** The workbench page at `/` contains the API token, so any other user or program on the same computer that can open `127.0.0.1:8946` can use the service. Do not run it on a shared machine, and do not put it behind a reverse proxy or tunnel.
- **DNS that changes its answer.** The private-network check looks a name up before the request, and the connection looks it up again. A hostile DNS server can use the gap.
- **Collected text is untrusted.** A page can contain instructions aimed at your agent. The tools mark it as source material, but the agent's own rules decide what happens.
- **Your accounts are at stake.** Collecting with your own platform account can get it limited or banned by that platform.

**一台电脑只给一个人用**：工作台页面里带有接口令牌，同一台电脑上能打开 `127.0.0.1:8946` 的其他用户或程序都能使用这个服务，所以不要装在共用电脑上，也不要用反向代理或隧道把它放出去。**采到的文字不可信**：网页里可能藏着写给智能体的指令。**账号有风险**：用自己的平台账号采集，可能被平台限流或封号。
