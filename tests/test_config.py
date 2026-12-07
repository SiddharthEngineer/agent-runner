"""Tests for config.py: the runner.toml loader, the prod guard, and the config/state dirs."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT))

import config  # noqa: E402

MINIMAL = """
[repo]
name = "demo"
github = "o/demo"
base = "main"
merge = "squash"
[validate]
fast = "v"
full = "v --full"
[gate]
high_risk = ["x"]
doc_or_test = ["*.md"]
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "runner.toml"
    path.write_text(text)
    return path


def test_fixtures_load():
    s = config.load(FIXTURES / "strelitzia.runner.toml")
    assert (s.repo.name, s.repo.base, s.repo.merge, s.repo.plans) == ("strelitzia", "trunk", "rebase", "agents/plans")
    assert "scripts/agent/*" in s.gate.high_risk
    assert s.preprod.health[0].json_ok
    e = config.load(FIXTURES / "engineerfamily.runner.toml")
    assert (e.repo.base, e.repo.merge, e.gate.code_line_budget, e.gate.tests_dir) == ("main", "merge", 250, "tests/")
    assert [h.status for h in e.preprod.health] == [200, 200, None]
    assert "{sha}" in e.preprod.deploy


def test_minimal_has_no_preprod(tmp_path):
    assert config.load(write(tmp_path, MINIMAL)).preprod is None


def test_every_problem_reported_at_once(tmp_path):
    text = MINIMAL.replace('base = "main"\n', "").replace('"squash"', '"ff"')
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, text))
    problems = err.value.problems
    assert "missing repo.base" in problems
    assert any("repo.merge 'ff'" in p for p in problems)


def test_wrong_types_reported(tmp_path):
    text = MINIMAL.replace('high_risk = ["x"]', 'high_risk = "x"\ncode_line_budget = "big"')
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, text))
    assert "gate.high_risk must be a list of strings" in err.value.problems
    assert "gate.code_line_budget must be an integer" in err.value.problems


def test_bad_toml_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError):
        config.load(write(tmp_path, "[repo\n"))


@pytest.mark.parametrize("command", [
    "make deploy-prod",
    "make tag-prod",
    "make strelitzia-deploy",
    "make -C /srv/engineerfamily-prod preprod-deploy",
    "docker compose -p engineerfamily up -d",
    "docker compose -p engineerfamily",
    "docker compose -p engineerfamily-prod up -d",
])
def test_prod_commands_refused(tmp_path, command):
    assert len(config.PROD_PATTERNS) == 6
    text = MINIMAL + f'[preprod]\ndeploy = "{command}"\n'
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, text))
    assert any("preprod.deploy looks like a prod command" in p for p in err.value.problems)


def test_prod_guard_checks_release_and_seed(tmp_path):
    text = MINIMAL + '[preprod]\ndeploy = "ok"\nrelease = "make tag-prod"\nseed = "make deploy-prod"\n'
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, text))
    assert {p.split()[0] for p in err.value.problems} == {"preprod.release", "preprod.seed"}


def test_preprod_commands_accepted(tmp_path):
    text = MINIMAL + '[preprod]\ndeploy = "make -C /srv/engineerfamily-preprod preprod-deploy ref={sha}"\n'
    assert config.load(write(tmp_path, text)).preprod.deploy.endswith("ref={sha}")


def cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "config.py"), *args], capture_output=True, text=True)


def test_cli_check_and_get(tmp_path):
    assert cli("check", str(FIXTURES / "strelitzia.runner.toml")).stdout == "ok\n"
    assert cli("get", str(FIXTURES / "engineerfamily.runner.toml"), "repo.base").stdout == "main\n"
    out = cli("get", str(FIXTURES / "engineerfamily.runner.toml"), "gate.high_risk").stdout.splitlines()
    assert out[0] == "services/nginx/*"
    assert cli("get", str(FIXTURES / "engineerfamily.runner.toml"), "repo.nope").returncode == 2
    bad = cli("check", str(write(tmp_path, MINIMAL.replace('base = "main"\n', ""))))
    assert (bad.returncode, bad.stdout) == (1, "missing repo.base\n")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AGENT_RUNNER_STATE", raising=False)
    return tmp_path


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_env_file_ignores_old_dir(home):
    put(home / ".config/strelitzia-agent/env", "A=old\n")
    assert config.env_file() is None
    new = put(home / ".config/agent-runner/env", "A=new\n")
    assert config.env_file() == new


def test_state_dir(home, monkeypatch):
    assert config.state_dir() == home / ".local/state/agent-runner"
    monkeypatch.setenv("AGENT_RUNNER_STATE", str(home / "s"))
    assert config.state_dir() == home / "s"


def test_load_env_parses_like_inbox(home, monkeypatch):
    put(home / ".config/agent-runner/env", '# comment\nexport K1="v 1"\nK2=\'v2\'\n\nK3 = v3\nPRESET=file\n')
    for key in ("K1", "K2", "K3"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PRESET", "env")
    config.load_env()
    assert [os.environ[k] for k in ("K1", "K2", "K3", "PRESET")] == ["v 1", "v2", "v3", "env"]


def test_load_env_applies_tz_from_file(home, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    monkeypatch.delenv("TZ")
    put(home / ".config/agent-runner/env", "export TZ=America/Chicago\n")
    try:
        config.load_env()
        assert time.strftime("%Z", time.localtime(1_700_000_000)) == "CST"  # UTC would read "UTC"
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()


def test_load_env_without_file(home):
    config.load_env()  # no file: nothing to do, no error


def test_repo_env(home):
    assert config.repo_env("engineerfamily") == {}
    put(home / ".config/agent-runner/repos/engineerfamily.env", "export AGENT_REPO=/src/ef\n# x\n")
    assert config.repo_env("engineerfamily") == {"AGENT_REPO": "/src/ef"}


def test_preprod_app_dir_and_netrc_env(tmp_path):
    s = config.load(FIXTURES / "strelitzia.runner.toml")
    assert (s.preprod.app_dir, s.preprod.netrc_env, s.preprod.release) == ("/srv/Strelitzia-preprod", "PREPROD_NETRC", None)
    out = cli("get", str(FIXTURES / "engineerfamily.runner.toml"), "preprod.health").stdout.splitlines()
    assert out[0] == "https://preprod.engineerfamily.net/\t200\tfalse"
    assert out[2].endswith("/api/health\t\ttrue")


def test_cli_repo_env_quotes_values(tmp_path):
    repos = tmp_path / ".config/agent-runner/repos"
    repos.mkdir(parents=True)
    (repos / "engineerfamily.env").write_text("AGENT_REPO=/src/ef dir\nPREPROD_NETRC='/x/n'\n")
    import os

    env = {**os.environ, "HOME": str(tmp_path)}
    out = subprocess.run([sys.executable, str(ROOT / "config.py"), "repo-env", "engineerfamily"], env=env,
                         capture_output=True, text=True)
    assert out.stdout == "export AGENT_REPO='/src/ef dir'\nexport PREPROD_NETRC=/x/n\n"
    bad = subprocess.run([sys.executable, str(ROOT / "config.py"), "repo-env", "../x"], env=env, capture_output=True, text=True)
    assert bad.returncode == 2


def test_own_runner_toml_and_agent_settings():
    import json

    cfg = config.load(ROOT / "agents/runner.toml")
    assert (cfg.repo.name, cfg.repo.merge, cfg.preprod) == ("agent-runner", "squash", None)
    files = sorted((ROOT / "agents/settings").glob("*.json"))
    assert [f.name for f in files] == ["implement.json", "validate.json"]
    for f in files:
        deny = json.loads(f.read_text())["permissions"]["deny"]
        assert {"Bash(crontab:*)", "Bash(git tag:*)"} <= set(deny), f.name


def test_intake_table(tmp_path):
    assert config.load(write(tmp_path, MINIMAL)).intake is None
    cfg = config.load(write(tmp_path, MINIMAL + "[intake]\nenabled = true\n"))
    assert cfg.intake == config.Intake(True)
    assert cli("get", str(tmp_path / "runner.toml"), "intake.enabled").stdout == "True\n"
    assert config.load(write(tmp_path, MINIMAL + "[intake]\n")).intake == config.Intake(False)


def test_intake_problems(tmp_path):
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, MINIMAL + '[intake]\nenabled = "yes"\nauto = true\n'))
    assert err.value.problems == ["intake.enabled must be true or false", "unknown key intake.auto"]


def test_qc_table(tmp_path):
    assert config.load(write(tmp_path, MINIMAL)).qc is None
    assert config.load(write(tmp_path, MINIMAL + "[qc]\n")).qc == config.Qc(None, 120)
    cfg = config.load(write(tmp_path, MINIMAL + '[qc]\nseed = "make seed member={member}"\nttl_minutes = 60\n'))
    assert cfg.qc == config.Qc("make seed member={member}", 60)


def test_qc_problems(tmp_path):
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, MINIMAL + '[qc]\nttl_minutes = 0\nrounds = 2\n'))
    assert err.value.problems == ["qc.ttl_minutes must be 1-480", "unknown key qc.rounds"]
    with pytest.raises(config.ConfigError) as err:
        config.load(write(tmp_path, MINIMAL + '[qc]\nseed = "make -C /srv/engineerfamily-prod seed"\n'))
    assert any(p.startswith("qc.seed looks like a prod command") for p in err.value.problems)
