"""Codex on a box never writes the variables it is given to its disk."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from one_conv.live import codex_env

NAMES = ["CLAUDE_CODE_OAUTH_TOKEN", "CODEX_ACCESS_TOKEN"]
CONFIGS = {
    "empty": "",
    "other settings": 'model = "x" # mine\n\n[mcp_servers.one-conv]\ncommand = "uv"\nargs = ["run", "[a]"]\n',
    "table without a list": '[shell_environment_policy]\ninherit = "all"\n\n[tui]\na = 1\n',
    "list": '[shell_environment_policy]\nexclude = ["AWS_*"] # keys\ninherit = "all"\n[tui]\na = 1\n',
    "list on several lines": '[shell_environment_policy]\nexclude = [\n  "AWS_*", # ]\n  "GH_*",\n]\ninherit = "all"\n',
    "table with a subtable": '[shell_environment_policy.set]\nA = "1"\n\n[shell_environment_policy]\ninherit = "all"\n',
    "emoji": '[shell_environment_policy]\nexclude = ["\U0001f511_*"]\n',
    "one name known": '[shell_environment_policy]\nexclude = ["CODEX_ACCESS_TOKEN"]\n',
}


def without_exclude(text):
    data = tomllib.loads(text)
    data.setdefault("shell_environment_policy", {}).pop("exclude", None)
    return data


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("config", CONFIGS.values(), ids=CONFIGS)
def test_every_name_is_excluded(config, name):
    assert name in tomllib.loads(codex_env.excluding(config, NAMES))["shell_environment_policy"]["exclude"]


@pytest.mark.parametrize("config", CONFIGS.values(), ids=CONFIGS)
def test_every_other_setting_survives(config):
    assert without_exclude(codex_env.excluding(config, NAMES)) == without_exclude(config)


def test_names_already_excluded_stay_excluded():
    assert "AWS_*" in codex_env.excluding(CONFIGS["list"], NAMES)


def test_comments_survive():
    assert 'model = "x" # mine' in codex_env.excluding(CONFIGS["other settings"], NAMES)


def test_a_second_run_changes_nothing():
    once = codex_env.excluding(CONFIGS["list"], NAMES)
    assert codex_env.excluding(once, NAMES) == once


@pytest.mark.parametrize("config", [
    "model = ", 'shell_environment_policy = { inherit = "all" }\n', '[shell_environment_policy]\nexclude = "OTHER"\n',
    '[shell_environment_policy]\nexclude = [1]\n', "[shell_environment_policy.exclude]\nA = 1\n",
    "shell_environment_policy = 1\n",
])
def test_a_config_it_cannot_edit_is_refused(config):
    with pytest.raises(ValueError):
        codex_env.excluding(config, NAMES)


@pytest.fixture
def home(tmp_path):
    """A home whose Codex wrote one snapshot with a variable in it and one without."""
    folder = tmp_path / ".codex" / "shell_snapshots"
    folder.mkdir(parents=True)
    (folder / "leaky.sh").write_text('declare -x CODEX_ACCESS_TOKEN="dummy"\n')
    (folder / "clean.sh").write_text('declare -x HOME="/home/me"\n')
    return tmp_path


def test_only_snapshots_that_hold_a_name_are_removed(home):
    codex_env.protect(home, NAMES)
    assert [path.name for path in (home / ".codex" / "shell_snapshots").iterdir()] == ["clean.sh"]


def test_the_config_is_private(home):
    codex_env.protect(home, NAMES)
    assert (home / ".codex" / "config.toml").stat().st_mode & 0o777 == 0o600


def test_a_config_others_could_read_becomes_private(home):
    config = home / ".codex" / "config.toml"
    config.write_text(CONFIGS["other settings"])
    config.chmod(0o644)
    codex_env.protect(home, NAMES)
    assert config.stat().st_mode & 0o777 == 0o600


def test_no_other_file_of_the_user_is_touched(home):
    mine = home / ".codex" / "config.toml.one-conv"
    mine.write_text("mine")
    codex_env.protect(home, NAMES)
    assert mine.read_text() == "mine"


def test_it_runs_alone_from_stdin(home):
    subprocess.run([sys.executable, "-", *NAMES], input=Path(codex_env.__file__).read_text(), text=True, check=True,
                   env={"HOME": str(home)})
    assert "CODEX_ACCESS_TOKEN" in (home / ".codex" / "config.toml").read_text()
