# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Jig CLI shared by the console script, module launcher and source checkout."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from ..api import Jig
from ..runtime import runtime_options
from ..core.agent_factory import AgentFactory
from ..core.skill_registry import SkillRegistry


class CommandError(Exception):
    """A user-facing error which does not include raw provider or pip output."""


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="jig", description="Jig — 多 Agent 编排与技能管理", allow_abbrev=False,
    )
    parser.add_argument("-s", "--skill-dir", metavar="DIR", help="技能目录（优先于 JIG_SKILLS_DIR）")
    parser.add_argument("-v", "--verbose", action="store_true", help="显示详细日志与技能提示词")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("-l", "--list", action="store_true", help="列出已加载的技能")
    commands.add_argument("-i", "--inspect", metavar="SKILL_NAME", help="查看指定技能的 Agent 配置")
    parser.add_argument("-a", "--attach", metavar="SKILL_NAMES", help="为 --inspect 附加技能，多个名称以逗号分隔")
    commands.add_argument("-c", "--chat", action="store_true", help="进入交互式群聊")
    commands.add_argument("--run", metavar="PROMPT", help="运行一次 SOP 管道后退出")
    commands.add_argument("--server", action="store_true", help="启动本机 FastAPI 服务（8000 端口）")
    commands.add_argument("--server-async", action="store_true", help="启动本机异步服务（8001 端口）")
    commands.add_argument("--eval", metavar="DATASET", help="本地回显基线评测，也可用 jig eval DATASET")
    parser.add_argument("--report", metavar="REPORT.md", help="评测报告输出路径（配合 --eval）")
    commands.add_argument("--market-install", metavar="PACKAGE", help="从可信 wheel 提取 SKILL.md，默认写入 ./skills，支持 name==version")
    commands.add_argument("--market-list", action="store_true", help="列出技能目录中的包")
    commands.add_argument("--hitl-status", action="store_true", help="查看待审批的 HITL 暂停")
    commands.add_argument("--approve", metavar="ID", help="批准当前步骤并从检查点继续")
    commands.add_argument("--reject", metavar="ID", help="拒绝当前步骤并停止该会话")
    commands.add_argument("--takeover", metavar="ID", help="从标准输入读取人工答案并恢复失败步骤")
    parser.add_argument("--cache-report", action="store_true", help="输出本次运行的本地响应缓存统计")
    parser.add_argument("--cache-responses", action="store_true", help="允许本进程复用完全相同的模型响应")
    parser.add_argument("--eval-pipeline", action="store_true", help="通过配置的模型运行评测集，会产生 API 费用")
    args = parser.parse_args(["--eval", *argv[1:]] if argv and argv[0] == "eval" else argv)
    if args.eval_pipeline and args.eval is None:
        parser.error("--eval-pipeline 需要与 --eval 或 eval 一起使用")
    if (args.cache_report or args.cache_responses) and args.run is None and not args.chat:
        parser.error("缓存选项需要与 --run 或 --chat 一起使用")
    if args.report is not None and args.eval is None:
        parser.error("--report 需要与 --eval 或 eval 一起使用")
    if args.attach is not None and not args.inspect:
        parser.error("--attach 需要与 --inspect 一起使用")
    if args.run is not None and not args.run.strip():
        parser.error("--run 需要非空提示词")
    return args


def _evaluate(dataset: str, output: str | None, *, pipeline=False, skill_dir=None) -> int:
    from ..core.eval_runner import EvalExample, EvalRunner

    source = Path(dataset).expanduser()
    target = Path(output).expanduser() if output is not None else source.with_name(source.stem + "-report.md")
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise CommandError("报告路径不能指向原评测集")
    try:
        # Windows editors may include a UTF-8 BOM. Do not silently drop malformed rows.
        rows = json.loads(source.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not rows:
            raise ValueError
        examples = [EvalExample(**row) for row in rows]
        for item in examples:
            if (not isinstance(item.input, str) or not isinstance(item.expected, str)
                    or not isinstance(item.criteria, list)
                    or not all(isinstance(c, str) for c in item.criteria)):
                raise ValueError
    except (ValueError, TypeError) as exc:
        raise CommandError("评测集须为非空 JSON 数组，每项含字符串 input 和 expected") from exc

    if pipeline:
        from ..settings import settings
        if not settings.api_key_configured:
            raise CommandError("管道评测需要配置 DEEPSEEK_API_KEY，不能用离线演示代替模型")
        engine = Jig(skills_dir=skill_dir)

        def execute(text):
            result = engine.run_result(text, include_repo=False)
            if result.status != "completed":
                raise RuntimeError("Pipeline did not complete")
            return result.output

        print(f"评测集: {len(examples)} 条（模型管道）")
        report = EvalRunner().run(f"{source.name} (pipeline)", examples, execute)
    else:
        print(f"评测集: {len(examples)} 条（本地回显基线，不调用模型）")
        report = EvalRunner().run(f"{source.name} (echo baseline)", examples, lambda text: text)
    target.parent.mkdir(parents=True, exist_ok=True)
    EvalRunner.save_report(report, str(target))
    print(report.summary_text)
    print(f"报告已保存: {target}")
    return int(pipeline and report.passed_count != report.total)


def _serve(asynchronous: bool, skill_dir: str | None) -> None:
    try:
        import uvicorn
        if asynchronous:
            from ..server.async_app import app
        else:
            from ..server.app import app
        if app is None:
            raise ImportError
    except ImportError as exc:
        raise CommandError('服务模式需要额外依赖，请运行 python -m pip install "jig-toolguard[server]"') from exc

    previous = os.environ.get("JIG_SKILLS_DIR")
    try:
        if skill_dir is not None:
            os.environ["JIG_SKILLS_DIR"] = str(_skill_path(skill_dir))
        uvicorn.run(app, host="127.0.0.1", port=8001 if asynchronous else 8000)
    finally:
        if previous is None:
            os.environ.pop("JIG_SKILLS_DIR", None)
        else:
            os.environ["JIG_SKILLS_DIR"] = previous


def _skill_path(selected: str | None) -> Path:
    from ..skill_paths import resolve_skills_dir

    directory = resolve_skills_dir(selected)
    if not directory.is_dir():
        raise CommandError(f"技能目录不存在: {directory}")
    return directory


def _run(app: Jig, prompt: str) -> int:
    try:
        result = app.run_result(prompt)
    except Exception as exc:
        # Provider errors can include request bodies, authentication headers and raw URLs.
        raise CommandError("执行失败，请检查模型配置及网络连接") from exc
    failed = result.status not in {"completed", "mock"}
    print(result.summary, file=sys.stderr if failed else sys.stdout)
    if result.status == "pending":
        print(f"session_id={result.session_id}", file=sys.stderr)
    return int(failed)


def _chat(app: Jig) -> None:
    print(f"Jig 群聊模式，已加载 {app.skill_count} 个 skill。输入 exit、quit 或 q 退出。")
    while True:
        try:
            text = input("> ").strip()
            if text.casefold() in {"exit", "quit", "q"}:
                break
            if text:
                _run(app, text)
        except (KeyboardInterrupt, EOFError):
            print()
            break
        except CommandError as exc:
            print(exc, file=sys.stderr)
    print("Bye!")


def _inspect(registry: SkillRegistry, name: str, attachments: str | None, verbose: bool) -> None:
    skill = registry.get(name)
    if skill is None:
        raise CommandError(f"未找到 skill: {name}")
    attached = []
    if attachments is not None:
        for extra in dict.fromkeys(part.strip() for part in attachments.split(",")):
            item = registry.get(extra)
            if item is None:
                raise CommandError(f"未找到要挂载的 skill: {extra}")
            attached.append(item)

    config = AgentFactory.create_agent(skill, attached_skills=attached).config
    print(f"=== Agent 配置: {skill.agent_name or skill.name} ({skill.name}) ===")
    print(f"  模型等级: {config.model_grade}")
    print(f"  模型名称: {config.session_config.model}")
    print(f"  Temperature: {config.session_config.temperature}")
    print(f"  角色 body 长度: {len(skill.body)} 字符")
    for item in attached:
        print(f"  挂载 skill: {item.name} ({len(item.body)} 字符)")
    print(f"  组装后 prompt 总长度: {len(config.role_preset)} 字符")
    print(f"  工具数: {len(config.tools)}")
    if verbose:
        print(f"\n--- 完整 Prompt ---\n{config.role_preset}")


def _dispatch(args: argparse.Namespace) -> int:
    # Local reports, approvals and server startup do not need to scan the working tree.
    if args.eval is not None:
        return _evaluate(args.eval, args.report, pipeline=args.eval_pipeline, skill_dir=args.skill_dir)
    if args.server or args.server_async:
        _serve(args.server_async, args.skill_dir)
        return 0
    if args.hitl_status:
        pending = Jig(skills_dir=args.skill_dir, **runtime_options()).pending()
        for sid, node in pending.items():
            print(f"{sid}: {node}")
        if not pending:
            print("无待审批的 HITL 暂停")
        return 0

    if args.approve or args.reject or args.takeover:
        app = Jig(skills_dir=args.skill_dir, **runtime_options())
        try:
            result = app.decide(args.approve or args.reject or args.takeover,
                                approve=not args.reject, answer=sys.stdin.read(102401) if args.takeover else None)
        except (KeyError, RuntimeError, ValueError):
            raise CommandError("找不到待处理步骤，或当前运行配置与检查点不一致") from None
        print(result.summary)
        return int(result.status not in {"completed", "mock", "rejected"})

    if args.market_install is not None or args.market_list:
        from ..contrib.plugin_market import PluginMarket

        # Never write into the default, bundled skills under site-packages.
        destination = args.skill_dir or os.getenv("JIG_SKILLS_DIR") or "./skills"
        market = PluginMarket(install_dir=destination)
        if args.market_install is not None:
            print(market.install_package(args.market_install))
        else:
            packages = market.list_installed()
            for package in packages:
                print(f"  📦 {package}")
            if not packages:
                print("📦 暂无已安装的技能包")
        return 0

    directory = _skill_path(args.skill_dir)
    if args.chat or args.run is not None:
        app = Jig(skills_dir=str(directory), cache_responses=args.cache_responses, **runtime_options())
        try:
            if args.run is not None:
                return _run(app, args.run.strip())
            _chat(app)
            return 0
        finally:
            if args.cache_report:
                print(json.dumps(app.cache_report(), ensure_ascii=False))

    registry = SkillRegistry()
    registry.register_skill_dir(directory)
    registry.load_all()
    if args.inspect is not None:
        _inspect(registry, args.inspect, args.attach, args.verbose)
    elif args.list:
        for skill in sorted(registry.list_all(), key=lambda s: s.name):
            print(f"  [{skill.model}] {skill.name}: {skill.description[:60]}")
        print(f"总计: {registry.count()} 个 skill")
    else:
        from ..adapters.cache_engine import CacheEngine

        print(f"=== Jig 系统概览（来源: {directory}）===")
        print(f"  Skill 总数: {registry.count()}")
        print(f"  Pro skill: {len(registry.list_by_model('pro'))}")
        print(f"  Flash skill: {len(registry.list_by_model('flash'))}")
        print(f"  Cache 前缀顺序: {' -> '.join(CacheEngine.PREFIX_ORDER)}")
        print("  用 --run 或 --chat 配合 --cache-report 查看实测统计")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Return a process status so console scripts and both module launchers agree."""
    # Redirected stdout on Windows can be GBK or another legacy code page. Preserve
    # the caller's encoding while gracefully escaping unrepresentable characters.
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "errors", None) == "strict" and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = _parse(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )
    try:
        return _dispatch(args)
    except (CommandError, OSError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
