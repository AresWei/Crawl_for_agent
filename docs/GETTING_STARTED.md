# Getting started / 开始使用

[English README](../README.md) · [中文说明](../README.zh-CN.md) · [Usage](USAGE.md)

You need **Python 3.12 or later** and Git. **Node.js 22** is needed only for the Douyin and Zhihu signing scripts. The program keeps its library, saved sessions and token in one folder (`state/`, `runs/`, `cache/` … under the clone, or under `RESEARCH_CRAWLER_HOME`).

Where it has been run: daily use is on Windows. The test suite also runs on Linux and Windows for every change, with real browsers ([CI](https://github.com/AresWei/Crawl_for_agent/actions/workflows/ci.yml)). macOS has not been tried. On Windows, saved sessions and keys are encrypted with your Windows account (DPAPI); on Linux they are plain files only you can read, and the Chrome extension import is refused there.

## Option A: plain pip (Windows, Linux)

```bash
git clone https://github.com/AresWei/Crawl_for_agent.git
cd Crawl_for_agent
python -m venv .venv
source .venv/bin/activate              # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[mcp]"
python -m playwright install chromium  # optional, for pages that need a browser
research-crawler status
research-crawler serve
```

Open <http://127.0.0.1:8946>. The workbench is in Chinese only; the command line and the agent tools are in English, and built-in answers follow the language of your question. If a newer dependency causes trouble, add `-c constraints.txt` to the `pip install` line to get the versions the tests last passed with. On Linux, add `--with-deps` to the Playwright command if Chromium reports missing system libraries.

## Option B: project scripts (Windows)

These steps are run on a fresh Windows machine for every change, apart from the browser line. The scripts keep the Python environment, browsers and every cache inside the project folder, so nothing lands on the system drive.

```powershell
git clone https://github.com/AresWei/Crawl_for_agent.git
Set-Location Crawl_for_agent
Set-ExecutionPolicy -Scope Process Bypass     # this window only, if Windows refuses to run scripts
. .\scripts\runtime-env.ps1
py -3.12 -m venv .\runtime\venv
& .\runtime\venv\Scripts\python.exe -m pip install -e ".[mcp]"
& .\runtime\venv\Scripts\python.exe -m playwright install chromium
.\scripts\research.ps1 status
.\scripts\start-research.ps1
```

`.\scripts\research.ps1 <command>` takes the same commands as `research-crawler <command>` elsewhere in these docs.

## Check the installation

- `research-crawler status` lists what is ready to use.
- `research-crawler doctor` inspects files, dependencies and licences without changing anything. `info` lines need no action.

## Optional parts

| Part | How to add it |
|---|---|
| Database export drivers | `pip install -e ".[databases]"` |
| Patchright browser | `pip install -e ".[browser]"`, then `python -m patchright install chromium` |
| OCR and transcription (Windows) | Put `uv.exe` at `runtime/uv/uv.exe`, then run `scripts/media-model-setup.ps1`. It downloads the models. |
| Cross-language search (Windows) | Same `uv.exe`, then `scripts/semantic-setup.ps1`. It downloads PyTorch (CPU) and the models. |
| Separate signing service | `scripts/start-signing-service.ps1`, on loopback port 8950. Kuaishou keeps using its browser signer. |

## Next steps

1. Try a small collection from the [usage examples](USAGE.md).
2. Connect your agent: [Agent integration](AGENT_INTEGRATION.md).
3. For platforms, log in through the workbench (**账号与登录**). Use the [Chrome extension](../bridge-extension/README.md) only if you want to import a session you already have.

## If something goes wrong

| Message | What to do |
|---|---|
| `running scripts is disabled on this system` | Run the `Set-ExecutionPolicy -Scope Process Bypass` line above in the same window |
| `Executable doesn't exist … playwright install` | Run `python -m playwright install chromium` in the same environment |
| `The local research service is not running` (from MCP) | Start `research-crawler serve` and leave it open |
| `A private or local network address was refused` | Pages from the web may not lead the program into your home or office network. For a private address you meant to collect, see [Network scope](USAGE.md#network-scope--网络范围) |
| `A site refused access` | See [Site rules](USAGE.md#site-rules--网站规则) for how to confirm that you may use it again |
| Sites open in your browser but not here | Proxies from environment variables are not used. Save the proxy in the workbench and pass its name as `proxy_id` |

## 中文

需要 **Python 3.12 或更高版本**和 Git；只有抖音、知乎的签名脚本要用到 **Node.js 22**。资料库、已存会话和令牌都在同一个目录里（默认是仓库目录，也可以用 `RESEARCH_CRAWLER_HOME` 指定）。

日常使用是在 Windows 上；每次改动都会在 Linux 和 Windows 上用真实浏览器跑一遍测试；macOS 没有试过。在 Windows 上，已存会话和密钥用当前 Windows 账号加密；在 Linux 上只靠文件权限保护，Chrome 扩展导入会被拒绝。

**方式一，直接用 pip（Windows、Linux）**：照上面 Option A 的命令执行，然后打开 <http://127.0.0.1:8946>。新版依赖出问题时，在 `pip install` 那行加上 `-c constraints.txt`，安装测试最近一次通过时的版本。Linux 上如果 Chromium 提示缺系统库，在 Playwright 命令后面加 `--with-deps`。

**方式二，用项目脚本（Windows）**：照 Option B 执行。运行环境、浏览器和缓存都留在项目目录里，不占系统盘。如果提示"禁止运行脚本"，先在同一个窗口执行 `Set-ExecutionPolicy -Scope Process Bypass`，只对这个窗口有效。

装好后用 `research-crawler status` 看哪些能力可用，用 `research-crawler doctor` 做只读检查，标着 `info` 的行不用处理。

OCR、语音转写和跨语言检索是可选的：把 `uv.exe` 放到 `runtime/uv/uv.exe`，再运行 `scripts/media-model-setup.ps1` 或 `scripts/semantic-setup.ps1`，脚本会下载模型。要导出到数据库，装 `pip install -e ".[databases]"`；要用 Patchright 浏览器，装 `pip install -e ".[browser]"`，再运行 `python -m patchright install chromium`。

常见问题：

- 提示 `Executable doesn't exist … playwright install`：在同一个环境里运行 `python -m playwright install chromium`。
- 智能体提示服务没有运行：先启动 `research-crawler serve` 并保持窗口打开。
- 提示地址属于内网：网页里的链接不允许把程序带进你的家庭或公司网络。确实要采集内网地址，见[网络范围](USAGE.md#network-scope--网络范围)。
- 浏览器能打开、程序打不开：程序不读环境变量里的代理。在工作台保存代理，再用 `proxy_id` 指定名称。
