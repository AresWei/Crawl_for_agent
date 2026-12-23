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
- **Redirects in the browser.** Plain HTTP requests are checked at every step. A browser follows a redirect by itself, so a hostile page can still make it send one request to an address in your network before the program sees it. The answer is refused and not saved. It also looks names up by itself, so a hostile DNS server that changes its answer between the program's check and the browser's request is not caught there.
- **DNS that changes its answer.** For plain HTTP the address is checked again on the open connection. One request may already have been sent by then; its answer is dropped.
- **Proxies and fake-ip DNS.** Behind a proxy, or with proxy software that answers DNS with its own `198.18.x.x` addresses, the program cannot see where a public name really leads. The proxy decides.
- **The library is readable to connected agents.** An MCP host cannot fetch local files or private addresses, but it can search and read everything already in the library, including files and intranet pages you collected yourself.
- **Collected text is untrusted.** A page can contain instructions aimed at your agent. The tools mark it as source material, but the agent's own rules decide what happens.
- **Your accounts are at stake.** Collecting with your own platform account can get it limited or banned by that platform.

**一台电脑只给一个人用**：工作台页面里带有接口令牌，同一台电脑上能打开 `127.0.0.1:8946` 的其他用户或程序都能使用这个服务，所以不要装在共用电脑上，也不要用反向代理或隧道把它放出去。**浏览器里的跳转**：普通请求每一步都会检查；浏览器会自己跟随跳转，恶意网页仍可能让它先向你内网的某个地址发出一次请求，返回的内容会被拒绝，不会保存；浏览器还会自己解析域名，恶意 DNS 在检查之后换答案，这里拦不住。**会换答案的 DNS**：普通 HTTP 请求连上以后会再核对地址，这时可能已经发出一次请求，但返回的内容会丢弃。**代理和 fake-ip**：走代理，或者代理软件用 `198.18.x.x` 回答域名时，程序看不到真实地址，由代理决定去哪里。**接入的智能体能读整个资料库**：它不能抓本机文件和内网地址，但能搜索、读取已经存进资料库的一切，包括你自己采集过的本机文件和内网页面。**采到的文字不可信**：网页里可能藏着写给智能体的指令。**账号有风险**：用自己的平台账号采集，可能被平台限流或封号。
