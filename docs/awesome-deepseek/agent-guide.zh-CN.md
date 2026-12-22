# 在 Jig 中使用 DeepSeek

[English](agent-guide.md) · [中文用户指南](../guides/user-guide.md)

先在没有提供方密钥的环境中安装 SDK，检查内置角色并运行本地演示。

```bash
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git
cd jig
python -m pip install -e .
jig --list
jig --run "分析预约流程"
```

看到 `[Mock]` 表示运行了本地演示。要使用真实模型，在启动前通过进程环境变量或未纳入版本控制的本地 `.env` 配置 `DEEPSEEK_API_KEY`。真实请求会把上下文发给模型提供方，并可能收费。

## 选择模型

```python
from jig import Jig

app = Jig(default_model="flash")
print(app.run("分析预约流程"))
```

可用 `"pro"` 指定 Pro 模型。省略 `default_model` 时由任务路由选择模型。可在启动前配置 `FLASH_MODEL`、`PRO_MODEL` 和 `DEEPSEEK_BASE_URL`。密钥会发送到配置的 API 地址，请仅使用可信地址。

## 检查提示词前缀

```python
from jig.adapters.cache_engine import CacheEngine

engine = CacheEngine()
engine.assemble_prefix(base_prompt="审查需求", language="中文")
print(engine.stats.total_requests)
```

本地统计反映 Jig 处理提示词前缀的情况。实际缓存优惠和计费应以提供方的用量记录为准。
