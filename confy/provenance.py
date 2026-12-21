# confy/provenance.py
"""
confy.provenance
----------------

Optional provenance tracking for configuration values.

When enabled via ``Config(track_provenance=True)``, every ``deep_merge()``
call records which source set each key's final value. This enables
debugging "why is this value X?" by tracing the merge chain.

Thread-safety:
    - ``ProvenanceStore`` writes only during ``Config.__init__`` (single-threaded).
    - Reads (via ``get``, ``get_history``, ``all_entries``) are concurrent-safe
      because ``ProvenanceEntry`` is a frozen dataclass and dict reads are atomic in CPython.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

# --- Safe Effective-Configuration Snapshot Export (confy.snapshot.v1) ---

#: Versioned schema identifier emitted by :func:`project_snapshot` and
#: :meth:`confy.loader.Config.snapshot_view`.
SNAPSHOT_SCHEMA = "confy.snapshot.v1"

#: Source categories recognized by the built-in source normalizer. Any raw
#: source string whose prefix is not listed here is reported as ``"unknown"``.
#: Raw environment names, namespaces and filenames are never emitted.
RECOGNIZED_SOURCE_LAYERS = frozenset(
    {
        "app_defaults",
        "defaults",
        "args_kwargs",
        "file",
        "dotenv",
        "env",
        "overrides_dict",
        "default",
        "workspace",
        "user",
        "cli",
    }
)

_MISSING = object()


def normalize_source_descriptor(raw_source: Any) -> dict[str, str]:
    """Normalize a raw provenance source string into a safe descriptor.

    The built-in descriptor is ``{"layer": <category or "unknown">}``. Only the
    fixed category prefix is exposed — raw environment variable names,
    namespaces and filenames are never included.
    """
    if isinstance(raw_source, str) and raw_source:
        layer = raw_source.split(":", 1)[0]
        if layer not in RECOGNIZED_SOURCE_LAYERS:
            layer = "unknown"
    else:
        layer = "unknown"
    return {"layer": layer}


def _json_type_name(value: Any) -> str:
    """Map a Python value to its JSON type name."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "redacted"


class _UnsupportedJSONValue(Exception):
    """Raised internally when a value cannot be projected to JSON."""


def _to_json_value(value: Any, ancestry: frozenset[int]) -> Any:
    """Project ``value`` to an ordinary, detached JSON-compatible structure.

    Read-only mappings (e.g. ``MappingProxyType``) and other ``Mapping``
    instances become plain ``dict`` objects, sequences become plain ``list``
    objects, and every nested container is rebuilt so nothing is shared with
    the caller. Unsupported leaves (non-JSON runtime objects, non-finite
    numbers, non-string mapping keys) and cyclic structures raise
    :class:`_UnsupportedJSONValue` instead of crashing or recursing forever.
    ``ancestry`` holds ``id()`` markers of containers on the active path only,
    so shared acyclic subtrees still project at every path.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _UnsupportedJSONValue("non-finite number")
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        marker = id(value)
        if marker in ancestry:
            raise _UnsupportedJSONValue("cyclic sequence")
        ancestry = ancestry | {marker}
        return [_to_json_value(item, ancestry) for item in value]
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in ancestry:
            raise _UnsupportedJSONValue("cyclic mapping")
        ancestry = ancestry | {marker}
        projected: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _UnsupportedJSONValue("non-string mapping key")
            projected[key] = _to_json_value(item, ancestry)
        return projected
    raise _UnsupportedJSONValue("unsupported runtime object")


def _source_descriptors(
    path: tuple[str, ...],
    history: Callable[[tuple[str, ...]], Sequence[str]] | None,
    source_labeler: Callable[[str], str | None] | None,
) -> list[dict[str, str]]:
    """Build ordered normalized source descriptors for a leaf path."""
    if history is None:
        return []
    try:
        raw_sources = tuple(history(path) or ())
    except Exception:
        return []
    descriptors: list[dict[str, str]] = []
    for raw in raw_sources:
        descriptor = normalize_source_descriptor(raw)
        if source_labeler is not None:
            try:
                label = source_labeler(raw)
            except Exception:
                label = None
            if isinstance(label, str) and label:
                descriptor["label"] = label
        descriptors.append(descriptor)
    return descriptors


@dataclass(frozen=True)
class SnapshotView:
    """Immutable view over a projected effective-configuration snapshot.

    The instance is a frozen dataclass holding an immutable canonical JSON
    string; ``as_dict()``/``to_json()`` parse from that string into fresh
    objects, so mutating the result (or the source configuration afterwards)
    never affects this view. ``digest`` is the SHA-256 of the canonical UTF-8
    JSON of the public fields excluding ``digest`` itself.
    """

    schema: str
    provenance_available: bool
    _canonical: str = field(repr=False)
    digest: str = ""

    @classmethod
    def create(
        cls,
        entries: Sequence[dict[str, Any]],
        provenance_available: bool,
    ) -> "SnapshotView":
        """Build a view from snapshot rows via their canonical JSON form."""
        canonical = json.dumps(
            {
                "schema": SNAPSHOT_SCHEMA,
                "provenance_available": bool(provenance_available),
                "entries": list(entries),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return cls(
            schema=SNAPSHOT_SCHEMA,
            provenance_available=bool(provenance_available),
            _canonical=canonical,
            digest=digest,
        )

    @property
    def entries(self) -> list[dict[str, Any]]:
        """Detached, freshly-parsed entry rows (safe to mutate)."""
        return json.loads(self._canonical)["entries"]

    def as_dict(self) -> dict[str, Any]:
        """Return a fresh mutable dict of the public snapshot fields."""
        data = json.loads(self._canonical)
        data["digest"] = self.digest
        return data

    def to_json(self) -> str:
        """Return the snapshot serialized as canonical JSON text."""
        return json.dumps(
            self.as_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def __repr__(self) -> str:
        return (
            f"SnapshotView(schema={self.schema!r}, "
            f"digest={self.digest!r})"
        )


def project_snapshot(
    values: Mapping[str, Any],
    selector: tuple[str, ...] = (),
    *,
    disclosure_policy: Callable[[tuple[str, ...], Any], str],
    source_labeler: Callable[[str], str | None] | None = None,
    history: Callable[[tuple[str, ...]], Sequence[str]] | None = None,
) -> SnapshotView:
    """Project an already-resolved mapping into a safe snapshot view.

    Args:
        values: An already-resolved (effective) mapping. It is never mutated;
            the projection is independent of later edits to it.
        selector: Tuple of literal string mapping key components. Empty means
            the root. Unknown keys yield an empty ``entries`` list.
        disclosure_policy: Callable ``(path_tuple, value) -> "show" |
            "redact" | "omit"``. A parent mapping decision of ``omit`` or
            ``redact`` stops discovery of descendants.
        source_labeler: Optional trusted callable returning a caller-supplied
            safe alias (or ``None``) added to source descriptors as ``label``.
        history: Optional callable ``(path_tuple) -> oldest-to-newest raw
            source strings`` for a leaf.

    Returns:
        An immutable :class:`SnapshotView` with ``as_dict()`` and ``to_json()``.
        Values are exposed only when the policy explicitly admitted the row and
        the value is JSON-safe; non-JSON runtime objects are never serialized
        via ``repr``/``str``.
    """
    if not isinstance(selector, tuple) or not all(
        isinstance(component, str) for component in selector
    ):
        raise TypeError("selector must be a tuple of literal string key components")

    # Descend through the selector, keeping the full path starting at the
    # requested selector. Each ancestor must be *exactly* "show"; any other
    # ancestor decision ("omit"/"redact" or unrecognized) fails closed and
    # hides the selected descendant. Missing components are resolved with
    # literal indexing (never membership tests, whose semantics can differ),
    # and a missing component yields an empty entries list.
    node: Any = values
    ancestry: set[int] = set()
    for depth, component in enumerate(selector):
        if not isinstance(node, Mapping) or id(node) in ancestry:
            # Fail closed without disclosing or echoing caller-supplied
            # values; a selector may not descend through a mapping that is
            # already on the active path (the cyclic edge a full projection
            # redacts).
            node = _MISSING
            break
        if disclosure_policy(selector[:depth], node) != "show":
            # Fail closed without disclosing or echoing caller-supplied values.
            node = _MISSING
            break
        ancestry.add(id(node))
        try:
            node = node[component]
        except KeyError:
            node = _MISSING
            break

    entries: list[dict[str, Any]] = []
    if node is not _MISSING:
        _project_node(
            node,
            selector,
            disclosure_policy,
            history,
            source_labeler,
            entries,
            frozenset(ancestry),
        )
    return SnapshotView.create(entries, provenance_available=history is not None)


def _project_node(
    node: Any,
    path: tuple[str, ...],
    disclosure_policy: Callable[[tuple[str, ...], Any], str],
    history: Callable[[tuple[str, ...]], Sequence[str]] | None,
    source_labeler: Callable[[str], str | None] | None,
    entries: list[dict[str, Any]],
    ancestry: frozenset[int] = frozenset(),
) -> None:
    """Recursively project one node, honoring the disclosure policy.

    ``ancestry`` holds ``id()`` markers of the mapping containers on the
    active descent path, used to redact cyclic edges without losing ordinary
    sibling rows.
    """
    decision = disclosure_policy(path, node)
    if decision == "omit":
        return
    if decision not in ("show", "redact"):
        # Unrecognized decisions fail closed: the row is simply omitted,
        # without raising or interpolating the caller-supplied value.
        return
    if isinstance(node, Mapping) and id(node) in ancestry:
        # Cyclic edge (this mapping is already on the active descent path):
        # honor the policy above ("omit" stays omitted), then redact the
        # edge without interpolating the value.
        entries.append(_snapshot_row(path, "redacted", history, source_labeler))
        return
    if decision == "redact":
        entries.append(_snapshot_row(path, "redacted", history, source_labeler))
        return

    if isinstance(node, Mapping):
        if not node:
            # An empty mapping is a leaf: preserve it as an empty object row.
            entries.append(
                _snapshot_row(
                    path,
                    "object",
                    history,
                    source_labeler,
                    value={},
                )
            )
            return
        # Non-empty mappings are containers: recurse into literal string keys
        # only (never stringify other key types) without emitting a row for
        # the contentless mapping itself. Cyclic edges are detected inside the
        # recursive call, so ordinary siblings remain available.
        child_ancestry = ancestry | {id(node)}
        for key in sorted(k for k in node.keys() if isinstance(k, str)):
            _project_node(
                node[key],
                path + (key,),
                disclosure_policy,
                history,
                source_labeler,
                entries,
                child_ancestry,
            )
        return

    # Non-mapping leaf (sequences are ordered single values).
    try:
        # ``_to_json_value`` never shares containers with the caller, so the
        # projected structure is already a detached ordinary-JSON value.
        projected = _to_json_value(node, frozenset())
    except _UnsupportedJSONValue:
        # Never serialize unknown/non-JSON runtime objects, non-finite numbers
        # or cyclic values by stringification; the whole sequence is one
        # approved value, so it redacts as a unit.
        entries.append(_snapshot_row(path, "redacted", history, source_labeler))
        return
    entries.append(
        _snapshot_row(
            path,
            _json_type_name(node),
            history,
            source_labeler,
            value=projected,
        )
    )


def _snapshot_row(
    path: tuple[str, ...],
    type_name: str,
    history: Callable[[tuple[str, ...]], Sequence[str]] | None,
    source_labeler: Callable[[str], str | None] | None,
    value: Any = _MISSING,
) -> dict[str, Any]:
    """Build one immutable snapshot row."""
    descriptors = _source_descriptors(path, history, source_labeler)
    row: dict[str, Any] = {
        "path": list(path),
        "type": type_name,
        "winner": descriptors[-1] if descriptors else None,
        "overrides": descriptors[:-1],
    }
    if value is not _MISSING:
        row["value"] = value
    return row


@dataclass(frozen=True)
class ProvenanceEntry:
    """Records the origin of a single config value.

    Attributes:
        value: The value that was set.
        source: Where it came from. Format examples:
            ``"app_defaults:semantiscan"``
            ``"defaults"``
            ``"file:/home/user/.config/llmcore/config.toml"``
            ``"env:LLMCORE_PROVIDERS__OPENAI__API_KEY"``
            ``"overrides_dict"``
        key: The full dot-notation key path (e.g., ``"semantiscan.chunking.chunk_size"``).
    """

    value: Any
    source: str
    key: str

    def __repr__(self) -> str:
        return f"{self.key} = {self.value!r}  \u2190 {self.source}"


@dataclass
class ProvenanceStore:
    """Stores provenance information for all config keys.

    Tracks both the current (winning) provenance entry for each key and
    the full history of overrides, enabling inspection of the complete
    merge chain.

    Attributes:
        _entries: Current (final) provenance for each key.
        _history: Previous provenance entries for keys that were overridden.
    """

    _entries: dict[str, ProvenanceEntry] = field(default_factory=dict)
    _history: dict[str, list[ProvenanceEntry]] = field(default_factory=dict)

    def record(self, key: str, value: Any, source: str) -> None:
        """Record that a key was set to a value from a source.

        If the key already has an entry, the previous entry is moved
        to history (showing the chain of overrides).

        Args:
            key: Dot-notation key path (e.g., ``"database.host"``).
            value: The value being set.
            source: Source label (e.g., ``"file:config.toml"``).
        """
        entry = ProvenanceEntry(value=value, source=source, key=key)

        if key in self._entries:
            # Move current to history before replacing
            if key not in self._history:
                self._history[key] = []
            self._history[key].append(self._entries[key])

        self._entries[key] = entry

    def get(self, key: str) -> ProvenanceEntry | None:
        """Get the current provenance for a key.

        Args:
            key: Dot-notation key path.

        Returns:
            The current ``ProvenanceEntry``, or ``None`` if not tracked.
        """
        return self._entries.get(key)

    def get_history(self, key: str) -> list[ProvenanceEntry]:
        """Get the full override history for a key (oldest first).

        Returns all entries from the first set through to the current
        (winning) value.

        Args:
            key: Dot-notation key path.

        Returns:
            List of ``ProvenanceEntry`` from first set to current value.
            Empty list if key was never recorded.
        """
        history = list(self._history.get(key, []))
        current = self._entries.get(key)
        if current:
            history.append(current)
        return history

    def all_entries(self) -> dict[str, ProvenanceEntry]:
        """Get all current provenance entries.

        Returns:
            Shallow copy of the entries dict mapping key paths to their
            current ``ProvenanceEntry``.
        """
        return dict(self._entries)

    def sources_summary(self) -> dict[str, int]:
        """Count how many keys came from each source category.

        Groups by the prefix before the first ``:``. For example,
        ``"file:/path/to/config.toml"`` groups under ``"file"``.

        Returns:
            Dict mapping source categories to key counts.
        """
        counts: dict[str, int] = {}
        for entry in self._entries.values():
            base_source = entry.source.split(":")[0]
            counts[base_source] = counts.get(base_source, 0) + 1
        return counts
