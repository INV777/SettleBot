"""Load config.yaml and .env. No third-party dotenv dependency."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml


def load_dotenv(path: str | Path = ".env") -> None:
    """Read KEY=VALUE lines into os.environ without overriding existing values."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


class ConfigError(ValueError):
    """The config file has a mistake that would change who must approve, or when a run stops."""


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e15  # false for .nan


class _Loader(yaml.SafeLoader):
    """Refuses a setting given twice in one place. YAML keeps the last without a word, so `approvers: 2` could lose to a
    leftover `approvers: 1` further down."""

    def construct_mapping(self, node, deep=False):
        keys = [k.value for k, _ in node.value if k.tag != "tag:yaml.org,2002:merge"]
        twice = sorted({str(k) for k in keys if keys.count(k) > 1})
        if twice:
            raise ConfigError(f"the config file gives '{twice[0]}' twice in one place (near line "
                              f"{node.start_mark.line + 1}); keep one.")
        return super().construct_mapping(node, deep=deep)


def check_config(cfg: dict[str, Any]) -> None:
    """Refuse a config whose approval rules or limits would not do what they say. A rule for an action nobody asks about
    ("pay") was skipped without a word, so one person could approve a payment meant for two; 0 approvers paid with
    nobody approving; and a limit that is not a number (.nan) never stopped a run."""
    problems = [f"limits has '{k}', which is not a setting; use max_cost_inr and max_time_seconds"
                for k in cfg["limits"] if k not in ("max_cost_inr", "max_time_seconds")]
    for name in ("max_cost_inr", "max_time_seconds"):
        if not _number(cfg["limits"][name]):
            problems.append(f"limits.{name} is {cfg['limits'][name]!r}; it must be a number, 0 or more")
    approvals = cfg.get("approvals")
    rules = approvals.get("rules") if isinstance(approvals, dict) else None
    if not isinstance(rules, list) or not rules:
        problems.append("approvals.rules is missing or empty; list who must approve PAY and RELEASE_HOLD")
        rules = []
    elif not any(isinstance(r, dict) and r.get("action") == "PAY" for r in rules):
        problems.append("approvals.rules has no rule for PAY")
    for key in approvals if isinstance(approvals, dict) else ():
        if key != "rules":
            problems.append(f"approvals has '{key}', which is not a setting; put every rule under rules")
    seen: dict[tuple[Any, Any], int] = {}
    for n, rule in enumerate(rules, start=1):
        if not isinstance(rule, dict):
            problems.append(f"approval rule {n} is {rule!r}; it must look like {{action: PAY, min_amount_inr: 0, approvers: 1}}")
            continue
        action, approvers, amount = rule.get("action"), rule.get("approvers"), rule.get("min_amount_inr", 0)
        if action not in ("PAY", "RELEASE_HOLD"):
            problems.append(f"approval rule {n} has action {action!r}; it must be PAY or RELEASE_HOLD, in capitals")
        if not isinstance(approvers, int) or isinstance(approvers, bool) or approvers < 1:
            problems.append(f"approval rule {n} has approvers {approvers!r}; it must be a whole number, 1 or more")
        if not _number(amount):
            problems.append(f"approval rule {n} has min_amount_inr {amount!r}; it must be a number, 0 or more")
        same = seen.setdefault((str(action), str(amount)), n)
        if same != n:
            problems.append(f"approval rules {same} and {n} are for the same action and amount; keep one")
        for key in sorted(str(k) for k in rule.keys() - {"action", "approvers", "min_amount_inr"}):
            problems.append(f"approval rule {n} has '{key}', which is not a setting; "
                            "use action, min_amount_inr and approvers")
    if problems:
        raise ConfigError("the config file needs fixing: " + "; ".join(problems) + ".")


def load_config(path: str | Path = "config.yaml") -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.load(f, Loader=_Loader) or {}
    except OSError as e:
        raise ConfigError(f"the config file can't be read: {e}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"the config file is not valid YAML: {' '.join(str(e).split())}") from e
    if not isinstance(cfg, dict) or not isinstance(cfg.setdefault("limits", {}), dict):
        raise ConfigError("the config file needs settings such as limits: {max_cost_inr: 50}, as name and value.")
    cfg["limits"].setdefault("max_cost_inr", 50.0)
    cfg["limits"].setdefault("max_time_seconds", 600)
    check_config(cfg)
    return cfg


def env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None
