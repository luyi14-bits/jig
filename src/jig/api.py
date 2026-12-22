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
from typing import Any, Dict, List, Optional, Mapping, Iterable, Callable

from .adapters.model_provider import BaseModelProvider, DeepSeekProvider, ModelRouter
from .adapters.external_agent import ExternalAgentAdapter
from .core.config_manager import ConfigManager
from .core.skill_def import SOPNode, HandoverPackage
from .orchestrator.graph_engine import GraphOrchestrator
from .orchestrator.memory import MemoryManager
from .orchestrator.circuit_breaker import DriftDetector
from .orchestrator.sop_runner import SOPRunner
from .core.agent_factory import AgentFactory
from .core.skill_registry import SkillRegistry
from .orchestrator.dispatcher import Dispatcher, DispatchResult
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
        *,
        provider: BaseModelProvider | None = None,
        config: ConfigManager | None = None,
        cache_responses: bool = False,
        recovery: bool | Mapping[str, str] = False,
        approval_steps: Iterable[str] = (),
        memory: MemoryManager | None = None,
        drift: DriftDetector | None = None,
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

        if api_key is not None and provider is not None:
            raise ValueError("Pass an API key or a provider, not both")
        if api_key:
            provider = DeepSeekProvider(api_key=api_key)
        self._config = config
        self._dispatcher = Dispatcher(
            registry=self._registry, agent_factory=AgentFactory, provider=provider,
            skill_dir=str(self._skills_dir), default_model=default_model, config=config,
            cache_responses=cache_responses, offline=api_key == "",
            recovery=recovery, approval_steps=approval_steps, memory=memory, drift=drift,
        )

    def list_agents(self) -> List[Dict[str, Any]]:
        roles = []
        for skill in self._registry.list_all():
            resolved = AgentFactory.resolve_config(skill, config=self._config)
            roles.append({"name": skill.name, "display_name": resolved.display_name,
                          "description": skill.description[:60],
                          "model": resolved.model_override or resolved.model_grade})
        return roles

    def run_result(self, prompt: str, *, include_repo: bool = True) -> DispatchResult:
        """Return a status, answer and execution ID without parsing display strings."""
        return self._dispatcher.dispatch(prompt, include_repo=include_repo)

    def run_stream(self, prompt: str, *, include_repo: bool = True):
        """Yield SSE frames for the same default workflow as run_result."""
        yield from self._dispatcher.handle_stream(prompt, include_repo=include_repo)

    def create_runner(self, **options) -> SOPRunner:
        """Build a runner sharing this application's providers and skill policy."""
        return self._dispatcher.create_runner(**options)

    def graph(self, *, max_concurrency: int = 1, enable_timeouts: bool = False) -> GraphOrchestrator:
        """Use explicit graph topology independently of a prompt's punctuation."""
        if max_concurrency == 1 and not enable_timeouts:
            return GraphOrchestrator(runner=self.create_runner())
        return GraphOrchestrator(runner_factory=self.create_runner, max_concurrency=max_concurrency,
                                 enable_timeouts=enable_timeouts)

    def run_skill(self, name: str, prompt: str, *, session_id: str | None = None) -> HandoverPackage:
        """Execute an explicitly selected skill's declared plan, including approval gates."""
        skill = self._registry.get(name)
        if skill is None:
            raise KeyError(name)
        if not prompt.strip():
            raise ValueError("A non-empty prompt is required")
        plan = skill.sop_definition or SOPNode(name=name, skill_ref=name)
        return self.create_runner().run(plan, {"user_request": prompt}, session_id=session_id)

    def pending(self) -> dict[str, str]:
        """List pending steps in the current local memory scope."""
        return self.create_runner().hitl_status()

    def decide(self, session_id: str, *, approve: bool, answer: str | None = None) -> DispatchResult:
        """Resume the stored plan with a single-use decision or a human replacement answer."""
        return self._dispatcher.decide(session_id, approve=approve, answer=answer)

    def bind_tool(self, skill: str, name: str, handler: Callable, *, parameters: dict,
                  description: str = "") -> None:
        """Make a trusted host function available to one role's model requests."""
        if not self._registry.get(skill):
            raise KeyError(skill)
        self._dispatcher.tools.bind(skill, name, handler, parameters, description)

    def bind_mcp_tool(self, skill: str, name: str, endpoint: str, *, token: str | None = None) -> None:
        """Discover the named MCP tool at a trusted endpoint, then pin it to one role."""
        from .adapters.protocol_http import MCPHTTPClient

        with MCPHTTPClient(endpoint, token=token) as remote:
            remote.initialize()
            spec = next((item for item in remote.list_tools() if item["name"] == name), None)
        if not spec:
            raise KeyError(name)

        def invoke(**arguments):
            with MCPHTTPClient(endpoint, token=token) as client:
                client.initialize()
                response = client.call_tool(name, arguments)
                if response.get("isError"):
                    raise RuntimeError("MCP tool returned an error")
                return response.get("structuredContent") or response.get("content")

        self.bind_tool(skill, name, invoke, parameters=spec["inputSchema"],
                       description=spec.get("description", ""))

    def register_peer(self, name: str, base_url: str, *, skill: str | None = None,
                      token: str | None = None) -> None:
        """Bind a remote A2A agent for explicit run_external calls."""
        from .adapters.external_agent import A2AHTTPAdapter
        self.register_adapter(name, A2AHTTPAdapter(base_url, skill=skill, token=token))

    def bind_peer(self, skill: str, name: str) -> None:
        """Route one specific role to a registered peer, including its normal handoff."""
        from functools import partial
        if not self._registry.get(skill):
            raise KeyError(skill)
        self._dispatcher.peer_routes[skill] = partial(self.run_external, name)

    def cache_report(self) -> dict:
        """Report local request counts and exact response hits for this instance."""
        return self._dispatcher.gateway.cache_report()

    def register_adapter(self, name: str, adapter: ExternalAgentAdapter) -> None:
        self._dispatcher.external.register_adapter(name, adapter)

    def run_external(self, name: str, prompt: str) -> str:
        """Contact only an explicitly registered synchronous adapter."""
        return self._dispatcher.external.route(name, prompt)

    def call_tool(self, skill: str, name: str, handlers: dict, **arguments) -> Any:
        """Run a host-provided tool under both local restrictions and role policy."""
        from .adapters.mcp_client import MCPClient
        definition = self._registry.get(skill)
        if definition is None:
            raise KeyError(skill)
        policy = AgentFactory.resolve_config(definition, config=self._config)
        if not policy.permits_tool(name):
            raise PermissionError("Tool denied by local configuration")
        return MCPClient(handlers, agent_role=skill).call(name, **arguments)

    @property
    def memory(self):
        return self._dispatcher.memory

    def close(self) -> None:
        self._dispatcher.external.close()

    def read_image(self, path: str | Path, *, provider: BaseModelProvider,
                   prompt: str = "请详细描述这张图片的内容") -> str:
        """Send a local image only to a caller-selected vision provider."""
        from .contrib.image_reader import ImageReader
        router = ModelRouter()
        router.register("vision", provider)
        return ImageReader(router=router, provider="vision").describe_file(path, prompt)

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
