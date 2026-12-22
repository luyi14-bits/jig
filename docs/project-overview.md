# Jig 项目简述

**0.7.0 · Python 3.10+ · 源码可用 · [MITNC-1.0（MIT + NO CLAUDE）](https://github.com/luyi14-bits/jig/blob/sdk/python/LICENSE)**

Jig 用 Markdown 文件定义角色，将需求分析、规格拆解、实现和验收串成四个阶段。安装包自带 11 个技能。每个步骤可以接收上一步的摘要，调用方可以在 Python 中自定义管道并处理人工审批。

## 从本地演示开始

```python
from jig import Jig

app = Jig()
print(app.skill_count)
print(app.run("帮我分析这个需求"))
```

未配置 `DEEPSEEK_API_KEY` 时，输出中的 `[Mock]` 代表本地演示。配置密钥后，请求内容会发给模型服务，并可能产生费用。

## 按用途选择入口

| 用途 | 入口 |
| --- | --- |
| 查看内置技能 | `jig --list` |
| 运行单次任务 | `jig --run "分析需求"` |
| 连续输入请求 | `jig --chat` |
| 在异步应用中运行 | `await app.arun(prompt)` |
| 启动本机 HTTP 服务 | `jig --server`，端口 8000 |
| 只需要运行与健康检查 | `jig --server-async`，端口 8001 |
| 生成本地回显基线报告 | `jig eval dataset.json --report report.md` |

参见[中文用户指南](guides/user-guide.md)、[Python API](guides/api-reference.md) 和 [ToolGuard 的检查范围](agent-firewall.md)。

当前版本的许可标识为 `LicenseRef-MITNC-1.0`。使用和再分发前请阅读许可正文，特别是第 2 节的限制。
