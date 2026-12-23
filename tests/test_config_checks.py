"""A config that would quietly weaken approvals or limits is refused before anything runs."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import main
from settlebot.config import ConfigError, load_config

ROOT = Path(__file__).resolve().parents[1]
GOOD = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
ONE = {"action": "PAY", "min_amount_inr": 0, "approvers": 1}


def written(tmp_path, **changes):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**GOOD, **changes}), encoding="utf-8")
    return path


@pytest.mark.parametrize("rule, says", [
    ({"action": "pay", "min_amount_inr": 100000, "approvers": 2}, "action 'pay'"),   # was skipped: one approver was enough
    ({**ONE, "approvers": 0}, "approvers 0"),                                        # was: paid with nobody approving
    ({**ONE, "approvers": -1}, "approvers -1"),
    ({**ONE, "approvers": "two"}, "approvers 'two'"),
    ({**ONE, "approvers": 1.5}, "approvers 1.5"),
    ({**ONE, "approvers": True}, "approvers True"),
    ({"action": "PAY", "min_amount_inr": 100000, "approver": 2}, "'approver', which is not a setting"),
    ({**ONE, "min_amount_inr": float("nan")}, "min_amount_inr nan"),
    ({**ONE, "min_amount_inr": "1 lakh"}, "min_amount_inr '1 lakh'"),
    ("PAY", "must look like")])
def test_a_mistake_in_an_approval_rule_is_refused(tmp_path, rule, says):
    with pytest.raises(ConfigError, match="approval rule 2") as e:
        load_config(written(tmp_path, approvals={"rules": [ONE, rule]}))
    assert says in str(e.value)


@pytest.mark.parametrize("approvals", [None, {}, {"rules": []}, {"rule": [ONE]}])
def test_a_config_without_approval_rules_is_refused(tmp_path, approvals):
    with pytest.raises(ConfigError, match=r"approvals\.rules is missing or empty"):
        load_config(written(tmp_path, approvals=approvals))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, "50", None, True])
def test_a_limit_that_would_never_stop_a_run_is_refused(tmp_path, value):
    with pytest.raises(ConfigError, match=r"limits\.max_cost_inr"):
        load_config(written(tmp_path, limits={"max_cost_inr": value}))


@pytest.mark.parametrize("old, new, says", [
    ("max_cost_inr: 50.0", "max_cost: 5", "limits has 'max_cost'"),                       # was: the default of 50, silently
    ("approvers: 2}", "approvers: 2, approvers: 1}", "gives 'approvers' twice"),          # was: 1
    ("min_amount_inr: 100000, approvers: 2", "min_amount_inr: 0, approvers: 2", "rules 1 and 2 are for the same"),
    ("action: PAY", "action: RELEASE_HOLD", "no rule for PAY"),
    ("  rules:\n", "  rule: []\n  rules:\n", "approvals has 'rule'"),
    ("limits:\n", "limits:\nlimits_:\n", "needs settings such as limits"),
    ("limits:\n", "limits: [\n", "not valid YAML")])
def test_a_slip_in_the_file_is_refused(tmp_path, old, new, says):
    text = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert old in text
    (tmp_path / "config.yaml").write_text(text.replace(old, new), encoding="utf-8")
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path / "config.yaml")
    assert says in str(e.value)


def test_a_missing_file_and_the_console_say_it_in_one_line(tmp_path, capsys):
    assert main.main(["console", "--config", str(tmp_path / "none.yaml"), "--data-dir", str(tmp_path / "d")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: the config file can't be read") and "Traceback" not in err


def test_good_configs_load_and_a_bad_one_stops_the_command_in_one_line(tmp_path, capsys):
    assert load_config(ROOT / "config.yaml")["approvals"] == GOOD["approvals"]
    assert load_config(written(tmp_path, limits={"max_cost_inr": 0}))["limits"]["max_time_seconds"] == 600
    bad = written(tmp_path, approvals={"rules": [{**ONE, "approvers": 0}]})
    args = ["run", str(ROOT / "tests" / "fixtures" / "invoices_sample.json"), "--run-id", "x", "--fake",
            "--config", str(bad), "--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o")]
    assert main.main(args) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: the config file needs fixing") and "Traceback" not in err
    assert not (tmp_path / "s.db").exists()
