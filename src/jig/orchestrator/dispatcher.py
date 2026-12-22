"""Dispatcher — 群聊入口/需求路由系统组件。

接收用户自然语言，启动真实 SOP 管道。
每个 Agent 真实调用 LLM，失败从 Checkpoint 恢复，
支持 retry + escalate。
"""

from __future__ import annotations

import logging
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ..adapters.model_provider import BaseModelProvider, DeepSeekProvider
from ..core.skill_def import SOPNode
from ..skill_paths import resolve_skills_dir
from .intent_router import classify_query, hyde_rewrite
from .graph_engine import GraphOrchestrator, GraphNode, GraphEdge, GraphRuntimeError
from ..adapters.external_agent import MetaHarness
from ..core.agent_factory import AgentFactory

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DispatchResult:
    status: str
    summary: str


class Dispatcher:
    """群聊入口 Dispatcher。

    接收用户输入，启动完整的 SOP 管道（PM → Spec → Coding → Acceptance），
    使用 SOPRunner 确保 Checkpoint 保存、失败恢复、重试和 escalate。
    """

    def __init__(self, registry=None, agent_factory=None, model_router=None, provider=None,
                 skill_dir: str | None = None, default_model: str | None = None):
        """群聊入口 Dispatcher。

        支持两种构造方式：
        1. 显式传入 registry + agent_factory（框架内使用）
        2. 仅传 skill_dir（CLI 便捷模式，自动构建）
        """
        self._skill_dir = resolve_skills_dir(skill_dir)
        self._default_model = default_model
        if registry is None:
            from ..core.skill_registry import SkillRegistry
            registry = SkillRegistry()
            registry.register_skill_dir(self._skill_dir)
            registry.load_all()
        self._registry = registry
        self._agent_factory = agent_factory or AgentFactory
        self._router = model_router
        self._provider = provider
        self._meta_harness = MetaHarness(registry=self._registry)
        # 接线 ConversationCompressor — 长上下文压缩
        from ..adapters.conversation_compressor import ConversationCompressor
        self._compressor = ConversationCompressor(mode="hybrid", max_history_tokens=8000)
        # 接线 EmbeddingIndex — 意图语义检索（用已加载 skills 建索引）
        from ..adapters.embedding_index import EmbeddingIndex
        self._embedding = EmbeddingIndex()
        try:
            skills = self._registry.list_all()
            if skills:
                self._embedding.add_skills(skills)
        except Exception:
            pass
        # 接线 RepoMapBuilder — 代码库上下文增强
        from ..adapters.repo_map import RepoMapBuilder
        self._repo_map = RepoMapBuilder()

    def handle(self, user_message: str) -> str:
        """处理用户输入：启动完整 SOP 管道，返回执行结果。"""

        return self.dispatch(user_message).summary

    def dispatch(self, user_message: str, *, include_repo: bool = True, context: dict | None = None) -> DispatchResult:
        """Return machine-readable status separately from the human summary."""
        # 输入校验
        if not user_message or not user_message.strip():
            return DispatchResult("failed", "错误: 输入为空")
        if len(user_message) > 102400:
            return DispatchResult("failed", "错误: 输入超过最大长度(100KB)")

        if context:
            user_message += "\n\n[请求上下文]\n" + json.dumps(context, ensure_ascii=False)
        # 长上下文压缩 — 超过阈值时压缩输入
        if len(user_message) > 4000:
            compressed = self._compressor.compress(
                [{"role": "user", "content": user_message}]
            )
            if compressed:
                new_len = len(compressed[0].get("content", ""))
                if new_len < len(user_message):
                    logger.info("输入压缩: %d → %d 字符", len(user_message), new_len)
                    user_message = compressed[0]["content"]

        # 意图分类 — 短查询/长难句使用不同策略
        query_type = classify_query(user_message)
        if query_type in ("complex", "multi_turn"):
            user_message = hyde_rewrite(user_message)

        # MetaHarness — 外部 Agent 请求路由
        if query_type == "external":
            return DispatchResult("completed", self._meta_harness.route("claude", user_message))

        # GraphOrchestrator — 复杂查询使用图模式
        graph_mode = query_type == "complex"
        if graph_mode:
            provider = self._get_provider()
            runner = self._create_runner(provider)
            g = GraphOrchestrator(runner=runner)
            for nick, skill in [("pm","Luyi14-pm-mentor"),("spec","Luyi14-spec-pipeline"),
                                 ("coding","Luyi14-coding-ethics"),("accept","Luyi14-acceptance-testing")]:
                g.add_node(GraphNode(name=nick, skill_ref=skill))
            for a, b in [("pm","spec"),("spec","coding"),("coding","accept")]:
                g.add_edge(GraphEdge(a, b))
            ctx = {"user_request": user_message, "skills_dir": str(self._skill_dir)}
            try:
                result = g.run("pm", ctx)
            except GraphRuntimeError as exc:
                return DispatchResult("failed", f"❌ Graph 管道执行失败: {exc}")
            if result.get("_mock"):
                return DispatchResult("mock", result["accept"])
            return DispatchResult("completed", f"✅ Graph 管道完成\n\n{result['accept']}")

        provider = self._get_provider()
        runner = self._create_runner(provider)

        # 构建最小 SOP 树：PM → Spec → Coding → Acceptance
        sop = SOPNode(
            name="minimal-closed-loop",
            description="最小闭环：PM 分析需求 → Spec 拆任务 → Coding 实现 → Acceptance 验收",
            mode="sequential",
            sub_steps=[
                SOPNode(name="pm-analysis", description="需求分析", skill_ref="Luyi14-pm-mentor"),
                SOPNode(name="spec-breakdown", description="Spec 拆解", skill_ref="Luyi14-spec-pipeline"),
                SOPNode(name="coding", description="编码实现", skill_ref="Luyi14-coding-ethics"),
                SOPNode(name="acceptance", description="验收确认", skill_ref="Luyi14-acceptance-testing"),
            ],
        )

        context = {
            "user_request": user_message,
            "skills_dir": str(self._skill_dir),
        }

        # 语义检索增强 — 注入最相关的 skill 作为上下文提示
        try:
            related = self._embedding.search(user_message, top_k=3)
            if related:
                context["related_skills"] = [r["name"] for r in related]
                logger.info("语义检索命中相关 skill: %s", context["related_skills"])
        except Exception:
            pass

        # 代码相关查询 — 附加 Repo Map 上下文
        code_keywords = ("代码", "实现", "重构", "函数", "bug", "修复", "优化", "refactor", "implement")
        if include_repo and provider is not None and any(k in user_message.lower() for k in code_keywords):
            repo_map = self._repo_map.build(Path.cwd(), token_budget=1024)
            if repo_map and not repo_map.startswith("[Repo Map] 目录不存在"):
                context["repo_map"] = repo_map[:1500]
                logger.info("已附加 Repo Map 上下文 (%d 字符)", len(repo_map[:1500]))

        result = runner.run(sop, context)

        if "PIPELINE_COMPLETED" not in result.decisions:
            return DispatchResult("failed", f"❌ SOP 执行失败: {result.summary}")
        if result.artifacts.get("mock"):
            return DispatchResult("mock", result.artifacts["output"])
        return DispatchResult("completed", f"✅ {result.summary}\n\n{result.artifacts['output']}")

    def handle_stream(self, user_message: str, *, context: dict | None = None):
        """流式处理 — 逐步产出 SSE 事件。"""
        if context:
            user_message += "\n\n[请求上下文]\n" + json.dumps(context, ensure_ascii=False)
        provider = self._get_provider()
        runner = self._create_runner(provider)
        sop = SOPNode(name="stream", mode="sequential", sub_steps=[
            SOPNode(name="pm", skill_ref="Luyi14-pm-mentor"),
            SOPNode(name="spec", skill_ref="Luyi14-spec-pipeline"),
            SOPNode(name="coding", skill_ref="Luyi14-coding-ethics"),
            SOPNode(name="accept", skill_ref="Luyi14-acceptance-testing"),
        ])
        ctx = {"user_request": user_message, "skills_dir": str(self._skill_dir)}
        yield from runner.run_stream(sop, ctx)

    def _get_provider(self) -> Optional[BaseModelProvider]:
        """获取 LLM Provider。无 Key 时返回 mock provider。"""
        if self._provider is not None:
            return self._provider
        if self._router:
            try:
                return self._router.get()
            except KeyError:
                pass
        from ..adapters.model_provider import DeepSeekProvider
        from ..settings import settings
        api_key = settings.deepseek_api_key
        return DeepSeekProvider(api_key=api_key) if api_key else None

    def _create_runner(self, provider: Optional[BaseModelProvider]):
        """创建 SOPRunner。"""
        from .sop_runner import SOPRunner
        return SOPRunner(
            provider=provider,
            registry=self._registry,
            agent_factory=self._agent_factory,
            skill_dir=str(self._skill_dir),
            default_model=self._default_model,
            max_retries=3,
            checkpoint_dir=".sop_checkpoints",
        )
