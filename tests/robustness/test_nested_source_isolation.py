from unittest.mock import patch

from confy.loader import Config, set_by_dot


def test_nested_wrapping_never_reloads_sources(monkeypatch):
    monkeypatch.setenv("UNRELATED", "must-not-appear")
    with patch.object(Config, "_load_dotenv_file_action") as dotenv:
        cfg = Config(defaults={"app": {"value": 1, "rows": [{"x": 2}]}},
                     prefix="ISOLATION", load_dotenv_file=False)
        assert cfg.app("app").value == 1
        assert cfg.app("app").rows[0].x == 2
        assert "unrelated" not in cfg.app("app")
        dotenv.assert_not_called()


def test_assignment_and_missing_app_do_not_load_sources():
    cfg = Config(prefix="ISOLATION", load_dotenv_file=False)
    with patch.object(Config, "_load_dotenv_file_action") as dotenv:
        cfg.nested = {"value": 1}
        set_by_dot(cfg, "nested.child", {"value": 2})
        assert cfg.nested.child.value == 2
        assert cfg.app("missing").as_dict() == {}
        dotenv.assert_not_called()


def test_explicit_root_dotenv_load_still_occurs_once():
    with patch.object(Config, "_load_dotenv_file_action") as dotenv:
        Config(defaults={"app": {"child": {"value": 1}}}, prefix="ISOLATION")
        assert dotenv.call_count == 1
