"""Focused tests for safe effective-configuration snapshots and the
deferred file-phase provenance merge."""

import json
import os
from types import MappingProxyType

import pytest

from confy.loader import Config
from confy.provenance import SNAPSHOT_SCHEMA, project_snapshot


def _show_all(path, value):
    return "show"


def test_snapshot_detaches_read_only_mapping_in_sequence():
    backing = {"a": 1}
    values = {"items": [MappingProxyType(backing)]}
    entries = project_snapshot(
        values, disclosure_policy=_show_all
    ).as_dict()["entries"]
    assert len(entries) == 1
    assert entries[0]["path"] == ["items"]
    assert entries[0]["type"] == "array"
    assert entries[0]["value"] == [{"a": 1}]
    backing["a"] = 2
    assert entries[0]["value"] == [{"a": 1}]


def test_snapshot_redacts_cyclic_sequence():
    cyclic = []
    cyclic.append(cyclic)
    values = {"cyclic": cyclic, "ok": {"n": 1}}
    entries = project_snapshot(
        values, disclosure_policy=_show_all
    ).as_dict()["entries"]
    by_path = {tuple(e["path"]): e for e in entries}
    edge = by_path[("cyclic",)]
    assert edge["type"] == "redacted"
    assert "value" not in edge
    sibling = by_path[("ok", "n")]
    assert sibling["type"] != "redacted"


def test_snapshot_redacts_only_active_mapping_edge():
    shared = {"leaf": 1}
    ancestor = {"shared": shared}
    ancestor["self"] = ancestor
    values = {"root": ancestor, "alias": shared}
    entries = project_snapshot(
        values, disclosure_policy=_show_all
    ).as_dict()["entries"]
    redacted = [e for e in entries if e["type"] == "redacted"]
    assert len(redacted) == 1
    assert redacted[0]["path"] == ["root", "self"]
    assert "value" not in redacted[0]

    exact = project_snapshot(
        values, selector=("root", "self"), disclosure_policy=_show_all
    ).as_dict()["entries"]
    assert len(exact) == 1
    assert exact[0]["path"] == ["root", "self"]
    assert exact[0]["type"] == "redacted"

    deeper = project_snapshot(
        values, selector=("root", "self", "shared"), disclosure_policy=_show_all
    ).as_dict()["entries"]
    assert deeper == []

    by_path = {tuple(e["path"]): e for e in entries}
    assert by_path[("root", "shared", "leaf")]["value"] == 1
    assert by_path[("alias", "leaf")]["value"] == 1


def _redact_secrets(path, value):
    if path and path[-1] == "secret":
        return "redact"
    return "show"


class TestDeferredFileProvenance:
    def test_file_beats_args_kwargs_in_provenance(self, tmp_path):
        cfg_file = tmp_path / "app.toml"
        cfg_file.write_text('mode = "file"\n')
        cfg = Config(
            defaults={"mode": "default"},
            file_path=str(cfg_file),
            track_provenance=True,
            mode="argument",
            load_dotenv_file=False,
            prefix="TESTAPP",
        )
        assert cfg["mode"] == "file"
        entry = cfg.provenance("mode")
        assert entry is not None
        assert entry.source.startswith("file:")
        chain = [e.source for e in cfg.provenance_history("mode")]
        # Both args and file are legitimate contributors, but the file wins.
        assert chain[0] == "defaults"
        assert "args_kwargs" in chain
        assert chain[-1].startswith("file:")

    def test_args_kwargs_recorded_when_file_absent(self, tmp_path):
        cfg = Config(
            defaults={"mode": "default"},
            track_provenance=True,
            mode="argument",
            load_dotenv_file=False,
            prefix="TESTAPP",
        )
        assert cfg["mode"] == "argument"
        assert cfg.provenance("mode").source == "args_kwargs"

    def test_env_still_wins_over_file(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "app.toml"
        cfg_file.write_text('mode = "file"\n')
        monkeypatch.setenv("TESTAPP_MODE", "env")
        cfg = Config(
            defaults={"mode": "default"},
            file_path=str(cfg_file),
            track_provenance=True,
            prefix="TESTAPP",
        )
        assert cfg["mode"] == "env"
        assert cfg.provenance("mode").source.startswith("env:")

    def test_value_merge_shape_change_preserved(self, tmp_path):
        base = tmp_path / "base.toml"
        base.write_text('[a]\nx = 1\ny = 2\n')
        override = tmp_path / "override.toml"
        override.write_text("a = 7\n")
        cfg = Config(
            file_paths=[str(base), str(override)],
            track_provenance=True,
            load_dotenv_file=False,
            prefix="TESTAPP",
        )
        # File-to-file then file-to-base shape change: scalar replaces dict.
        assert cfg["a"] == 7


class TestProjectSnapshot:
    def test_schema_and_digest(self):
        view = project_snapshot(
            {"a": 1, "b": {"c": "x"}}, disclosure_policy=_show_all
        )
        data = view.as_dict()
        assert data["schema"] == SNAPSHOT_SCHEMA == "confy.snapshot.v1"
        assert data["provenance_available"] is False
        assert data["digest"] == view.digest
        assert len(data["digest"]) == 64

    def test_rows_and_leaf_order(self):
        view = project_snapshot(
            {"b": 2, "a": 1, "nested": {"z": True}}, disclosure_policy=_show_all
        )
        rows = view.as_dict()["entries"]
        assert [tuple(r["path"]) for r in rows] == [
            ("a",),
            ("b",),
            ("nested", "z"),
        ]
        assert rows[0]["type"] == "number"
        assert rows[0]["value"] == 1
        assert rows[0]["winner"] is None
        assert rows[0]["overrides"] == []
        assert rows[2]["type"] == "boolean"

    def test_empty_containers_and_null(self):
        view = project_snapshot(
            {"empty": {}, "nil": None}, disclosure_policy=_show_all
        )
        rows = {tuple(r["path"]): r for r in view.as_dict()["entries"]}
        assert rows[("empty",)]["value"] == {}
        assert rows[("empty",)]["type"] == "object"
        assert rows[("nil",)]["type"] == "null"
        assert rows[("nil",)]["value"] is None

    def test_selector_unknown_and_nested(self):
        values = {"a": {"b": 1}}
        assert project_snapshot(values, selector=("x",), disclosure_policy=_show_all).as_dict()["entries"] == []
        view = project_snapshot(values, selector=("a",), disclosure_policy=_show_all)
        # Full row paths include the requested selector.
        assert [tuple(r["path"]) for r in view.as_dict()["entries"]] == [("a", "b")]

    def test_omitted_ancestor_hides_selected_descendant(self):
        # The selector targets a leaf, but its ancestor is omitted: the
        # hidden parent boundary must prevent disclosure.
        view = project_snapshot(
            {"a": {"b": 1}},
            selector=("a", "b"),
            disclosure_policy=lambda p, v: "omit" if p == ("a",) else "show",
        )
        assert view.as_dict()["entries"] == []

    def test_redacted_ancestor_hides_selected_descendant(self):
        view = project_snapshot(
            {"a": {"b": 1}},
            selector=("a", "b"),
            disclosure_policy=lambda p, v: "redact" if p == ("a",) else "show",
        )
        assert view.as_dict()["entries"] == []

    def test_selector_empty_mapping_is_leaf(self):
        view = project_snapshot(
            {"a": {"b": {}}}, selector=("a", "b"), disclosure_policy=_show_all
        )
        rows = view.as_dict()["entries"]
        assert len(rows) == 1
        assert rows[0]["path"] == ["a", "b"]
        assert rows[0]["type"] == "object"
        assert rows[0]["value"] == {}

    def test_omit_stops_descendants(self):
        view = project_snapshot(
            {"a": {"secret": 1, "b": 2}, "c": 3},
            disclosure_policy=lambda p, v: "omit" if p == ("a",) else "show",
        )
        paths = [tuple(r["path"]) for r in view.as_dict()["entries"]]
        # Non-empty mappings are containers, not rows; leaves only.
        assert paths == [("c",)]

    def test_redact_stops_descendants_and_leaks_nothing(self):
        view = project_snapshot(
            {"a": {"secret": 1, "b": 2}},
            disclosure_policy=lambda p, v: "redact" if p == ("a",) else "show",
        )
        rows = view.as_dict()["entries"]
        assert len(rows) == 1
        assert rows[0]["type"] == "redacted"
        assert "value" not in rows[0]
        assert "secret" not in json.dumps(view.to_json())

    def test_non_json_object_not_stringified(self):
        class Opaque:
            def __repr__(self):
                return "OPAQUE"

        view = project_snapshot({"obj": Opaque()}, disclosure_policy=_show_all)
        rows = view.as_dict()["entries"]
        assert len(rows) == 1
        assert rows[0]["type"] == "redacted"
        assert "value" not in rows[0]
        assert "OPAQUE" not in view.to_json()

    def test_sequence_is_single_value(self):
        view = project_snapshot(
            {"items": [1, {"x": 2}]}, disclosure_policy=_show_all
        )
        rows = view.as_dict()["entries"]
        assert len(rows) == 1
        assert rows[0]["type"] == "array"
        assert rows[0]["value"] == [1, {"x": 2}]

    def test_literal_dots_preserved(self):
        view = project_snapshot({"a.b": 1}, disclosure_policy=_show_all)
        assert view.as_dict()["entries"][0]["path"] == ["a.b"]

    def test_history_and_layer_normalization(self):
        sources = ["defaults", "file:/etc/secret.conf"]
        view = project_snapshot(
            {"mode": "file"},
            disclosure_policy=_show_all,
            history=lambda path: sources,
        )
        row = view.as_dict()["entries"][0]
        assert row["winner"] == {"layer": "file"}
        assert row["overrides"] == [{"layer": "defaults"}]
        assert view.as_dict()["provenance_available"] is True
        assert "/etc/secret.conf" not in view.to_json()

    def test_history_ending_in_env_makes_env_winner(self):
        view = project_snapshot(
            {"mode": "env"},
            disclosure_policy=_show_all,
            history=lambda path: ["defaults", "file:/etc/app.conf", "env:TESTAPP_MODE"],
        )
        row = view.as_dict()["entries"][0]
        assert row["winner"] == {"layer": "env"}
        assert row["overrides"] == [
            {"layer": "defaults"},
            {"layer": "file"},
        ]
        assert "TESTAPP_MODE" not in view.to_json()

    def test_unknown_layer(self):
        view = project_snapshot(
            {"mode": 1},
            disclosure_policy=_show_all,
            history=lambda path: ["totally_custom:xyz"],
        )
        assert view.as_dict()["entries"][0]["winner"] == {"layer": "unknown"}

    def test_source_labeler(self):
        view = project_snapshot(
            {"mode": 1},
            disclosure_policy=_show_all,
            history=lambda path: ["file:/etc/secret.conf"],
            source_labeler=lambda raw: "alias-" + raw.split(":")[0],
        )
        assert view.as_dict()["entries"][0]["winner"]["label"] == "alias-file"

    def test_labeler_none_drops_label(self):
        view = project_snapshot(
            {"mode": 1},
            disclosure_policy=_show_all,
            history=lambda path: ["file:/etc/secret.conf"],
            source_labeler=lambda raw: None,
        )
        assert "label" not in view.as_dict()["entries"][0]["winner"]

    def test_immutability_against_source_and_dict_edits(self):
        values = {"a": {"b": 1}}
        view = project_snapshot(values, disclosure_policy=_show_all)
        values["a"]["b"] = 999
        dumped = view.as_dict()
        dumped["entries"][0]["value"] = 42
        dumped["entries"].clear()
        # The view is a frozen dataclass over an immutable canonical string.
        import dataclasses

        assert dataclasses.is_dataclass(view)
        with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
            view.schema = "other"
        assert view.as_dict()["entries"][0]["value"] == 1
        # as_dict parses into fresh objects on every call.
        assert view.as_dict()["entries"] is not view.as_dict()["entries"]
        assert view.entries is not view.entries
        assert view.to_json() == json.dumps(
            view.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    def test_digest_excludes_redacted_values(self):
        values = {"mode": "file", "secret": "hunter2"}
        full = project_snapshot(values, disclosure_policy=_show_all)
        redacted = project_snapshot(values, disclosure_policy=_redact_secrets)
        assert full.digest != redacted.digest
        # Redaction must not influence exposed bytes either.
        assert "hunter2" not in redacted.to_json()


class TestConfigSnapshotView:
    def test_snapshot_view_delegates_with_provenance(self, tmp_path):
        cfg_file = tmp_path / "app.toml"
        cfg_file.write_text('mode = "file"\nhost = "db.example"\n')
        cfg = Config(
            defaults={"mode": "default", "host": "localhost"},
            file_path=str(cfg_file),
            track_provenance=True,
        )
        view = cfg.snapshot_view(disclosure_policy=_show_all)
        rows = {tuple(r["path"]): r for r in view.as_dict()["entries"]}
        assert rows[("mode",)]["winner"] == {"layer": "file"}
        assert rows[("mode",)]["value"] == "file"
        assert rows[("host",)]["winner"]["layer"] == "file"
        assert view.as_dict()["provenance_available"] is True

    def test_snapshot_view_selector(self, tmp_path):
        cfg = Config(defaults={"db": {"host": "h", "port": 5432}})
        view = cfg.snapshot_view(
            selector=("db",), disclosure_policy=_show_all
        )
        paths = [tuple(r["path"]) for r in view.as_dict()["entries"]]
        assert paths == [("db", "host"), ("db", "port")]

    def test_snapshot_view_unknown_selector(self):
        cfg = Config(defaults={"a": 1})
        view = cfg.snapshot_view(
            selector=("missing",), disclosure_policy=_show_all
        )
        assert view.as_dict()["entries"] == []

    def test_snapshot_view_no_provenance(self):
        cfg = Config(defaults={"a": 1})
        view = cfg.snapshot_view(disclosure_policy=_show_all)
        assert view.as_dict()["provenance_available"] is False

    def test_snapshot_view_avoids_stale_provenance(self, tmp_path):
        cfg_file = tmp_path / "app.toml"
        cfg_file.write_text('mode = "file"\n')
        cfg = Config(
            defaults={"mode": "default"},
            file_path=str(cfg_file),
            track_provenance=True,
        )
        cfg["mode"] = "mutated"
        view = cfg.snapshot_view(disclosure_policy=_show_all)
        row = [r for r in view.as_dict()["entries"] if r["path"] == ["mode"]][0]
        assert row["winner"] is None

    def test_snapshot_view_avoids_ambiguous_literal_dot(self):
        cfg = Config(defaults={"a.b": 1})
        view = cfg.snapshot_view(disclosure_policy=_show_all)
        row = [r for r in view.as_dict()["entries"] if r["path"] == ["a.b"]][0]
        assert row["winner"] is None

    def test_snapshot_view_independent_of_source_mutation(self, tmp_path):
        cfg = Config(defaults={"a": {"b": 1}})
        view = cfg.snapshot_view(disclosure_policy=_show_all)
        cfg["a"]["b"] = 999
        assert view.as_dict()["entries"][0]["value"] == 1

    def test_snapshot_view_to_json_matches_as_dict(self, tmp_path):
        cfg = Config(defaults={"a": 1})
        view = cfg.snapshot_view(disclosure_policy=_show_all)
        assert json.loads(view.to_json()) == view.as_dict()

    def test_snapshot_view_nested_path_with_literal_dot_file_key(self, tmp_path):
        cfg_file = tmp_path / "app.toml"
        cfg_file.write_text('"a.b" = 1\n')
        cfg = Config(
            defaults={"a": {"b": 1}},
            file_path=str(cfg_file),
            track_provenance=True,
        )
        view = cfg.snapshot_view(("a", "b"), disclosure_policy=_show_all)
        row = [r for r in view.as_dict()["entries"] if r["path"] == ["a", "b"]][0]
        assert row["value"] == 1
        assert row["winner"] is None
