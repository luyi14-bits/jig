# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Jig SDK with 11 bundled skills.

    from jig import Jig
    app = Jig()
    print(app.list_agents())
    result = app.run("Review the proposal")
    # In async code use await app.arun(prompt).
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("jig-toolguard")
except PackageNotFoundError:
    __version__ = "0.7.0"

from .api import Jig
from .core.skill_registry import SkillRegistry
from .core.skill_parser import SkillParser
from .core.agent_factory import AgentFactory
from .core.config_manager import ConfigManager
from .orchestrator.loop_engine import LoopEngine, LoopConfig, LoopStatus
from .adapters.model_provider import (
    BaseModelProvider, DeepSeekProvider, OpenAIProvider,
    ModelRouter, ModelResponse, StreamChunk,
)

__all__ = [
    "Jig",
    "SkillRegistry",
    "SkillParser",
    "AgentFactory",
    "ConfigManager",
    "LoopEngine",
    "LoopConfig",
    "LoopStatus",
    "BaseModelProvider",
    "DeepSeekProvider",
    "OpenAIProvider",
    "ModelRouter",
    "ModelResponse",
    "StreamChunk",
]
