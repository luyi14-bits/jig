"""Jig — 公开 SDK API。

核心入口，5 行代码跑通整条 SOP 管道。

Usage:
    from jig import Jig
    app = Jig()
    app.run("帮我做一个登录功能")
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adapters.model_provider import DeepSeekProvider, ModelRouter
from .core.agent_factory import AgentFactory
from .core.skill_registry import SkillRegistry
from .orchestrator.dispatcher import Dispatcher
from .skill_paths import resolve_skills_dir

logger = logging.getLogger(__name__)


class Jig:
    """Jig 框架主入口。

    所有用户从这里开始。5 行示例：

        from jig import Jig
        app = Jig(skills_dir="./skills")
        result = app.run("帮我做一个登录功能")
        print(result)
    """

    def __init__(
        self,
        skills_dir: str | Path | None = None,
        api_key: Optional[str] = None,
        default_model: Optional[str] = None,
    ) -> None:
        """使用显式的技能目录和默认模型，省略时自动查找技能并按任务路由模型。"""
        self._skills_dir = resolve_skills_dir(skills_dir)

        # 加载 skills
        self._registry = SkillRegistry()
        if self._skills_dir.is_dir():
            self._registry.register_skill_dir(str(self._skills_dir))
            count = self._registry.load_all()
            logger.info("Jig 初始化: %d 个 skill 已加载", count)
        else:
            logger.warning("skills 目录不存在: %s", self._skills_dir)

        # 初始化 ModelRouter（用于 Dispatcher 的真实 LLM 调用）
        self._router = ModelRouter()
        if api_key:
            self._router.register("deepseek", DeepSeekProvider(api_key=api_key), set_default=True)
            logger.info("Jig 已配置 DeepSeek API Key")

        self._dispatcher = Dispatcher(
            registry=self._registry,
            agent_factory=AgentFactory,
            model_router=self._router if self._router.available else None,
            skill_dir=str(self._skills_dir),
            default_model=default_model,
        )

    def list_agents(self) -> List[Dict[str, Any]]:
        """列出所有可用 Agent。"""
        return [
            {"name": s.name, "description": s.description[:60], "model": s.model}
            for s in self._registry.list_all()
        ]

    def run(self, prompt: str) -> str:
        """运行 SOP 管道。

        Args:
            prompt: 用户输入需求

        Returns:
            执行结果摘要
        """
        return self._dispatcher.handle(prompt)

    async def arun(self, prompt: str) -> str:
        """在工作线程运行同一条管道，避免阻塞调用方的事件循环。"""
        return await asyncio.to_thread(self.run, prompt)

    @property
    def skill_count(self) -> int:
        return self._registry.count()
