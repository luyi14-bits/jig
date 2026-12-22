# Jig 用户指南

适用于 0.7.0 和 Python 3.10 及以上版本。

[本版联调结果](../reports/integration-0.7.0.md) · [失败恢复与审批](recovery.md) · [模型摘要和检索](memory.md) · [工具和远程角色](protocols.md) · [并发工作流](graph.md)

## 安装和验证

在虚拟环境中执行以下命令，安装 Python SDK、命令行和两个可选的本机服务。

```bash
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git
cd jig
python -m pip install -e ".[server]"
jig --list
```

使用默认目录时，列表包含 11 个技能。只需要 SDK 和命令行时，运行 `python -m pip install -e .` 即可。

## 跑一次四阶段任务

```python
from jig import Jig

app = Jig()
print(app.run("分析用户登录需求"))
```

对于简单请求，默认管道依次执行需求分析、规格拆解、实现和验收。在已有事件循环的应用中用 `await app.arun(prompt)`，两种入口都返回文本。

如果环境和 `.env` 中都没有 `DEEPSEEK_API_KEY`，程序会生成标有 `[Mock]` 的本地演示结果。需要真实响应时，通过密钥管理工具将该环境变量注入进程，再启动应用。提供方可能按请求计费。不要提交密钥或把它写进命令历史。

## 自定义技能

默认使用安装包或源码仓库附带的技能。可用环境变量 `JIG_SKILLS_DIR` 指定其他目录。显式传入 `Jig(skills_dir="...")` 或命令行参数 `--skill-dir` 优先级更高。自定义目录取代默认目录，如需运行默认管道，请保留四个必需的技能。只运行自定义角色时参考[单节点示例](building-agents.md)。

```bash
jig --inspect Luyi14-pm-mentor
jig --run "整理需求"
jig --chat
```

输入 `exit` 退出交互模式。可用 `jig --help` 查看完整命令。

## 启动本机服务

| 命令 | 地址 | 适用场景 |
| --- | --- | --- |
| `jig --server` | `http://127.0.0.1:8000` | 执行、状态查询、流式事件和指标 |
| `jig --server-async` | `http://127.0.0.1:8001` | 仅执行与健康检查 |

在一个终端运行 `jig --server-async`，然后在另一个终端运行以下代码。

```python
import httpx

url = "http://127.0.0.1:8001"
print(httpx.get(f"{url}/health").json())
response = httpx.post(f"{url}/execute", json={"prompt": "整理需求"}, timeout=120)
response.raise_for_status()
print(response.json()["result"])
```

轻量服务通过 `POST /execute` 接收一个非空的 `prompt`，最长 102400 个字符。请求中传入 `skill_dir` 会返回 HTTP 422。技能目录由服务端通过环境变量或启动参数设置。两种服务的返回格式不同，详见各自的 `/docs`。

## 许可

本项目当前版本以 [MITNC-1.0（MIT + NO CLAUDE）](https://github.com/luyi14-bits/jig/blob/sdk/python/LICENSE) 提供源码，许可标识为 `LicenseRef-MITNC-1.0`。
