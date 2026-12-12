"""Verify production code imports logger only from AstrBot and logs skipped rules."""

import ast
from pathlib import Path

from conftest import GROUP, PLATFORM, RULES

EXCLUDED_DIRS = {"tests", "__pycache__", ".git", ".pytest_cache", ".ruff_cache"}
NON_ASTRBOT_LOGGING_MODULES = {"logging", "loguru", "structlog"}


def _logger_import_violations(root: Path) -> list[str]:
    violations = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in EXCLUDED_DIRS or part.startswith(".") for part in relative.parts):
            continue

        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                forbidden = any(
                    alias.name.split(".")[0] in NON_ASTRBOT_LOGGING_MODULES
                    or alias.name.rsplit(".", 1)[-1] == "logger"
                    or alias.asname == "logger"
                    for alias in node.names
                )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                from_astrbot = node.level == 0 and (
                    module == "astrbot" or module.startswith("astrbot.")
                )
                forbidden = module.split(".")[0] in NON_ASTRBOT_LOGGING_MODULES or any(
                    (alias.name == "logger" or alias.asname == "logger")
                    and not (from_astrbot and alias.name == "logger")
                    for alias in node.names
                )
            else:
                continue

            if forbidden:
                violations.append(
                    f"{relative.as_posix()}:{node.lineno}: {ast.unparse(node)}"
                )

    return violations


def test_logger_imports_only_from_astrbot():
    root = Path(__file__).resolve().parents[1]
    violations = _logger_import_violations(root)
    assert not violations, (
        "Non-test Python code must import logger from AstrBot:\n"
        + "\n".join(violations)
    )


def test_invalid_group_umo_logs_warning_and_skips_rule(monkeypatch):
    warnings = []

    class RecordingLogger:
        def warning(self, msg, *args):
            warnings.append(msg % args if args else msg)

    monkeypatch.setattr(RULES, "logger", RecordingLogger())
    loaded = RULES.load_rules(
        {
            "enabled": True,
            "rules": [
                {
                    "__template_key": "group",
                    "group_umo": "",
                    "join_enabled": True,
                    "join_format": "markdown",
                    "join_template": "欢迎 $at 加入本群！",
                    "leave_enabled": False,
                    "leave_format": "text",
                    "leave_template": "$nickname 离开了本群。",
                    "strict_images": True,
                },
                {
                    "__template_key": "group",
                    "group_umo": f"{PLATFORM}:FriendMessage:user-1",
                    "join_enabled": True,
                    "join_format": "markdown",
                    "join_template": "欢迎 $at 加入本群！",
                    "leave_enabled": False,
                    "leave_format": "text",
                    "leave_template": "$nickname 离开了本群。",
                    "strict_images": True,
                },
                {
                    "__template_key": "group",
                    "group_umo": f"{PLATFORM}:GroupMessage:{GROUP}",
                    "join_enabled": True,
                    "join_format": "markdown",
                    "join_template": "欢迎 $at 加入本群！",
                    "leave_enabled": False,
                    "leave_format": "text",
                    "leave_template": "$nickname 离开了本群。",
                    "strict_images": True,
                },
            ],
        }
    )

    assert len(warnings) == 2
    assert "第 1 条群规则" in warnings[0]
    assert "第 2 条群规则" in warnings[1]
    assert loaded.platforms == {PLATFORM}
