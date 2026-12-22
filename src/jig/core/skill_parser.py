"""Skill 定义解析器 — YAML frontmatter → SkillDef。

遵循第十五荣（接口契约即法律）：不假设输入格式，严格验证。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .skill_def import SkillDef, SOPNode, ToolDecl, ToolType


class SkillParseError(Exception):
    """Skill 解析错误。"""


class SkillParser:
    """YAML frontmatter 解析器。

    从 `---` 分隔的 Markdown 文件中提取 YAML frontmatter，
    解析为 SkillDef 数据模型。
    """

    FRONTMATTER_PATTERN = re.compile(r"^---\n(.*?)\n---", re.DOTALL)

    REQUIRED_FIELDS = {"name", "description"}

    @classmethod
    def parse_file(cls, filepath: str | Path) -> SkillDef:
        """从文件路径解析 Skill 定义。

        Args:
            filepath: SKILL.md 文件路径。

        Returns:
            解析后的 SkillDef 实例。

        Raises:
            SkillParseError: 文件不存在、frontmatter 缺失或验证失败。
        """
        path = Path(filepath)
        if not path.exists():
            raise SkillParseError(f"文件不存在: {filepath}")
        if not path.is_file():
            raise SkillParseError(f"路径不是文件: {filepath}")

        content = path.read_text(encoding="utf-8")
        return cls.parse_content(content, str(filepath))

    @classmethod
    def parse_content(cls, content: str, source: str = "<string>") -> SkillDef:
        """从字符串内容解析 Skill 定义。

        Args:
            content: Markdown 文件内容（含 frontmatter）。
            source: 来源描述（用于错误信息）。

        Returns:
            解析后的 SkillDef 实例。

        Raises:
            SkillParseError: frontmatter 缺失或验证失败。
        """
        match = cls.FRONTMATTER_PATTERN.match(content)
        if not match:
            raise SkillParseError(f"缺少 YAML frontmatter（--- 分隔块）: {source}")

        raw_yaml = match.group(1)
        body = content[match.end():].strip()
        try:
            data: Dict[str, Any] = yaml.safe_load(raw_yaml)
        except yaml.YAMLError:
            raise SkillParseError(f"YAML 解析错误: {source}") from None

        if not isinstance(data, dict):
            raise SkillParseError(f"frontmatter 必须是字典结构，得到 {type(data).__name__}: {source}")

        try:
            return cls._validate_and_build(data, source, body)
        except SkillParseError:
            raise
        except (TypeError, ValueError):
            raise SkillParseError(f"无效的 Skill 字段或 SOP 定义: {source}") from None

    @classmethod
    def _validate_and_build(cls, data: Dict[str, Any], source: str, body: str = "") -> SkillDef:
        """验证并构建 SkillDef。"""
        # 验证必填字段
        missing = cls.REQUIRED_FIELDS - set(data.keys())
        if missing:
            raise SkillParseError(
                f"缺少必填字段 [{'/'.join(sorted(missing))}]: {source}"
            )

        # 验证 name 格式
        name = data["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name):
            raise SkillParseError(
                f"name 字段格式无效（须以字母/数字开头，仅含字母/数字/.-_）: {name}"
            )

        # 解析工具声明
        tools_raw = data.get("tools", [])
        if not isinstance(tools_raw, list):
            raise SkillParseError(f"tools 须为列表: {source}")
        tools = cls._parse_tools(tools_raw)

        # 解析 SOP 树形定义
        sop_raw = data.get("sop")
        sop_node = SOPNode.model_validate(sop_raw) if sop_raw is not None else None

        # 构建 SkillDef
        return SkillDef(
            name=name,
            description=str(data.get("description", "")),
            tools=tools,
            **({"model": data["model"]} if "model" in data else {}),
            model_name=data.get("model_name"),
            sub_skills=data.get("sub_skills", []),
            sop_definition=sop_node,
            tags=data.get("tags", []),
            metadata=data.get("metadata", {}),
            body=body,
            agent_name=data.get("agent_name"),
        )

    @classmethod
    def _parse_tools(cls, tools_raw: List[Any]) -> List[ToolDecl]:
        """解析工具声明列表。"""
        tools = []
        for item in tools_raw:
            if isinstance(item, str):
                tools.append(ToolDecl(name=item, tool_type=ToolType.API))
            elif isinstance(item, dict):
                tools.append(ToolDecl(
                    name=item.get("name", ""),
                    tool_type=ToolType(item.get("type", "api")),
                    endpoint=str(item["endpoint"]) if "endpoint" in item else None,
                    description=str(item.get("description", "")),
                    parameters=dict(item.get("parameters", {})),
                ))
            else:
                raise SkillParseError("工具声明需使用名称或字段对象")
        return tools
