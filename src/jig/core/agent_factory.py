"""Agent 工厂 — 从 SkillDef 创建 Agent 实例。

遵循第一荣（模块导出清晰完整）：所有公开类在 __init__.py 注册。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from ..settings import settings
from .config_manager import AgentOverride, ConfigManager
from .global_constraints import GLOBAL_CONSTRAINTS
from .skill_def import AgentConfig, HandoverPackage, SessionConfig, SkillDef
from .agent_runtime import AgentRuntime

logger = logging.getLogger(__name__)


class AgentExecutionError(Exception):
    """Agent 执行失败异常 — 包含失败信息供重试注入。"""
    def __init__(self, message: str, raw_output: str = ""):
        super().__init__(message)
        self.raw_output = raw_output


class Agent:
    """Agent 实例。

    封装 skill 定义的角色预设、工具集、模型配置和会话生命周期。
    每个 Agent 维护独立上下文，不与其他 Agent 共享状态。
    """

    def __init__(self, config: AgentConfig) -> None:
        self._config = config
        self._runtime = AgentRuntime(name=config.skill_name)
        self._session_id: Optional[str] = None
        self._context: Dict[str, Any] = {}
        self._handover_in: Optional[HandoverPackage] = None
        self._handover_out: Optional[HandoverPackage] = None
        self._execution_log: List[str] = []
        logger.info("Agent 已创建: %s (%s, model=%s)", self.display_name, config.skill_name, config.model_grade)

    @property
    def config(self) -> AgentConfig:
        return self._config

    @property
    def skill_name(self) -> str:
        return self._config.skill_name

    @property
    def display_name(self) -> str:
        return self._config.display_name or self.skill_name

    @property
    def runtime(self) -> AgentRuntime:
        return self._runtime

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    def receive_handover(self, package: HandoverPackage) -> None:
        """接收上一个 Agent 的交接包。"""
        self._handover_in = package
        self._context["handover_from"] = package.source_agent
        self._context["previous_summary"] = package.summary
        self._context["previous_artifacts"] = package.artifacts
        logger.info(
            "Agent %s 收到交接包: from=%s, decisions=%d",
            self._config.skill_name,
            package.source_agent,
            len(package.decisions),
        )

    def set_context(self, key: str, value: Any) -> None:
        """设置上下文变量。"""
        self._context[key] = value

    def get_context(self, key: str, default: Any = None) -> Any:
        """获取上下文变量。"""
        return self._context.get(key, default)

    def prepare_handover(
        self,
        target: str,
        summary: str,
        artifacts: Optional[Dict[str, Any]] = None,
        decisions: Optional[List[str]] = None,
        open_issues: Optional[List[str]] = None,
        confidence: float = 1.0,
    ) -> HandoverPackage:
        """准备传递给下一个 Agent 的交接包。"""
        self._handover_out = HandoverPackage(
            source_agent=self._config.skill_name,
            target_agent=target,
            summary=summary,
            artifacts=artifacts or {},
            decisions=decisions or [],
            open_issues=open_issues or [],
            confidence=confidence,
        )
        return self._handover_out

    def log_execution(self, message: str) -> None:
        """记录执行日志。"""
        self._execution_log.append(message)
        logger.debug("[Agent %s] %s", self.display_name, message)

    def write_log(self, task_summary: str, output: str = "", target: str = "") -> None:
        """自动写 LOG.md 留痕。

        Args:
            task_summary: 任务摘要
            output: 产出物描述
            target: 交接目标 Agent
        """
        from pathlib import Path
        import datetime
        log_dir = Path(f"skills/{self.skill_name}")
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "LOG.md"
        entry = f"""
## {datetime.date.today()}

### 执行：{task_summary}
- **产出**：{output or "-"}
- **交接目标**：{target or "-"}
- **Agent**：{self.display_name} ({self.skill_name})
"""
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(entry)
        logger.info("Agent %s 已写留痕日志: %s", self.skill_name, log_path)


class AgentFactory:
    """Agent 工厂 — 将 SkillDef 转换为可执行的 Agent 实例。"""

    # Pro 模型使用复杂推理的 skill 类型
    PRO_SKILL_TYPES = {"pm", "spec", "security", "mentor"}

    # 角色预设映射
    ROLE_PRESETS: Dict[str, str] = {
        "pm": "你是产品经理，负责需求定义、优先级排序和 PRD 编写。输出必须结构化、可执行。",
        "spec": "你是管线工程师，负责将需求转化为可执行的 Spec、任务拆分和验收清单。",
        "coding": "你是开发者，负责按 Spec 实现功能。默认使用 Flash 模型快速执行。",
        "tdd": "你是测试专家，负责编写测试用例和自测脚本。测试先行，红绿循环。",
        "acceptance": "你是验收人，独立验证交付物。不信任开发声明，逐项对照证据。",
        "security": "你是安全专家，负责代码审计、漏洞检测和打包安全。",
        "secretary": "你是项目秘书，负责文件管理、看板维护和留痕审计。",
        "mentor": "你是技术导师，负责架构评审和技术方案指导。",
    }

    @classmethod
    def create_agent(cls, skill_def: SkillDef, attached_skills: Optional[List[SkillDef]] = None,
                     *, config: ConfigManager | None = None) -> Agent:
        """Create an isolated runtime from the same configuration used for inspection."""
        return Agent(cls.resolve_config(skill_def, attached_skills, config=config))

    @classmethod
    def resolve_config(cls, skill_def: SkillDef, attached_skills: Optional[List[SkillDef]] = None,
                       *, config: ConfigManager | None = None) -> AgentConfig:
        """Resolve names, model and policy without reading the user's home directory."""
        from ..adapters.mcp_client import ToolGuard

        role = ToolGuard.ROLE_ALIASES.get(skill_def.name, skill_def.name)
        override = config.resolve_override(skill_def.name, role) if config is not None else AgentOverride()
        grade = override.model or cls._resolve_model_grade(skill_def, role)
        explicit = override.model or skill_def.model_name
        if not explicit and "model" in skill_def.model_fields_set:
            explicit = skill_def.model
        session = cls._build_session_config(grade, explicit)
        return AgentConfig(
            skill_name=skill_def.name,
            display_name=override.display_name or skill_def.agent_name or skill_def.name,
            role_preset=cls._build_role_preset(skill_def, attached_skills),
            model_grade=grade,
            model_override=explicit,
            tools=skill_def.tools,
            allow_tools=override.allow_tools,
            deny_tools=override.deny_tools,
            session_config=session,
            sop_definition=skill_def.sop_definition,
            attached_skills=attached_skills or [],
            tags=set(skill_def.tags),
        )

    @classmethod
    def _resolve_model_grade(cls, skill_def: SkillDef, role: str = "") -> str:
        """确定 skill 应该使用哪个模型等级。

        优先级：
        1. skill 自身的 model 字段显式指定
        2. skill 名称匹配默认映射
        3. 兜底：flash
        """
        if "model" in skill_def.model_fields_set and skill_def.model in ("pro", "flash"):
            return skill_def.model

        # 检查 skill 类型是否在默认映射中
        skill_type = (role or skill_def.name).split("-")[0].lower()
        mapped = settings.default_model_mapping.get(skill_type)
        if mapped:
            return mapped

        # 检查标签
        for skill_type_hint in cls.PRO_SKILL_TYPES:
            if skill_type_hint in skill_def.name.lower():
                return "pro"

        return "flash"

    @classmethod
    def _build_session_config(cls, model_grade: str, explicit: str | None = None) -> SessionConfig:
        """构建 Session 配置。"""
        is_pro = model_grade == "pro"
        model = settings.pro_model if is_pro else settings.flash_model
        if explicit and explicit not in {"pro", "flash"}:
            model = explicit
        return SessionConfig(
            model=model,
            temperature=settings.pro_temperature if is_pro else settings.flash_temperature,
        )

    @classmethod
    def _build_role_preset(cls, skill_def: SkillDef, attached_skills: Optional[List[SkillDef]] = None) -> str:
        """构建角色预设（双层 system prompt）。

        第一层：全局约束（所有 Agent 共享，不可变 → 命中缓存）
        第二层：角色专属约束（SKILL.md body 或 ROLE_PRESETS）
        第三层：挂载的 Skill body（用户导入）
        """
        parts = [GLOBAL_CONSTRAINTS]

        # 角色专属：优先使用 SKILL.md body 全文
        if skill_def.body.strip():
            parts.append(f"## 角色专属规则\n\n{skill_def.body}")
        else:
            # 兜底用 ROLE_PRESETS
            skill_lower = skill_def.name.lower()
            found = False
            for key, preset in cls.ROLE_PRESETS.items():
                if key in skill_lower:
                    parts.append(f"## 角色专属规则\n\n{preset}")
                    found = True
                    break
            if not found:
                parts.append(f"## 角色专属规则\n\n你是 {skill_def.name}。{skill_def.description}")

        # 挂载的 Skill body
        if attached_skills:
            for i, sk in enumerate(attached_skills):
                if sk.body.strip():
                    parts.append(f"## 挂载 Skill {i+1}: {sk.name}\n\n{sk.body}")

        return "\n\n---\n\n".join(parts)
