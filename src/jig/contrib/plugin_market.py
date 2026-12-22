# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Install declarative SKILL.md bundles without executing third-party package code."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from ..core.skill_parser import SkillParseError, SkillParser
from ..core.skill_registry import SkillRegistry


_REQUIREMENT = re.compile(
    r"(?P<name>[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?)(?:==[a-zA-Z0-9][a-zA-Z0-9._+-]*)?"
)
_BUNDLED_SKILLS = (Path(__file__).resolve().parents[1] / "_skills").resolve()


def _read_skills(wheel: Path) -> dict[str, str]:
    """Read only size-bounded Markdown, never paths or executable files supplied by a wheel."""
    skills = {}
    try:
        with ZipFile(wheel) as archive:
            members = [m for m in archive.infolist() if m.filename.split("/")[-1] == "SKILL.md"]
            if not members:
                raise ValueError("技能包未包含 SKILL.md")
            if len(members) > 128 or sum(m.file_size for m in members) > 16 * 1024 * 1024:
                raise ValueError("技能包超过 128 个文件或 16 MiB 的限制")
            for member in members:
                text = archive.read(member).decode("utf-8-sig").replace("\r\n", "\n")
                skill = SkillParser.parse_content(text, member.filename)
                if skill.name in skills:
                    raise ValueError("技能包中存在重复的技能名")
                skills[skill.name] = text
    except (BadZipFile, SkillParseError, UnicodeError, RuntimeError, AttributeError, TypeError) as exc:
        raise ValueError("无法解析技能包，请检查 wheel 及 SKILL.md 格式") from exc
    return skills


class PluginMarket:
    """Only import skill definitions from packages you trust."""

    def __init__(self, install_dir: str | Path = "./skills") -> None:
        self._install_dir = Path(install_dir).expanduser().resolve()

    def install_package(self, package_name: str) -> str:
        """Download a wheel, validate every definition, then publish the bundle together."""
        match = _REQUIREMENT.fullmatch(package_name)
        if not match:
            raise ValueError("请输入包名或包名==版本，不能使用路径、URL 或 pip 选项")
        package = re.sub(r"[-_.]+", "-", match["name"]).lower()
        if re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", package):
            raise ValueError("不能使用 Windows 保留的设备名称")
        target = self._install_dir / package
        if target.is_relative_to(_BUNDLED_SKILLS):
            raise ValueError("内置技能目录只读，请使用 -s 指定其他路径")
        if target.exists() or target.is_symlink():
            raise ValueError(f"技能包目录已存在: {target}")

        self._install_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self._install_dir, prefix=".jig-") as tmp:
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
                     "--no-input", "--only-binary=:all:", "--no-deps", "--dest", tmp, package_name],
                    # Avoid treating a directory matching the package name in the caller's
                    # working tree as a local source project.
                    cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("下载技能包超时") from exc
            if result.returncode:
                raise ValueError(f"下载技能包失败（pip 退出码 {result.returncode}），请检查包名及 wheel 可用性")
            wheels = list(Path(tmp).glob("*.whl"))
            if len(wheels) != 1:
                raise ValueError("未找到唯一的 wheel 文件")
            skills = _read_skills(wheels[0])
            registry = SkillRegistry()
            registry.register_skill_dir(self._install_dir)
            registry.load_all()
            if any(registry.get(name) for name in skills):
                raise ValueError("已有同名技能，安装已取消")

            stage = Path(tmp) / "bundle"
            for index, text in enumerate(skills.values()):
                # Neither the archive filename nor the skill name becomes a local path.
                folder = stage if len(skills) == 1 else stage / str(index)
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(text, encoding="utf-8")
            stage.rename(target)
        return f"已安装 {package}（{len(skills)} 个技能）至 {target}"

    def list_installed(self) -> list[str]:
        """List both single-skill directories and multi-skill bundles."""
        if not self._install_dir.exists():
            return []
        return sorted(d.name for d in self._install_dir.iterdir()
                      if not d.name.startswith(".") and d.is_dir() and any(d.rglob("SKILL.md")))
