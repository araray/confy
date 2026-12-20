"""Reloading a .env file, excluded variables and legacy TOML key promotion.

Found by an application that loads its configuration more than once in a
process, keeps variables of its own under its prefix, and names a table's key
after another section.
"""

from __future__ import annotations

import os

import pytest

from confy.loader import Config

DEFAULTS = {"paths": {"catalog": ""}, "catalog": {"remote": ""}, "runner": {"seed": 0}, "server": {"port": 1}}


@pytest.fixture
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("QZ_"):
            monkeypatch.delenv(name)
    yield
    for name in list(os.environ):
        if name.startswith("QZ_"):
            os.environ.pop(name, None)


def _load(env_file, **kw):
    return Config(defaults=DEFAULTS, prefix="QZ", dotenv_path=str(env_file), track_provenance=True, **kw)


def test_a_value_from_a_dotenv_file_is_labelled_as_such(tmp_path, clean_env):
    env_file = tmp_path / ".env"
    env_file.write_text("QZ_RUNNER_SEED=5\n")
    cfg = _load(env_file)
    assert cfg.runner.seed == 5
    assert cfg.provenance_dump()["runner.seed"] == f"dotenv:{env_file}"
    assert cfg.dotenv_variables() == frozenset({"QZ_RUNNER_SEED"})
    assert os.environ["QZ_RUNNER_SEED"] == "5"  # still visible to the program, as before


def test_a_second_load_sees_the_files_new_value_and_drops_a_removed_one(tmp_path, clean_env):
    env_file = tmp_path / ".env"
    env_file.write_text("QZ_RUNNER_SEED=5\n")
    _load(env_file)
    env_file.write_text("QZ_RUNNER_SEED=9\n")
    assert _load(env_file).runner.seed == 9
    env_file.write_text("\n")
    cfg = _load(env_file)
    assert cfg.runner.seed == 0
    assert "QZ_RUNNER_SEED" not in os.environ
    assert cfg.dotenv_variables() == frozenset()


def test_a_deleted_file_takes_its_values_with_it(tmp_path, clean_env):
    env_file = tmp_path / ".env"
    env_file.write_text("QZ_RUNNER_SEED=5\n")
    _load(env_file)
    env_file.unlink()
    assert _load(env_file).runner.seed == 0
    assert "QZ_RUNNER_SEED" not in os.environ


def test_the_environments_own_value_wins_and_is_never_touched(tmp_path, clean_env, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("QZ_RUNNER_SEED=5\n")
    monkeypatch.setenv("QZ_RUNNER_SEED", "7")
    cfg = _load(env_file)
    assert cfg.runner.seed == 7
    assert cfg.provenance_dump()["runner.seed"] == "env:QZ*"
    env_file.write_text("\n")
    _load(env_file)
    assert os.environ["QZ_RUNNER_SEED"] == "7"


def test_a_variable_changed_since_the_load_is_no_longer_confys(tmp_path, clean_env):
    env_file = tmp_path / ".env"
    env_file.write_text("QZ_RUNNER_SEED=5\n")
    _load(env_file)
    os.environ["QZ_RUNNER_SEED"] = "6"  # the program set it itself
    env_file.write_text("QZ_RUNNER_SEED=9\n")
    cfg = _load(env_file)
    assert cfg.runner.seed == 6
    assert cfg.provenance_dump()["runner.seed"] == "env:QZ*"


def test_excluded_variables_are_not_keys_even_with_the_prefix(clean_env, monkeypatch):
    monkeypatch.setenv("QZ_SERVER", "http://elsewhere")
    monkeypatch.setenv("QZ_RUNNER_SEED", "3")
    cfg = Config(defaults=DEFAULTS, prefix="QZ", load_dotenv_file=False, env_exclude=["qz_server"])
    assert cfg.server.port == 1
    assert cfg.runner.seed == 3


def test_excluded_variables_are_not_keys_of_an_app_prefix_either(clean_env, monkeypatch):
    monkeypatch.setenv("QZ_HOME", "/somewhere")
    cfg = Config(app_defaults={"tool": {"home": ""}}, app_prefixes={"tool": "QZ"}, load_dotenv_file=False,
                 env_exclude=["QZ_HOME"])
    assert cfg.tool.home == ""


def test_promotion_off_keeps_a_tables_key_in_its_table(tmp_path):
    toml = tmp_path / "c.toml"
    toml.write_text('[paths]\ncatalog = "/x"\n')
    promoted = Config(defaults=DEFAULTS, file_path=str(toml), load_dotenv_file=False)
    assert promoted["catalog"] == "/x"  # the legacy behaviour, unchanged by default
    kept = Config(defaults=DEFAULTS, file_path=str(toml), load_dotenv_file=False, promote_toml_keys=False)
    assert kept.paths.catalog == "/x"
    assert kept.catalog.remote == ""


def test_promotion_off_keeps_an_unknown_table_where_it_is(tmp_path):
    toml = tmp_path / "c.toml"
    toml.write_text('[pahts]\nrunner = 1\n')
    cfg = Config(defaults=DEFAULTS, file_path=str(toml), load_dotenv_file=False, promote_toml_keys=False)
    assert cfg.as_dict()["pahts"] == {"runner": 1}
    assert cfg.runner.seed == 0
