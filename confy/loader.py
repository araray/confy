# confy/loader.py
"""
confy.loader
------------

Core configuration loader using dictionary inheritance for robust attribute access.
Supports loading from defaults, JSON/TOML files, .env files, environment
variables, and override dictionaries.
Requires Python 3.10+.

Environment Variable Mapping Rules:
- After removing the optional prefix (e.g., `MYAPP_`), the remaining variable name
  is converted to lowercase.
- Single underscores (`_`) are typically converted to dots (`.`) to create nested keys
  (e.g., `DATABASE_HOST` -> `database.host`).
- Double underscores (`__`) are converted to a single underscore (`_`) within the key name,
  allowing underscores in the final configuration keys
  (e.g., `FEATURE_FLAGS__BETA_FEATURE` -> `feature_flags.beta_feature` if `feature_flags` exists,
  or `FEATURE__FLAG_NAME` -> `feature.flag_name`).
- The remapping logic attempts to match the resulting key structure against the
  existing keys in defaults and config files to ensure overrides land correctly.
  See `_remap_and_flatten_env_data` for detailed logic.
"""

import copy  # For deepcopy
import json
import logging
import os
from collections.abc import Mapping, MutableSequence, Sequence
from pathlib import Path
from typing import Any, Union
from typing import Callable as _Callable

# Use tomli for reading TOML (works for Python 3.10+)
try:
    import tomli
except ImportError:
    try:
        import tomllib as tomli  # Python 3.11+
    except ImportError:
        tomli = None

# Import load_dotenv from python-dotenv
try:
    from dotenv import dotenv_values, find_dotenv, load_dotenv
except ImportError:
    load_dotenv, find_dotenv, dotenv_values = None, None, None

from .exceptions import MissingMandatoryConfig, RequiredConfigFileError
from .provenance import ProvenanceEntry, ProvenanceStore
from .provenance import SnapshotView as _SnapshotView
from .provenance import project_snapshot as _project_snapshot

# Sentinel: a provenance key path that cannot be resolved against the
# effective configuration (or does not match its recorded value).
_PROVENANCE_PATH_UNRESOLVED = object()

log = logging.getLogger(__name__)  # Logger for confy loader

#: Variables confy put into ``os.environ`` from a .env file, by file, with the value it set.
#: A later load of the same file refreshes or withdraws them, as long as nothing else changed
#: them since; a variable set by anyone else is never touched.
_DOTENV_INJECTED: dict[str, dict[str, str]] = {}

# --- Helper Functions ---


def deep_merge(
    base: dict[str, Any],
    updates: dict[str, Any],
    _source: str | None = None,
    _provenance: Any | None = None,
    _key_prefix: str = "",
) -> dict[str, Any]:
    """
    Recursively merge the `updates` dictionary into the `base` dictionary.

    - Creates a deep copy of `base` to avoid modifying the original.
    - Iterates through `updates`:
        - If a key exists in `base` and BOTH corresponding values are DICTIONARIES
          (including dict subclasses like Config), it merges them recursively.
        - Otherwise (key not in `base`, or either value is not a dictionary -
          e.g., list, bool, int, str), the value from `updates` completely
          overwrites the value in `base`.

    Args:
        base: The base dictionary (or Config object).
        updates: The dictionary with updates to merge into `base`.
        _source: Source label for provenance tracking (e.g., ``"file:config.toml"``).
            Ignored when ``_provenance`` is None.
        _provenance: A ``ProvenanceStore`` instance to record value origins.
            Pass ``None`` to disable tracking (default).
        _key_prefix: Internal — dot-notation prefix for recursive tracking.
            Callers should not set this.

    Returns:
        A new dictionary representing the merged result.
    """
    # Start with a deep copy of 'base'.
    merged = copy.deepcopy(base)

    for key, value_updates in updates.items():
        full_key = f"{_key_prefix}.{key}" if _key_prefix else key
        value_base = merged.get(key)

        # Check if both values are dictionary-like (standard dict or Config)
        # Use isinstance to handle dict subclasses correctly.
        is_dict_like_base = isinstance(value_base, dict)
        is_dict_like_updates = isinstance(value_updates, dict)

        if is_dict_like_base and is_dict_like_updates:
            # Both are dictionary-like, merge recursively
            merged[key] = deep_merge(
                value_base, value_updates, _source, _provenance, full_key
            )
        else:
            # If either value is not a dictionary (e.g., list, bool, int, str),
            # or the key is new in 'updates', the value from `updates` overwrites.
            # Ensure Config objects from updates are preserved, not just deepcopied
            if isinstance(value_updates, Config):
                merged[key] = value_updates  # Assign Config object directly
            else:
                merged[key] = copy.deepcopy(value_updates)
            # Record provenance if tracking is enabled
            if _provenance is not None and _source is not None:
                if isinstance(value_updates, dict):
                    # New dict subtree: record each leaf recursively
                    _record_provenance_leaves(
                        _provenance, value_updates, _source, full_key
                    )
                else:
                    _provenance.record(full_key, value_updates, _source)

    return merged


def _record_provenance_leaves(
    store: Any,
    data: dict[str, Any],
    source: str,
    prefix: str,
) -> None:
    """Recursively record provenance for all leaf values in a dict.

    When a new dict subtree is introduced (base didn't have the key),
    we want to record each individual leaf rather than the whole dict.

    Args:
        store: ProvenanceStore instance.
        data: Dict to traverse.
        source: Source label.
        prefix: Dot-notation prefix for key paths.
    """
    for key, value in data.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            _record_provenance_leaves(store, value, source, full_key)
        else:
            store.record(full_key, value, source)


def _as_sequence_index(segment: str) -> int | None:
    """Return ``segment`` as a non-negative int index if it is all ASCII digits.

    Returns ``None`` for anything else (negative numbers, non-ASCII digits,
    empty strings, ...), meaning "this segment is not a list index".
    Helper for the additive list-index traversal in :func:`get_by_dot` /
    :func:`set_by_dot` (SF-2 v1).
    """
    if segment.isascii() and segment.isdigit():
        return int(segment)
    return None


def _is_indexable_sequence(node: Any) -> bool:
    """True if ``node`` is a sequence that dot-path *read* traversal may index.

    Strings/bytes are sequences but are never treated as traversable
    containers; mappings (including :class:`Config`) always use key lookup
    instead, so a dict with a string key ``"0"`` behaves exactly as before.
    """
    return isinstance(node, Sequence) and not isinstance(
        node, (str, bytes, bytearray, Mapping)
    )


def _is_mutable_sequence(node: Any) -> bool:
    """True if ``node`` is a sequence that dot-path *write* traversal may index.

    Writes are restricted to mutable sequences (e.g. ``list``); immutable
    sequences such as tuples keep the pre-existing :func:`set_by_dot`
    behavior (overwrite-with-dict or raise, depending on ``create_missing``).
    """
    return isinstance(node, MutableSequence) and not isinstance(
        node, (str, bytes, bytearray, Mapping)
    )


def set_by_dot(
    cfg: Union[dict[str, Any], "Config"],
    key: str,
    value: Any,
    create_missing: bool = True,
):
    """
    Set a nested dictionary value using a dot-notated key string.

    Works on both standard dicts and Config objects.
    Creates intermediate dictionaries along the path if they do not exist,
    unless create_missing is False. If a part of the path exists but is not a
    dictionary, it will be overwritten with a new dictionary (a warning will
    be logged) only if create_missing is True.

    List-index traversal (additive, SF-2 v1):
        When the current node is a mutable sequence (e.g. ``list`` — not
        ``str``/``bytes``/dict) and the corresponding path segment is all
        ASCII digits, the segment is used as a list index. Dict lookup always
        wins on dicts: a dict with the string key ``"0"`` behaves exactly as
        before. Assignment only targets an EXISTING list index — lists are
        NEVER grown or created, even when ``create_missing`` is True; an
        out-of-range index raises ``KeyError``. Immutable sequences (tuples)
        are not written through and keep the pre-existing behavior.

    Args:
        cfg: The dictionary or Config object to modify.
        key: The dot-notation string representing the path (e.g., "database.host").
        value: The value to set at the specified path.
        create_missing: If True, create intermediate dicts. If False, raise
                        KeyError or TypeError if the path is invalid. Note
                        that list elements are never created either way.

    Raises:
        KeyError: If a key part is not found and create_missing is False, or
                  if a list-index segment is out of range (lists never grow).
        TypeError: If a path segment is not a dict and create_missing is
                   False, or if a non-numeric segment is applied to a list.
    """
    parts = key.split(".")
    d = cfg  # Start traversal from the root dictionary/Config
    # Traverse the path up to the second-to-last part
    for i, p in enumerate(parts[:-1]):
        # --- Additive (SF-2 v1): the current container is a list ---
        # Reached only via list-index traversal (or a sequence root), so
        # existing dict-rooted access patterns never enter this branch.
        if _is_mutable_sequence(d):
            idx = _as_sequence_index(p)
            if idx is None:
                raise TypeError(
                    f"Path segment '{p}' in key '{key}' is not a valid list index "
                    f"(container is a {type(d).__name__})."
                )
            if idx >= len(d):
                raise KeyError(
                    f"List index '{p}' out of range in key '{key}' "
                    f"(set_by_dot never grows lists)"
                )
            current_val = d[idx]
            if isinstance(current_val, (dict, Config)) or (
                _is_mutable_sequence(current_val)
                and _as_sequence_index(parts[i + 1]) is not None
            ):
                d = current_val
                continue
            if not create_missing:
                raise TypeError(
                    f"Path segment '{p}' (type: {type(current_val).__name__}) in key '{key}' is not a dictionary."
                )
            # create_missing=True: replace the EXISTING element with a fresh
            # dict (mirrors the dict-container overwrite behavior below).
            log.warning(
                f"Warning: Overwriting non-dictionary list element at index {idx} in path '{key}' during set_by_dot."
            )
            new_dict = Config._from_mapping({}) if isinstance(cfg, Config) else {}
            d[idx] = new_dict
            d = new_dict
            continue

        current_val = d.get(p)  # Use .get() for safe access on both dict/Config

        # Additive (SF-2 v1): a list value is traversable (instead of being
        # overwritten/raised on) when the NEXT segment is all ASCII digits.
        if _is_mutable_sequence(current_val) and (
            _as_sequence_index(parts[i + 1]) is not None
        ):
            d = current_val
            continue

        if not isinstance(current_val, (dict, Config)):  # Check if it's dict-like
            if not create_missing:
                if p not in d:
                    raise KeyError(f"Path segment '{p}' not found in key '{key}'")
                else:
                    raise TypeError(
                        f"Path segment '{p}' (type: {type(current_val).__name__}) in key '{key}' is not a dictionary."
                    )
            # If create_missing is True:
            if p in d:
                log.warning(
                    f"Warning: Overwriting non-dictionary key '{p}' (type: {type(current_val).__name__}) in path '{key}' during set_by_dot."
                )
            # Create a new dictionary (or Config if target is Config)
            # Ensure we create the right type (dict or Config) based on the container
            new_dict = Config._from_mapping({}) if isinstance(d, Config) else {}
            d[p] = new_dict
            current_val = new_dict  # Update current_val to the newly created dict
        # Move deeper into the dictionary structure
        d = current_val  # Use current_val which is guaranteed to be a dict/Config here

    # Set the value at the final key part
    final_key = parts[-1]

    # --- Additive (SF-2 v1): the final container is a list ---
    if _is_mutable_sequence(d):
        idx = _as_sequence_index(final_key)
        if idx is None:
            raise TypeError(
                f"Final segment '{final_key}' in key '{key}' is not a valid list "
                f"index (container is a {type(d).__name__})."
            )
        if idx >= len(d):
            raise KeyError(
                f"List index '{final_key}' out of range in key '{key}' "
                f"(set_by_dot never grows lists)"
            )
        # Wrap dict values in Config when operating inside a Config tree so
        # chained dot-notation access keeps working (mirrors dict path below).
        if (
            isinstance(cfg, Config)
            and isinstance(value, dict)
            and not isinstance(value, Config)
        ):
            d[idx] = Config._from_mapping(value)
        else:
            d[idx] = value
        return

    if not create_missing and final_key not in d:
        # If the final key itself is missing and we are not creating.
        raise KeyError(f"Final key '{final_key}' not found in path '{key}'")

    # Wrap value if setting within a Config object and value is a dict
    if (
        isinstance(d, Config)
        and isinstance(value, dict)
        and not isinstance(value, Config)
    ):
        d[final_key] = Config._from_mapping(value)
    else:
        d[final_key] = value


def _force_set_by_dot(
    cfg: Union[dict[str, Any], "Config"],
    key: str,
    value: Any,
) -> None:
    """Dot-path set that always succeeds on a dict/Config root.

    This is the historical (pre-SF-2) :func:`set_by_dot` traversal with
    ``create_missing=True``: only dicts/Configs are traversable and ANY
    other intermediate value — scalar, list, tuple, ... — is clobbered
    with a fresh dict (a warning is logged).

    It exists as the fallback for the highest-precedence sources
    (explicit ``overrides_dict`` entries and environment variables):
    since SF-2 v1, :func:`set_by_dot` refuses list writes it cannot
    satisfy in place (e.g. a digit segment indexing a list out of range
    — lists never grow). Those sources must still win over earlier
    layers, so their callers fall back to this overwrite behavior
    instead of dropping the value.
    """
    parts = key.split(".")
    d = cfg
    for p in parts[:-1]:
        current_val = d.get(p)
        if not isinstance(current_val, (dict, Config)):
            if p in d:
                log.warning(
                    f"Warning: Overwriting non-dictionary key '{p}' (type: {type(current_val).__name__}) in path '{key}' during set_by_dot."
                )
            new_dict = Config._from_mapping({}) if isinstance(d, Config) else {}
            d[p] = new_dict
            current_val = new_dict
        d = current_val

    final_key = parts[-1]
    if (
        isinstance(d, Config)
        and isinstance(value, dict)
        and not isinstance(value, Config)
    ):
        d[final_key] = Config._from_mapping(value)
    else:
        d[final_key] = value


def get_by_dot(cfg: Union[Mapping[str, Any], "Config"], key: str) -> Any:
    """
    Retrieve a nested value from a Mapping (like dict or Config) using a dot-notated key.

    List-index traversal (additive, SF-2 v1):
        When the current node is a sequence (e.g. ``list``/``tuple`` — not
        ``str``/``bytes``/dict) and the corresponding path segment is all
        ASCII digits, the segment is used as a sequence index (e.g.
        ``"servers.0.host"``). Dict lookup always wins on dicts: a dict with
        the string key ``"0"`` behaves exactly as before. An out-of-range or
        unusable index behaves like a missing key (``KeyError``); a non-digit
        segment on a sequence still raises ``TypeError`` as before.

    Args:
        cfg: The dictionary or Config object to retrieve from.
        key: The dot-notation string representing the path (e.g., "database.host").

    Returns:
        The value found at the specified path.

    Raises:
        KeyError: If any part of the key path does not exist (including an
                  out-of-range list index).
        TypeError: If an attempt is made to access a key on a non-dictionary item
                   during path traversal (e.g., accessing "a.b" when "a" is an integer).
    """
    d = cfg  # Start traversal from the root
    parts = key.split(".")
    current_path_parts: list[
        str
    ] = []  # Keep track of the path traversed so far for error messages
    try:
        for i, p in enumerate(parts):
            current_path_parts.append(p)
            # Additive (SF-2 v1): list-index traversal. Sequences are never
            # Mappings, so dict access patterns are unaffected.
            if _is_indexable_sequence(d):
                idx = _as_sequence_index(p)
                if idx is not None:
                    if idx >= len(d):
                        # Same semantics as a missing dict key; formatted by
                        # the `except KeyError` handler below.
                        raise KeyError(p)
                    d = d[idx]
                    continue
                # Non-digit segment on a sequence: fall through to the
                # pre-existing TypeError below (unchanged behavior).
            # Ensure the current level 'd' is a dictionary-like object before indexing
            # Check Mapping for dicts, Config for Config objects
            if not isinstance(d, (Mapping, Config)):
                current_path = ".".join(
                    current_path_parts[:-1]
                )  # Path up to the error point
                raise TypeError(
                    f"Cannot access key '{p}' on non-dictionary item at path '{current_path}' (item type: {type(d).__name__})"
                )

            # Access the next level using standard item access (works for both dict and Config).
            # This will raise KeyError if 'p' is not in 'd'.
            d = d[p]

        # Return the final value after successful traversal
        return d
    except KeyError as e:
        # If a key is not found during traversal
        missing_part = (
            e.args[0]
            if e.args
            else current_path_parts[-1]
            if current_path_parts
            else key
        )  # Get the missing key from the exception or last part
        found_path = ".".join(
            current_path_parts[:-1]
        )  # The valid path leading up to the missing part
        raise KeyError(
            f"Key path '{key}' not found (missing part: '{missing_part}' at path '{found_path}')"
        ) from None
    except TypeError as e:
        # Catch other TypeErrors that might occur during access
        raise TypeError(f"Invalid access path '{key}': {e}") from e


def contains_dot(cfg: Union[Mapping[str, Any], "Config"], key: str) -> bool:
    """
    Return True if ``key`` resolves to a value in ``cfg``, without raising.

    Mirrors :func:`get_by_dot` traversal exactly (including the additive
    list-index segments, SF-2 v1): any ``KeyError`` or ``TypeError`` raised
    during traversal is reported as ``False`` instead of propagating. A key
    whose value is ``None`` is still reported as present.

    Args:
        cfg: The dictionary or Config object to check.
        key: The dot-notation string representing the path (e.g., "database.host").

    Returns:
        True if the full path resolves, False otherwise.
    """
    try:
        get_by_dot(cfg, key)
    except (KeyError, TypeError):
        return False
    return True


def _parse_value(raw_value: Any) -> Any:
    """
    Attempts to parse a string value into Python types (bool, int, float, JSON list/dict).

    Handles common string representations like 'true', 'false', 'null', numbers.
    Attempts JSON decoding for strings starting with '{', '[', or '"'.
    Falls back to the original string if no specific parsing rule applies.

    Args:
        raw_value: The value to parse. If not a string, it's returned directly.

    Returns:
        The parsed value (bool, int, float, list, dict, None) or the original value.
    """
    # If the input is not a string, return it as is.
    if not isinstance(raw_value, str):
        return raw_value

    stripped_val = raw_value.strip()
    # log.debug(f"DEBUG [_parse_value]: Attempting to parse '{stripped_val}' (original: '{raw_value}')")

    # Explicit checks for boolean and null strings (case-insensitive)
    lower_val = stripped_val.lower()
    if lower_val == "true":
        # log.debug("DEBUG [_parse_value]: Parsed as True (boolean)")
        return True
    if lower_val == "false":
        # log.debug("DEBUG [_parse_value]: Parsed as False (boolean)")
        return False
    if lower_val == "null":
        # log.debug("DEBUG [_parse_value]: Parsed as None")
        return None

    # Attempt to parse as integer
    try:
        result = int(stripped_val)
        # log.debug(f"DEBUG [_parse_value]: Parsed as {result} (integer)")
        return result
    except ValueError:
        # If not int, attempt to parse as float
        # I-06: Python's ``float()`` accepts the IEEE 754 special tokens
        # ``inf``, ``-inf``, ``+inf``, ``infinity`` (and case variants),
        # and ``nan``. End users supplying configuration values rarely
        # mean those — a user writing ``MYAPP_TIMEOUT=inf`` almost
        # always wants the literal three-character string. We guard
        # against those tokens here so they fall through to the JSON /
        # string-fallback branches and ultimately round-trip as the
        # original string. JSON's number production explicitly excludes
        # these tokens for the same reason.
        _FLOAT_SPECIAL_REJECT = (
            "inf",
            "-inf",
            "+inf",
            "infinity",
            "-infinity",
            "+infinity",
            "nan",
            "-nan",
            "+nan",
        )
        if stripped_val.lower() in _FLOAT_SPECIAL_REJECT:
            # Skip the ``float()`` attempt entirely; fall through to JSON
            # / string-fallback below.
            pass
        else:
            try:
                result = float(stripped_val)
                # log.debug(f"DEBUG [_parse_value]: Parsed as {result} (float)")
                return result
            except ValueError:
                # If not a simple number, proceed to JSON check
                pass

    # Attempt to parse as JSON, but only if it looks like JSON
    # (starts with '{', '[', or '"' for quoted strings)
    try:
        # Check if it looks like JSON before attempting to parse
        if stripped_val.startswith(("{", "[", '"')) and len(stripped_val) > 1:
            # Check if it ends appropriately for potential JSON structures
            if (
                (stripped_val.startswith("{") and stripped_val.endswith("}"))
                or (stripped_val.startswith("[") and stripped_val.endswith("]"))
                or (stripped_val.startswith('"') and stripped_val.endswith('"'))
            ):
                result = json.loads(stripped_val)
                # log.debug(f"DEBUG [_parse_value]: Parsed as JSON: {result}")
                return result
    except json.JSONDecodeError:
        # If JSON parsing fails, it's likely just a plain string
        # log.debug("DEBUG [_parse_value]: Failed to parse as JSON.")
        pass

    # Fallback: return the original string value if no other parsing matched.
    # log.debug(f"DEBUG [_parse_value]: Falling back to original string: '{raw_value}'")
    return raw_value


# --- Config Class ---


class Config(dict[str, Any]):
    """
    Configuration class providing dictionary-like access with dot-notation.

    Inherits from `dict`, allowing standard dictionary operations. Adds functionality
    for loading configuration from multiple sources with defined precedence and
    accessing nested values using attribute-style dot notation (e.g., `cfg.database.host`).

    Loading Precedence (lowest to highest priority):
    1.  **Defaults dictionary (`defaults`)**: Base values provided programmatically.
    2.  **Initial data (`*args`, `**kwargs`)**: Values passed directly during `Config` instantiation.
    3.  **Config file (`file_path`)**: Values loaded from a specified JSON or TOML file.
        *Special TOML Handling*: Keys within TOML sections (e.g., `list_items` under `[new_section]`)
        may be "promoted" to the root level if they match a root-level key in `defaults`.
    4.  **Environment variables (`prefix`)**: Values loaded from `os.environ`. This includes
        variables potentially loaded from a `.env` file in Step 0. Environment variables
        matching the specified `prefix` are processed:
           a) Collected into a nested dictionary (`_collect_env_vars`), filtering system
              variables if `prefix=""`. Uses `_` -> `.` and `__` -> `_` conversion.
           b) Remapped and flattened based on the structure of defaults/file data
              (`_remap_and_flatten_env_data`). This handles converting keys like
              `SECRETS_API_KEY` -> `secrets.api_key` if `secrets` exists, or
              `FEATURE_FLAGS__BETA_FEATURE` -> `feature_flags.beta_feature` based on context.
           c) Structured back into a nested dictionary (`_structure_overrides`).
           d) Merged into the main configuration.
    5.  **Overrides dictionary (`overrides_dict`)**: A dictionary where keys use dot-notation
        to specify the target setting. Values are parsed using `_parse_value`. These have the highest precedence.

    Nested dictionaries loaded from any source are automatically converted into `Config`
    objects, allowing chained dot-notation access (e.g., `cfg.section.subsection.key`).
    """

    supports_required_file_paths = True

    def __init__(
        self,
        # --- Configuration Sources ---
        defaults: dict[str, Any] | None = None,
        file_path: str | None = None,
        prefix: str | None = None,  # Prefix for environment variables
        overrides_dict: Mapping[str, Any]
        | None = None,  # Dot-notation keys for final overrides
        # --- Validation ---
        mandatory: list[str] | None = None,  # List of required dot-notation keys
        # --- .env File Handling ---
        load_dotenv_file: bool = True,  # Whether to search for and load a .env file
        dotenv_path: str | None = None,  # Explicit path to a .env file
        # --- Env-var remapping fallback (I-05) ---
        # When an env-var key cannot be remapped against defaults/file
        # structure, this controls the fallback shape:
        #   "auto"   — preserve historical behavior (tied to
        #              ``load_dotenv_file``): nested when True, flat when
        #              False. This is the default for backward
        #              compatibility.
        #   "nested" — always preserve the dot form (e.g. ``env.only``).
        #   "flat"   — always collapse to underscore form (e.g.
        #              ``env_only``). Best for callers that don't want
        #              the behavior of ``load_dotenv_file`` to silently
        #              change the structure of unmatched env vars.
        env_remap_fallback: str = "auto",
        # --- Multi-File & App Collections (Phase 1) ---
        file_paths: list[Union[str, tuple[str, str]]] | None = None,
        app_defaults: dict[str, dict[str, Any]] | None = None,
        app_prefixes: dict[str, str] | None = None,
        # --- Provenance Tracking (Phase 2) ---
        track_provenance: bool = False,
        # --- Legacy TOML key promotion ---
        # True (the default, as before): a key of a TOML table that is also a
        # root key of ``defaults`` is moved to the root. False: every table's
        # keys stay where the file wrote them.
        promote_toml_keys: bool = True,
        # --- Environment variables that are not keys ---
        # Names (matched without regard to case) never read as configuration
        # keys, even when they carry the prefix: an application's own
        # variables such as ``MYAPP_HOME`` or ``MYAPP_CONFIG``.
        env_exclude: Sequence[str] | None = None,
        # --- Direct Initialization (low precedence) ---
        *args,  # Allow initializing with a dictionary, e.g., Config({'a': 1})
        required_file_paths: Sequence[str] | None = None,
        **kwargs,
    ):  # Allow initializing with keyword args, e.g., Config(a=1)
        # Validate env_remap_fallback up front for a clear error.
        if env_remap_fallback not in ("auto", "nested", "flat"):
            raise ValueError(
                f"env_remap_fallback must be one of 'auto', 'nested', 'flat' "
                f"(got {env_remap_fallback!r})"
            )
        # Store internal state
        self._prefix = prefix
        self._load_dotenv_file = load_dotenv_file
        self._env_remap_fallback = env_remap_fallback
        self._app_prefixes = app_prefixes or {}
        self._track_provenance = track_provenance
        self._provenance = ProvenanceStore() if track_provenance else None
        self._env_exclude = frozenset(name.upper() for name in (env_exclude or ()))
        self._dotenv_vars: frozenset[str] = frozenset()
        self._dotenv_source = ""

        # --- Step 0: Load .env File (Conditional) ---
        # This loads into os.environ, making variables available for Step 1d
        if self._load_dotenv_file:
            self._load_dotenv_file_action(dotenv_path)  # Renamed to avoid conflict

        # --- Step 1: Collect Base Data (Defaults, Args/Kwargs, File) ---
        # Step 1b: Build defaults with app_defaults
        # Precedence: app_defaults (lowest) then defaults (higher).
        # So we start with app_defaults as base, then merge user-provided
        # defaults on top (defaults wins where both have the same key).
        effective_app_defaults: dict[str, Any] = {}
        if app_defaults:
            for app_name, app_default_dict in app_defaults.items():
                effective_app_defaults = deep_merge(
                    effective_app_defaults,
                    {app_name: copy.deepcopy(app_default_dict)},
                    _source=f"app_defaults:{app_name}",
                    _provenance=self._provenance,
                )
        # Merge user-provided defaults on top (defaults override app_defaults)
        defaults_data = deep_merge(
            effective_app_defaults,
            copy.deepcopy(defaults or {}),
            _source="defaults",
            _provenance=self._provenance,
        )
        log.debug(f"DEBUG [confy.__init__]: Collected defaults_data: {defaults_data}")

        args_kwargs_data = {}
        initial_data_arg = args[0] if args and isinstance(args[0], dict) else {}
        initial_data_kwarg = kwargs
        args_kwargs_data = copy.deepcopy(initial_data_arg)
        if initial_data_kwarg:
            args_kwargs_data = deep_merge(args_kwargs_data, initial_data_kwarg)
        log.debug(
            f"DEBUG [confy.__init__]: Collected args_kwargs_data: {args_kwargs_data}"
        )

        # --- Step 1a: Build ordered file list ---
        effective_file_paths: list[Union[str, tuple[str, str]]] = []
        if file_path is not None:
            effective_file_paths.append(file_path)
        if file_paths is not None:
            effective_file_paths.extend(file_paths)
        required_paths = frozenset(required_file_paths or ())
        if required_paths and not required_paths.issubset(
            entry[0] if isinstance(entry, tuple) else entry for entry in effective_file_paths
        ):
            raise ValueError("Each required_file_paths entry must also occur in file_path or file_paths.")

        # --- Step 1c: Load and merge files in order ---
        # Provenance for the file phase is recorded into a deferred store and
        # only merged into the main store after defaults and args/kwargs (but
        # before env and overrides_dict). This keeps provenance consistent
        # with the effective value merge, where file_data is merged last in
        # Step 2 and therefore wins over args_kwargs.
        file_phase_provenance = ProvenanceStore() if self._provenance else None
        app_namespaces = frozenset(app_defaults or ()) | frozenset(app_prefixes or ())
        if effective_file_paths:
            file_data: dict[str, Any] = {}
            for file_entry in effective_file_paths:
                namespace: str | None = None

                if isinstance(file_entry, tuple):
                    raw_path, namespace = file_entry
                else:
                    raw_path = file_entry

                expanded = os.path.expanduser(os.path.expandvars(raw_path))
                required = raw_path in required_paths

                if namespace is not None:
                    # Multi-file mode: skip missing files with a warning
                    if not os.path.exists(expanded):
                        if required:
                            raise RequiredConfigFileError(expanded, missing=True)
                        log.warning(f"Config file not found, skipping: {expanded}")
                        continue
                    try:
                        single_file_data = self._load_single_file(expanded)
                    except Exception as e:
                        if required:
                            missing = isinstance(e, FileNotFoundError) or isinstance(e.__cause__, FileNotFoundError)
                            raise RequiredConfigFileError(expanded, missing=missing) from None
                        log.warning(f"Failed to load config file {expanded}: {e}")
                        continue
                    single_file_data = self._apply_namespace(
                        single_file_data, namespace
                    )
                    file_data = deep_merge(
                        file_data,
                        single_file_data,
                        _source=f"file:{expanded}",
                        _provenance=file_phase_provenance,
                    )
                else:
                    # Non-namespaced: use the original _load_config_file for backward
                    # compat (preserves TOML key promotion against defaults)
                    try:
                        single_file_data = self._load_config_file(
                            expanded, defaults_data, app_namespaces=app_namespaces,
                            promote=promote_toml_keys,
                        )
                        file_data = deep_merge(
                            file_data,
                            single_file_data,
                            _source=f"file:{expanded}",
                            _provenance=file_phase_provenance,
                        )
                    except FileNotFoundError:
                        if required:
                            raise RequiredConfigFileError(expanded, missing=True) from None
                        if file_path is not None and raw_path == file_path:
                            # Original file_path: preserve existing raise behavior
                            raise
                        log.warning(f"Config file not found, skipping: {expanded}")
                        continue
                    except Exception as e:
                        if required:
                            raise RequiredConfigFileError(expanded, missing=isinstance(e.__cause__, FileNotFoundError)) from None
                        if file_path is not None and raw_path == file_path:
                            raise
                        log.warning(f"Failed to load config file {expanded}: {e}")
                        continue

            log.debug(
                f"[confy.__init__]: Merged file_data from {len(effective_file_paths)} source(s)"
            )
        else:
            file_data = self._load_config_file(file_path, defaults_data, app_namespaces=app_namespaces,
                                               promote=promote_toml_keys)
        log.debug(f"DEBUG [confy.__init__]: Collected file_data: {file_data}")

        # --- Step 2: Merge Base Data ---
        final_merged_data = (
            deep_merge(
                defaults_data,
                {},
                _source="defaults",
                _provenance=self._provenance,
            )
            if not defaults_data
            else defaults_data
        )
        if args_kwargs_data:
            final_merged_data = deep_merge(
                final_merged_data,
                args_kwargs_data,
                _source="args_kwargs",
                _provenance=self._provenance,
            )
        if file_data:
            final_merged_data = deep_merge(
                final_merged_data,
                file_data,
            )
        # Deferred merge of the file phase's provenance: recorded only after
        # defaults and args/kwargs, and before env / overrides_dict, so the
        # winning layer matches the effective value merge (file wins where it
        # provides a key).
        if self._provenance is not None and file_phase_provenance is not None:
            self._replay_deferred_provenance(
                file_data, file_phase_provenance
            )
        log.debug(
            f"DEBUG [confy.__init__]: After merging base data (defaults, args/kwargs, file): {final_merged_data}"
        )

        # --- Step 3: Process and Merge Environment Data ---
        # Variables a .env file supplied are merged first, under their own
        # provenance layer (``dotenv:<path>``), then the real environment's.
        # They are distinct variables, so the order decides nothing but the
        # label: a variable already set in the environment never came from
        # the file (python-dotenv's ``override=False``).
        for only, source in (
            (self._dotenv_vars, f"dotenv:{self._dotenv_source}"),
            (None, f"env:{self._prefix or ''}*"),
        ):
            if only is not None and not only:
                continue
            nested_env_data = self._collect_env_vars(
                self._prefix, exclude=self._env_exclude | (self._dotenv_vars if only is None else frozenset()),
                only=only,
            )
            log.debug(
                f"DEBUG [confy.__init__]: Collected nested env_data ({source}): {nested_env_data}"
            )
            if not nested_env_data:
                continue
            # Remap and flatten env data based on the structure of defaults and file data
            # Pass copies to avoid modification
            flat_remapped_env_data = self._remap_and_flatten_env_data(
                nested_env_data,
                copy.deepcopy(defaults_data),
                copy.deepcopy(file_data),
                self._prefix,  # Pass prefix
                self._load_dotenv_file,  # Pass load_dotenv_file flag
                self._env_remap_fallback,  # I-05: explicit fallback strategy
            )
            structured_env_data = self._structure_overrides(flat_remapped_env_data)
            final_merged_data = deep_merge(
                final_merged_data,
                structured_env_data,
                _source=source,
                _provenance=self._provenance,
            )
            log.debug(
                f"DEBUG [confy.__init__]: After merging remapped env data: {final_merged_data}"
            )

        # --- Step 3b: Process per-app environment prefixes ---
        if self._app_prefixes:
            for app_name_key, app_prefix in self._app_prefixes.items():
                app_env_data = self._collect_env_vars(app_prefix, exclude=self._env_exclude)
                if app_env_data:
                    # Get app-specific defaults for remapping context
                    app_defaults_for_remap = defaults_data.get(app_name_key, {})
                    app_file_for_remap = file_data.get(app_name_key, {})

                    flat_remapped = self._remap_and_flatten_env_data(
                        app_env_data,
                        copy.deepcopy(app_defaults_for_remap)
                        if isinstance(app_defaults_for_remap, dict)
                        else {},
                        copy.deepcopy(app_file_for_remap)
                        if isinstance(app_file_for_remap, dict)
                        else {},
                        app_prefix,
                        self._load_dotenv_file,
                        self._env_remap_fallback,  # I-05
                    )
                    structured = self._structure_overrides(flat_remapped)

                    # Nest under the app's namespace
                    namespaced = {app_name_key: structured}
                    final_merged_data = deep_merge(
                        final_merged_data,
                        namespaced,
                        _source=f"env:{app_prefix}_*",
                        _provenance=self._provenance,
                    )
                    log.debug(
                        f"[confy.__init__]: Merged {app_prefix}_* env vars "
                        f"under '{app_name_key}' namespace"
                    )

        # --- Step 4: Merge Explicit Overrides ---
        # Structure the overrides_dict passed to __init__
        structured_overrides_data = self._structure_overrides(overrides_dict)
        log.debug(
            f"DEBUG [confy.__init__]: Structured overrides data: {structured_overrides_data}"
        )
        if structured_overrides_data:
            final_merged_data = deep_merge(
                final_merged_data,
                structured_overrides_data,
                _source="overrides_dict",
                _provenance=self._provenance,
            )
            log.debug(
                f"DEBUG [confy.__init__]: After merging overrides data: {final_merged_data}"
            )

        log.debug(
            "DEBUG [confy.__init__]: Final merged data before super().__init__: %s",
            final_merged_data,
        )

        # --- Step 5: Initialize Self and Wrap Nested Structures ---
        super().__init__(final_merged_data)
        self._wrap_nested_items(self)
        log.debug("DEBUG [confy.__init__]: Wrapped nested items in self.")

        # --- Step 6: Validate Mandatory Keys ---
        if mandatory:
            self._validate_mandatory(mandatory)
            log.debug("DEBUG [confy.__init__]: Validated mandatory keys.")

        # --- NO Post-Initialization Remapping Step ---
        log.debug("DEBUG [confy.__init__]: Config initialization complete.")

    def _load_dotenv_file_action(self, dotenv_path: str | None):  # Renamed method
        """Load a .env file into ``os.environ`` if python-dotenv is available.

        This method is the public entry point. Internally it splits the
        work into two small helpers (I-10 refactor) so each step is
        independently testable:

        1. :meth:`_resolve_dotenv_path` — figure out which path to use
           (explicit ``dotenv_path`` argument vs. the result of
           :func:`find_dotenv` for auto-discovery), and check whether
           the file exists.
        2. :meth:`_invoke_dotenv_loader` — call :func:`load_dotenv` on
           the resolved path, swallow expected exceptions, and emit
           debug/warning log lines.

        Args:
            dotenv_path: Explicit path supplied by the caller, or
                ``None`` to auto-discover via :func:`find_dotenv`.
        """
        if not load_dotenv:
            # Special path: python-dotenv is not installed. Still report
            # whether a .env was discoverable so users get a clear
            # warning instead of silent omission.
            self._warn_dotenv_missing(dotenv_path)
            return

        resolved, exists = self._resolve_dotenv_path(dotenv_path)
        if resolved is not None and not exists:
            # The file is gone: what confy took from it earlier goes too.
            self._withdraw_dotenv(os.path.abspath(resolved), {})
        if not exists or resolved is None:
            return
        self._invoke_dotenv_loader(resolved)

    def _warn_dotenv_missing(self, dotenv_path: str | None) -> None:
        """Emit a warning if a .env file is discoverable but
        :mod:`python-dotenv` is not installed (so we cannot load it).

        I-10 helper. Isolated so the "missing library" path is testable
        without exercising the loader itself.
        """
        effective = dotenv_path or ".env"
        exists = False
        try:
            if not dotenv_path and find_dotenv:
                effective = find_dotenv(usecwd=True) or effective
            exists = os.path.exists(effective)
        except Exception:  # pragma: no cover
            # Defensive against odd filesystem errors during discovery;
            # absence of a .env is not an error.
            pass
        if exists:
            log.warning(
                "Warning: python-dotenv not installed, cannot load .env file found at %s.",
                effective,
            )

    @staticmethod
    def _resolve_dotenv_path(
        dotenv_path: str | None,
    ) -> tuple[str | None, bool]:
        """Resolve the path to load and whether it exists on disk.

        I-10 helper. Pure(ish) resolution step:
        * If ``dotenv_path`` is supplied, use it as-is.
        * Otherwise, fall back to :func:`find_dotenv` (when available)
          to walk up from CWD looking for ``.env``.
        * Returns ``(path_or_None, exists_bool)``.

        Args:
            dotenv_path: User-supplied path, or ``None`` for
                auto-discovery.

        Returns:
            Tuple of the resolved path (``None`` if neither was
            supplied nor discovered) and a boolean indicating whether
            it actually exists on disk.
        """
        resolved = dotenv_path or (find_dotenv(usecwd=True) if find_dotenv else None)
        if resolved and os.path.exists(resolved):
            return resolved, True
        return resolved, False

    def _invoke_dotenv_loader(self, resolved_path: str) -> None:
        """Put the variables of the .env file at ``resolved_path`` into ``os.environ``.

        A variable already set in the environment wins over the file
        (python-dotenv's ``override=False``), so a user running
        ``MYAPP_HOST=x my_program`` gets their value even with a stale .env
        on disk. What the file supplied stays in ``os.environ``, where
        programs read it (secrets referenced by variable name, for example).

        confy remembers what it set. A later load of the same file therefore
        refreshes a value the file changed, and withdraws one the file no
        longer has, unless something else changed that variable meanwhile; and
        :meth:`dotenv_variables` names the variables that came from the file,
        whose provenance is ``dotenv:<path>`` rather than ``env``.

        Args:
            resolved_path: Path to the .env file. Caller ensures it
                exists.
        """
        key = os.path.abspath(resolved_path)
        try:
            values = dotenv_values(dotenv_path=resolved_path) if dotenv_values else None
        except Exception as e:  # pragma: no cover
            # Unexpected I/O errors (permission denied, mount lost
            # mid-load) shouldn't crash the whole Config build: log and
            # continue with whatever was already in os.environ.
            log.warning(
                f"Warning: Failed during .env file loading (path: {resolved_path}): {e}"
            )
            return
        if values is None:  # pragma: no cover - python-dotenv without dotenv_values
            load_dotenv(dotenv_path=resolved_path, override=False)
            return
        injected = self._withdraw_dotenv(key, values)
        ours: set[str] = set()
        for name, value in values.items():
            if not name or value is None:
                continue
            if name in os.environ and name not in injected:
                continue  # the environment's own value wins
            os.environ[name] = value
            injected[name] = value
            ours.add(name)
        self._dotenv_vars = frozenset(ours)
        self._dotenv_source = key
        log.debug(
            f"DEBUG [confy._load_dotenv_file_action]: {len(ours)} variable(s) from .env file {resolved_path}."
        )

    @staticmethod
    def _withdraw_dotenv(key: str, values: Mapping[str, Any]) -> dict[str, str]:
        """Forget the variables confy set from the .env file ``key`` that it no longer has.

        A variable is withdrawn from ``os.environ`` only while it still has the
        value confy set; one changed since belongs to whoever changed it.
        Returns what confy still remembers setting from that file.
        """
        injected = _DOTENV_INJECTED.setdefault(key, {})
        for name, set_value in list(injected.items()):
            if os.environ.get(name) != set_value:
                del injected[name]  # changed by someone else since: no longer ours
            elif values.get(name) is None:
                del os.environ[name]  # the file no longer has it
                del injected[name]
        return injected

    def dotenv_variables(self) -> frozenset[str]:
        """The environment variables this load took from a .env file."""
        return self.__dict__.get("_dotenv_vars") or frozenset()

    @staticmethod
    def _load_single_file(file_path: str) -> dict[str, Any]:
        """Load a single JSON or TOML file and return its contents as a plain dict.

        No key promotion, no merging, no defaults awareness.
        Pure file → dict conversion.

        Args:
            file_path: Absolute or relative path to .json or .toml file.
                Supports ``~`` and ``$VAR`` expansion.

        Returns:
            Dict of file contents.

        Raises:
            FileNotFoundError: If file doesn't exist.
            RuntimeError: If file can't be parsed (wraps JSON/TOML errors).
        """
        path = Path(os.path.expanduser(os.path.expandvars(file_path)))

        if not path.exists():
            raise FileNotFoundError(f"Configuration file not found: {path}")

        suffix = path.suffix.lower()

        try:
            if suffix == ".json":
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            elif suffix == ".toml":
                if tomli is None:
                    raise RuntimeError(
                        "TOML support requires 'tomli' (Python <3.11) or Python 3.11+"
                    )
                with open(path, "rb") as f:
                    return tomli.load(f)
            else:
                raise RuntimeError(
                    f"Unsupported config file format: {suffix} (expected .json or .toml)"
                )
        except (json.JSONDecodeError, RuntimeError):
            raise
        except Exception as e:
            raise RuntimeError(f"Failed to parse {path}: {e}") from e

    @staticmethod
    def _apply_namespace(data: dict[str, Any], namespace: str) -> dict[str, Any]:
        """Nest file data under a namespace key, with auto-detection.

        If the file already contains a top-level key matching the namespace,
        extract that section's contents rather than double-nesting.

        Also handles pyproject.toml-style ``[tool.namespace]`` nesting.

        Args:
            data: Raw dict from loaded file.
            namespace: Target namespace key.

        Returns:
            Dict with data nested under namespace.

        Examples:
            >>> Config._apply_namespace({"chunking": {"size": 100}}, "semantiscan")
            {'semantiscan': {'chunking': {'size': 100}}}

            >>> Config._apply_namespace({"semantiscan": {"chunking": {"size": 100}}, "other": "val"}, "semantiscan")
            {'semantiscan': {'chunking': {'size': 100}}}
        """
        # Case 1: File already has the namespace as a top-level key
        if namespace in data:
            return {namespace: data[namespace]}

        # Case 2: pyproject.toml style [tool.namespace]
        if (
            "tool" in data
            and isinstance(data.get("tool"), dict)
            and namespace in data["tool"]
        ):
            return {namespace: data["tool"][namespace]}

        # Case 3: File contents are app-specific, nest them
        return {namespace: data}

    def _load_config_file(
        self, file_path: str | None, defaults_data: dict[str, Any] | None = None,
        *, app_namespaces: frozenset[str] = frozenset(), promote: bool = True,
    ) -> dict[str, Any]:
        """
        Loads and parses JSON or TOML config file.
        Handles legacy TOML key promotion outside registered application namespaces.
        """
        if not file_path:
            return {}
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Config file not found: {file_path}")

        ext = os.path.splitext(file_path)[1].lower()
        file_content = None
        try:
            if ext == ".toml":
                if not tomli:
                    raise RuntimeError(
                        "tomli (or tomllib) is required for TOML support."
                    )
                with open(file_path, mode="rb") as f:
                    file_content = tomli.load(f)
                # --- TOML Key Promotion Logic ---
                if file_content and defaults_data and promote:
                    root_default_keys = set(defaults_data.keys())
                    promoted_keys = set()
                    for section_key, section_data in list(file_content.items()):
                        if section_key in app_namespaces:
                            continue
                        if isinstance(section_data, dict):
                            section_keys = set(section_data.keys())
                            keys_to_promote = root_default_keys.intersection(
                                section_keys
                            )
                            for key_to_promote in keys_to_promote:
                                if (
                                    key_to_promote not in file_content
                                    or key_to_promote in promoted_keys
                                ):
                                    log.debug(
                                        f"Promoting TOML key '{key_to_promote}' from section '[{section_key}]' to root."
                                    )
                                    file_content[key_to_promote] = section_data.pop(
                                        key_to_promote
                                    )
                                    promoted_keys.add(key_to_promote)
                                else:
                                    log.warning(
                                        f"Skipping promotion of TOML key '{key_to_promote}' from section '[{section_key}]' as it already exists at the root."
                                    )
                            if not section_data:
                                log.debug(
                                    f"Removing empty TOML section '[{section_key}]' after key promotion."
                                )
                                del file_content[section_key]
                # --- End TOML Key Promotion ---
            elif ext == ".json":
                with open(file_path, encoding="utf-8") as f:
                    file_content = json.load(f)
            else:
                raise ValueError(f"Unsupported config file type: {ext}")
        except Exception as e:
            raise RuntimeError(f"Error loading/parsing file {file_path}: {e}") from e
        return copy.deepcopy(file_content) if file_content else {}

    @staticmethod
    def _collect_env_vars(
        prefix: str | None, *, exclude: frozenset[str] = frozenset(), only: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """
        Collects environment variables matching the prefix into a *nested* dictionary.
        ``exclude`` names variables (upper case) never read; ``only``, when given,
        limits the collection to those variables.
        Uses underscore-to-dot conversion for keys, respecting double underscores.
        Values are parsed. Filters common system variables if prefix is "".

        Mapping:
          - `PREFIX_A_B` -> `a.b`
          - `PREFIX_A__B` -> `a_b` (becomes `a_b` in the initial nested dict)
        """
        env_data = {}
        applied_count = 0
        prefix_match = ""
        if prefix is not None:
            prefix = prefix.strip()
            if prefix:
                prefix_match = prefix.rstrip("_") + "_"
        plen = len(prefix_match)
        prefix_upper = prefix_match.upper()

        # List of common system environment variable prefixes/names to exclude when prefix=""
        system_prefixes_or_names = [
            "XDG_",
            "ZSH_",
            "TERM_",
            "COLORTERM",
            "SSH_",
            "HOME",
            "PWD",
            "USER",
            "SHELL",
            "LANG",
            "LC_",
            "DISPLAY",
            "PATH",
            "_",
            "SHLVL",
            "OLDPWD",
            "EDITOR",
            "PAGER",
            "LESS",
            "VISUAL",
            "VIRTUAL_ENV",
            "WINDOWID",
            "HOSTTYPE",
            "OSTYPE",
            "MACHTYPE",
            "LS_",
            "PYTHONUTF8",
            "PYTHONPATH",
            "PS1",
            "PS2",
            "WINDOWPATH",
            "QTWEBENGINE_",
            "QT_",
            "MOZ_",
            "GDK_",
            "GTK_",
            "BROWSER",
            "MAIL",
            "LOGNAME",
            "USERNAME",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "PROMPT",
            "HOSTNAME",
            "DOMAINNAME",
            "MANPATH",
        ]
        system_prefixes_or_names_upper = [s.upper() for s in system_prefixes_or_names]

        log.debug(
            f"DEBUG [confy._collect_env_vars]: Checking {len(os.environ)} env vars with prefix '{prefix}' (match pattern: '{prefix_upper}*')"
        )
        for var, raw_value in os.environ.items():
            var_upper = var.upper()
            should_process = False
            if var_upper in exclude or (only is not None and var not in only):
                continue

            if prefix_upper and var_upper.startswith(prefix_upper):
                should_process = True
            elif not prefix_upper and prefix == "":  # Handle prefix=""
                is_system_var = False
                for sys_prefix in system_prefixes_or_names_upper:
                    if var_upper.startswith(sys_prefix):
                        is_system_var = True
                        break
                if not is_system_var:
                    should_process = True
                else:
                    log.debug(
                        f"Skipping system environment variable '{var}' with empty prefix"
                    )

            if should_process:
                key_part = var[plen:]  # Original key part after prefix removal
                if not key_part and prefix != "":
                    continue  # Skip if only prefix matched

                # Convert to lowercase and handle underscores: __ -> _, _ -> .
                # Replace double first, then single to avoid issues with triple underscores
                dot_key = (
                    key_part.lower()
                    .replace("__", "#TEMP#")
                    .replace("_", ".")
                    .replace("#TEMP#", "_")
                )

                log.debug(
                    f"DEBUG [confy._collect_env_vars]: Processing env var '{var}' -> dot_key '{dot_key}' (key_part: '{key_part}')"
                )
                val = _parse_value(raw_value)
                try:
                    set_by_dot(env_data, dot_key, val, create_missing=True)
                    applied_count += 1
                except (KeyError, TypeError) as e:
                    # Since SF-2 v1, ``set_by_dot`` refuses list writes it
                    # cannot satisfy in place (e.g. an earlier env var
                    # produced a list value and a later digit segment
                    # indexes it out of range — lists never grow). Env
                    # vars must still win over earlier sources, so fall
                    # back to the historical pre-SF-2 behavior of
                    # clobbering the blocking value with nested dicts
                    # instead of dropping the variable.
                    log.warning(
                        f"Env var '{var}' (key: '{dot_key}') cannot be applied in place ({e}); "
                        f"falling back to overwrite semantics."
                    )
                    _force_set_by_dot(env_data, dot_key, val)
                    applied_count += 1
                except Exception as e:  # pragma: no cover
                    # I-13: defensive. With ``create_missing=True``
                    # intermediate dicts are spawned on the fly and the
                    # documented ``set_by_dot`` failure modes (KeyError/
                    # TypeError) are handled above, so this is believed
                    # unreachable; kept so a single pathological env var
                    # can never crash the whole load.
                    log.error(
                        f"Error processing environment variable '{var}' (key: '{dot_key}') into structure: {e}"
                    )
        log.debug(
            f"DEBUG [confy._collect_env_vars]: Collected {applied_count} relevant env vars into nested dict structure: {env_data}"
        )
        return env_data

    @staticmethod
    def _remap_and_flatten_env_data(
        nested_env_data: dict[str, Any],
        defaults_data: dict[str, Any],
        file_data: dict[str, Any],
        prefix: str | None,
        load_dotenv_file: bool,
        env_remap_fallback: str = "auto",
    ) -> dict[str, Any]:
        """
        Remaps and flattens environment variable keys based on defaults/file structure.
        Handles base keys with underscores and applies context-aware fallback logic.

        Args:
            nested_env_data: The nested dictionary from _collect_env_vars.
            defaults_data: The defaults dictionary.
            file_data: The dictionary loaded from the config file.
            prefix: The prefix used for environment variables.
            load_dotenv_file: Flag indicating if .env file loading was attempted.
            env_remap_fallback: Explicit fallback strategy when no remap target
                is found ("auto" preserves historical behavior tied to
                ``load_dotenv_file``; "nested" / "flat" force the choice).
                See :class:`Config` for the full discussion.

        Returns:
            A flat dictionary with remapped dot-notation keys ready for structuring.
            e.g., {'database.host': 'val', 'added_by_env': 'val', 'secrets.api_key': 'val'}
        """
        flat_remapped_env_data = {}

        # Combine defaults and file for checking existence (file overrides defaults)
        base_config_check = deep_merge(defaults_data, file_data)

        # Get a flat list of all valid keys from the base config for efficient lookup
        valid_base_keys = Config._flatten_keys(base_config_check)

        # Helper to get flat items (dot_key, value)
        def _get_flat_items(d, prefix=""):
            items = []
            for k, v in d.items():
                new_key = f"{prefix}.{k}" if prefix else k
                if isinstance(v, dict):
                    items.extend(_get_flat_items(v, new_key))
                else:
                    items.append((new_key, v))
            return items

        flat_env_items = _get_flat_items(nested_env_data)
        log.debug(
            f"DEBUG [_remap_and_flatten_env_data]: Flat env items before remapping: {flat_env_items}"
        )
        log.debug(
            f"DEBUG [_remap_and_flatten_env_data]: Valid base keys for remapping check: {valid_base_keys}"
        )

        # Process deepest keys first to ensure correct precedence if keys overlap after remapping
        for dot_key, value in sorted(
            flat_env_items, key=lambda item: item[0].count("."), reverse=True
        ):
            parts = dot_key.split(".")
            remapped_key = None

            # --- BEGIN FIX (I-01) ---
            # Heuristic 0: Handle base keys that themselves contain underscores.
            # e.g., dot_key = "feature.flags.beta.feature" from
            #                 MYAPP_FEATURE_FLAGS_BETA_FEATURE
            # valid_base_keys may contain "feature_flags" (a dict). We want to
            # remap to "feature_flags.beta_feature".
            #
            # Strategy: iterate over EVERY underscore boundary in the
            # reconstructed underscore-form of the key, from the longest
            # candidate prefix downward. The first prefix that exists as a
            # *dict* in the base config wins. Joining the prefix with the
            # remainder using a single dot (and the remainder kept in its
            # underscore form) yields the final remapped key.
            #
            # This fixes the previous "split on FIRST underscore only" bug
            # that prevented base keys with underscores from being matched
            # when the env-var path had more than two segments
            # (see CONTRIBUTING.md §6.1).
            reconstructed_flat = dot_key.replace(
                ".", "_"
            )  # -> "feature_flags_beta_feature"
            underscore_positions = [
                i for i, c in enumerate(reconstructed_flat) if c == "_"
            ]
            heuristic_match: str | None = None
            # --- rc6 patch (2^N enumeration with deepest-match-wins) ---
            #
            # Pre-rc6 the heuristic only split at one underscore position
            # at a time (rightmost-first, first match wins) and so it
            # could not disambiguate cases like the test
            # ``test_disambiguation_prefers_deeper_match`` where both
            # ``a_b.c`` and ``a.b.c`` are valid base paths and the env-var
            # ``X_A_B_C`` is ambiguous between them.  Pre-rc6 the
            # iteration found ``a_b`` first (rightmost split) and stopped,
            # so the env override landed on ``a_b.c`` (depth 2) instead
            # of ``a.b.c`` (depth 3).
            #
            # The rc6 patch enumerates ALL 2^N choices of "this
            # underscore is a section separator (becomes ``.``) vs this
            # underscore stays inside a key name", checks each candidate
            # against ``valid_base_keys`` (the dot-form flattened keys of
            # defaults+file), and picks the deepest (most dots in the
            # final candidate).  Lexicographic tiebreak on equal depth
            # for determinism.  This handles both the "section name has
            # underscores" case and the "section name has no underscores
            # but base path is more deeply nested" case uniformly.
            #
            # Cost: O(2^N) where N is the number of underscores in the
            # reconstructed flat key.  In practice N <= 5 for any
            # reasonable env-var name, so worst case is 32 candidate
            # checks per env var, all in a set membership test.  Trivial.
            #
            # Tiebreak rule: when two candidates have the same number of
            # dots (equal depth), prefer the one whose FIRST dot appears
            # LATEST (= longest leading-underscore section name).  This
            # is what the upstream confy
            # ``TestHeuristic0LongestPrefix::test_longest_prefix_wins``
            # test asserts: with defaults ``a_b.c`` and ``a.b_c`` both
            # valid, env ``A_B_C`` lands at ``a_b.c`` (the section name
            # ``a_b`` is more specific than the leaf split ``a.b_c``).
            n_under = len(underscore_positions)
            best_dots = -1
            best_first_dot = -1  # higher = later = longer underscore prefix
            for mask in range(1 << n_under):
                chars = list(reconstructed_flat)
                for bit, pos in enumerate(underscore_positions):
                    if mask & (1 << bit):
                        chars[pos] = "."
                candidate = "".join(chars)
                if candidate not in valid_base_keys:
                    continue
                dots = candidate.count(".")
                first_dot = candidate.find(".")  # -1 if no dots
                if (dots > best_dots) or (
                    dots == best_dots and first_dot > best_first_dot
                ) or (
                    dots == best_dots
                    and first_dot == best_first_dot
                    and (heuristic_match is None or candidate < heuristic_match)
                ):
                    best_dots = dots
                    best_first_dot = first_dot
                    heuristic_match = candidate

            if heuristic_match is not None:
                remapped_key = heuristic_match
                log.debug(
                    f"Heuristic remapping '{dot_key}' -> '{remapped_key}' "
                    "based on underscore-containing base key."
                )
                # If heuristic matches, use it and skip other attempts.
                if remapped_key not in flat_remapped_env_data:
                    flat_remapped_env_data[remapped_key] = value
                    log.debug(
                        f"Added to flat remapped data (heuristic): '{remapped_key}': {value!r}"
                    )
                else:
                    log.warning(
                        f"Skipping assignment for '{dot_key}' -> '{remapped_key}' (heuristic) as target key already set."
                    )
                continue  # Go to the next env var item

            # Attempt 1: Check if the key reconstructed with underscores
            # exists as a *flat* key in the base config (no nesting).
            if reconstructed_flat in valid_base_keys:
                remapped_key = reconstructed_flat
                log.debug(
                    f"Remapping '{dot_key}' to existing exact base config key '{remapped_key}'."
                )

            # Attempt 2: If not found, try finding the longest dot-prefix that
            # matches a base config key. This handles cases where the env-var
            # path uses single underscores throughout but the base structure
            # is purely nested (no underscores in keys), e.g. base ``db.x``.
            if not remapped_key:
                for i in range(len(parts) - 1, 0, -1):
                    potential_root_key = ".".join(parts[:i])
                    rest_parts = parts[i:]

                    # Check if this potential_root_key exists as a complete key in the base config
                    if potential_root_key in valid_base_keys:
                        # Check if the target is actually a dictionary in the base config
                        try:
                            target_in_base = get_by_dot(
                                base_config_check, potential_root_key
                            )
                            if isinstance(target_in_base, dict):
                                # If it exists and is a dict, construct the remapped key
                                # Join rest_parts with underscore to preserve original structure from env var
                                remapped_key = (
                                    f"{potential_root_key}.{'_'.join(rest_parts)}"
                                )
                                log.debug(
                                    f"Remapping '{dot_key}' to '{remapped_key}' based on existing base config dict key '{potential_root_key}'."
                                )
                                break  # Found the longest matching prefix
                        except (KeyError, TypeError):  # pragma: no cover
                            # Should not happen if key is in valid_base_keys,
                            # but check defensively (I-11).
                            pass
            # --- END FIX (I-01) ---

            # --- Determine final key ---
            if remapped_key:
                # We found a remapping based on defaults/file structure
                final_key = remapped_key
            else:
                # --- Apply fallback logic (I-05) ---
                # Resolve "auto" to a concrete mode using the historical
                # rule: empty-prefix → nested; otherwise tied to
                # ``load_dotenv_file``. Explicit "nested" / "flat" bypass
                # this entirely.
                #
                # rc6 patch: the .env-mode (non-empty prefix +
                # load_dotenv_file=True) auto-resolution now uses a NEW
                # ``dotenv_nested`` mode whose semantics are
                # "first-underscore-as-section, rest preserved as leaf".
                # This differs from plain ``nested`` (which would split
                # at every underscore) and from ``flat`` (no nesting at
                # all).  Rationale: in .env files, operators write
                # ``MYAPP_SECRETS_API_KEY=...`` expecting the value to
                # land at ``secrets.api_key`` (because the natural
                # convention is "first separator is section, rest is
                # leaf name"), not at ``secrets.api.key``.  See test
                # ``test_unmatched_env_var_in_dotenv_mode_uses_first_underscore_as_section``.
                # The explicit ``nested`` and ``flat`` modes retain
                # their pre-rc6 behaviour exactly.
                if env_remap_fallback == "nested":
                    effective_mode = "nested"
                elif env_remap_fallback == "flat":
                    effective_mode = "flat"
                else:  # "auto"
                    if prefix == "":
                        effective_mode = "nested"
                    elif load_dotenv_file:
                        effective_mode = "dotenv_nested"
                    else:
                        effective_mode = "flat"

                if effective_mode == "nested":
                    # Preserve every original underscore as a nesting dot.
                    final_key = dot_key
                    log.debug(
                        f"No remap target for '{dot_key}'. "
                        f"Falling back (nested) to '{final_key}'."
                    )
                elif effective_mode == "dotenv_nested":
                    # rc6: first dot is section separator; collapse the
                    # remaining dots back to underscores so the leaf
                    # name keeps its multi-word form (e.g.
                    # ``secrets.api.key`` -> ``secrets.api_key``).
                    head, sep, tail = dot_key.partition(".")
                    if sep:
                        final_key = head + "." + tail.replace(".", "_")
                    else:
                        # No dots at all -> single flat key.
                        final_key = dot_key
                    log.debug(
                        f"No remap target for '{dot_key}'. "
                        f"Falling back (dotenv_nested) to '{final_key}'."
                    )
                else:  # "flat"
                    # Collapse to a single underscore-joined flat key.
                    final_key = dot_key.replace(".", "_")
                    log.debug(
                        f"No remap target for '{dot_key}'. "
                        f"Falling back (flat) to '{final_key}'."
                    )

            # --- Add to the flat output dictionary ---
            # Check for conflicts: If final_key already exists, the deeper key (processed first) wins.
            if final_key not in flat_remapped_env_data:
                flat_remapped_env_data[final_key] = value
                log.debug(f"Added to flat remapped data: '{final_key}': {value!r}")
            else:
                log.warning(
                    f"Skipping assignment for '{dot_key}' -> '{final_key}' as target key already set by a deeper source or previous mapping."
                )

        log.debug(
            f"DEBUG [_remap_and_flatten_env_data]: Final flat remapped env data: {flat_remapped_env_data}"
        )
        return flat_remapped_env_data

    @staticmethod
    def _flatten_keys(
        d: Union[dict[str, Any], "Config"], prefix: str = ""
    ) -> list[str]:
        """Static helper to get a flat list of all dot-notation keys in a dict or Config."""
        keys = []
        # Use items() which works for both dict and Config
        for k, v in d.items():
            new_key = f"{prefix}.{k}" if prefix else k
            keys.append(new_key)
            # Check if value is dict-like (dict or Config)
            if isinstance(v, (dict, Config)):
                # Pass the actual object 'v' for recursion
                keys.extend(Config._flatten_keys(v, new_key))
        return keys

    @staticmethod
    def _structure_overrides(
        overrides_dict: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """
        Converts flat overrides dict with dot-keys into a structured nested dict.
        Values are parsed using _parse_value.
        """
        if not overrides_dict:
            return {}

        structured_overrides = {}
        # Sort keys to ensure parent keys are processed before children if structure allows
        # Although set_by_dot handles creation, sorting might be slightly safer conceptually.
        sorted_keys = sorted(overrides_dict.keys())

        for key in sorted_keys:
            raw_val = overrides_dict[key]
            # Parse the value from the overrides dict before setting
            # Note: _parse_value is already called in _collect_env_vars,
            # but calling it again here handles the case for the explicit overrides_dict.
            # It's idempotent for non-string types.
            parsed_val = _parse_value(raw_val)
            try:
                # Use create_missing=True for overrides
                set_by_dot(structured_overrides, key, parsed_val, create_missing=True)
            except (KeyError, TypeError) as e:
                # Since SF-2 v1, ``set_by_dot`` refuses list writes it
                # cannot satisfy in place (e.g. an override key indexes a
                # previously-set list value out of range — lists never
                # grow). Explicit overrides have the highest precedence
                # and must always win, so fall back to the historical
                # pre-SF-2 behavior of clobbering the blocking value with
                # nested dicts instead of dropping the override.
                log.warning(
                    f"Override key '{key}' cannot be applied in place ({e}); "
                    f"falling back to overwrite semantics."
                )
                _force_set_by_dot(structured_overrides, key, parsed_val)
            except Exception as e:  # pragma: no cover
                # I-12: defensive. ``_parse_value`` is exhaustively
                # try/except'd internally and the documented
                # ``set_by_dot`` failure modes (KeyError/TypeError) are
                # handled above, so this is believed unreachable; kept so
                # a single pathological override can never crash the
                # whole load.
                log.error(f"Error processing override key '{key}': {e}")

        # Return deepcopy to prevent modification of input dict (though structure is new)
        return copy.deepcopy(structured_overrides)

    @classmethod
    def _from_mapping(cls, data: Mapping[str, Any]) -> "Config":
        """Wrap resolved values without loading configuration sources again.

        Nested objects are views over data already resolved by the root.
        Calling the public constructor here would reread environment variables
        and discover .env files, even if the root explicitly disabled them.
        """
        wrapped = dict.__new__(cls)
        dict.__init__(wrapped, data)
        for name, value in {
            "_prefix": None,
            "_load_dotenv_file": False,
            "_env_remap_fallback": "nested",
            "_app_prefixes": {},
            "_track_provenance": False,
            "_provenance": None,
            "_env_exclude": frozenset(),
            "_dotenv_vars": frozenset(),
            "_dotenv_source": "",
        }.items():
            object.__setattr__(wrapped, name, value)
        cls._wrap_nested_items(wrapped)
        return wrapped

    @staticmethod
    def _wrap_nested_items(data: Union[dict[str, Any], list[Any], "Config"]):
        """Recursively wraps nested dicts in Config objects *in-place*."""
        if isinstance(data, (dict, Config)):  # Operate on dict or Config directly
            for key in list(data.keys()):  # Iterate over keys snapshot
                value = data[key]
                if isinstance(value, dict):
                    if not isinstance(value, Config):
                        data[key] = Config._from_mapping(value)
                    Config._wrap_nested_items(data[key])  # Recurse into dict/Config
                elif isinstance(value, list):
                    Config._wrap_nested_items(value)  # Recurse into list
        elif isinstance(data, list):
            for i, item in enumerate(data):
                if isinstance(item, dict):
                    if not isinstance(item, Config):
                        data[i] = Config._from_mapping(item)
                    Config._wrap_nested_items(
                        data[i]
                    )  # Recurse into dict/Config in list
                elif isinstance(item, list):
                    Config._wrap_nested_items(item)  # Recurse into list in list

    def _validate_mandatory(self, keys: list[str]):
        """Checks for mandatory keys using get_by_dot."""
        missing = []
        log.debug(f"DEBUG [confy._validate_mandatory]: Checking mandatory keys: {keys}")
        for k in keys:
            try:
                get_by_dot(self, k)  # Attempt to retrieve the key
            except (KeyError, TypeError) as e:
                log.debug(
                    f"DEBUG [confy._validate_mandatory]: Mandatory key '{k}' MISSING or path invalid. Error: {e}"
                )
                missing.append(k)
        if missing:
            raise MissingMandatoryConfig(missing)

    # --- Attribute Access Magic Methods ---
    # Private attributes stored in __dict__:
    # _prefix, _load_dotenv_file, _app_prefixes, _track_provenance, _provenance
    _PRIVATE_ATTRS = frozenset(
        {
            "_prefix",
            "_load_dotenv_file",
            "_app_prefixes",
            "_track_provenance",
            "_provenance",
            "_env_exclude",
            "_dotenv_vars",
            "_dotenv_source",
        }
    )

    def __getattr__(self, name: str) -> Any:
        # Store internal state with leading underscore
        if name in self._PRIVATE_ATTRS:
            return self.__dict__.get(name)  # Access directly from instance dict
        if name.startswith("_"):
            raise AttributeError(
                f"'{type(self).__name__}' object has no attribute '{name}'"
            )
        try:
            return self[name]
        except KeyError:
            raise AttributeError(
                f"'{type(self).__name__}' object has no attribute '{name}'"
            ) from None

    def __setattr__(self, name: str, value: Any):
        # Store internal state with leading underscore
        if name in self._PRIVATE_ATTRS:
            self.__dict__[name] = value  # Store directly in instance dict
            return
        if name.startswith("_"):
            super().__setattr__(name, value)
            return
        wrapped_value = value
        if isinstance(value, dict) and not isinstance(value, Config):
            wrapped_value = Config._from_mapping(value)
            self._wrap_nested_items(wrapped_value)
        elif isinstance(value, list):
            new_list = copy.deepcopy(value)
            self._wrap_nested_items(new_list)
            wrapped_value = new_list
        self[name] = wrapped_value

    def __delattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(f"Cannot delete private attribute: {name}")
        try:
            del self[name]
        except KeyError:
            raise AttributeError(
                f"'{type(self).__name__}' object has no attribute '{name}'"
            ) from None

    # --- Dictionary-like Methods supporting dot-notation ---
    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve a value using dot-notation, returning default if not found."""
        try:
            return get_by_dot(self, key)
        except (KeyError, TypeError):
            return default

    def __contains__(self, key: Any) -> bool:
        """Check for key existence, supporting dot-notation for string keys."""
        if not isinstance(key, str) or key.startswith("_"):
            return super().__contains__(key)
        try:
            get_by_dot(self, key)
            return True
        except (KeyError, TypeError):
            return False

    # --- Utility Methods ---
    def as_dict(self) -> dict[str, Any]:
        """Return the configuration as a standard Python dictionary."""
        plain_dict = {}
        for key, value in self.items():
            if isinstance(value, Config):
                plain_dict[key] = value.as_dict()
            elif isinstance(value, list):
                plain_dict[key] = [
                    item.as_dict() if isinstance(item, Config) else copy.deepcopy(item)
                    for item in value
                ]
            else:
                plain_dict[key] = copy.deepcopy(value)
        return plain_dict

    # --- App Namespace Accessor (Phase 1) ---
    def app(self, name: str) -> "Config":
        """Access an application's namespaced configuration.

        Provides typed access to a sub-section of the config identified
        by an application name (top-level key).

        If the key doesn't exist, returns an empty Config (never raises).
        If the key exists but isn't yet a Config, wraps it.

        Args:
            name: Application namespace (e.g., ``"llmcore"``, ``"semantiscan"``).

        Returns:
            Config object for that application's settings.

        Examples:
            >>> cfg = Config(app_defaults={"myapp": {"debug": True}})
            >>> cfg.app("myapp").debug
            True
            >>> cfg.app("unknown")
            Config({})
        """
        sub = self.get(name)
        if sub is None:
            # Create empty namespace so subsequent attribute access
            # returns Config() instead of raising AttributeError
            sub = Config._from_mapping({})
            self[name] = sub
            return sub
        if isinstance(sub, dict) and not isinstance(sub, Config):
            # Wrap raw dict into Config for dot-notation access
            wrapped = Config._from_mapping(sub)
            self[name] = wrapped
            return wrapped
        return sub

    # --- Provenance Methods (Phase 2) ---
    def provenance(self, key: str) -> "ProvenanceEntry | None":
        """Get provenance info for a config key.

        Shows where the current value of a key came from.

        Args:
            key: Dot-notation key (e.g., ``"semantiscan.chunking.chunk_size"``).

        Returns:
            ``ProvenanceEntry`` with value, source, and key; or ``None`` if
            provenance tracking is disabled or key not found.

        Example:
            >>> cfg = Config(track_provenance=True, defaults={"a": 1})
            >>> cfg.provenance("a")
            a = 1  ← defaults
        """
        if self._provenance is None:
            return None
        return self._provenance.get(key)

    def provenance_history(self, key: str) -> list:
        """Get the full override chain for a key (oldest first).

        Shows how a value was set and overridden across sources.

        Args:
            key: Dot-notation key.

        Returns:
            List of ``ProvenanceEntry`` from first set to current value.
            Empty list if tracking is disabled or key unknown.
        """
        if self._provenance is None:
            return []
        return self._provenance.get_history(key)

    def provenance_dump(self) -> dict[str, str]:
        """Dump all provenance as ``{key: source}`` dict.

        Useful for debugging entire config state.

        Returns:
            Dict mapping dot-notation keys to their source strings.
            Empty dict if provenance tracking is disabled.
        """
        if self._provenance is None:
            return {}
        return {k: v.source for k, v in self._provenance.all_entries().items()}

    @staticmethod
    def _effective_value_at(data: Any, key: str) -> Any:
        """Resolve a dot-notation provenance key against ``data``.

        Returns ``_MISSING``-like sentinel when the path cannot be resolved.
        Tries the dot-split traversal first and, as a fallback for keys that
        were stored under a literal dotted key, the whole key as a single
        top-level mapping key.
        """
        node: Any = data
        for part in key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                node = _PROVENANCE_PATH_UNRESOLVED
                break
        if node is not _PROVENANCE_PATH_UNRESOLVED:
            return node
        if isinstance(data, dict) and key in data:
            return data[key]
        return _PROVENANCE_PATH_UNRESOLVED

    @staticmethod
    def _provenance_value_matches(a: Any, b: Any) -> bool:
        """Type-aware equality used to validate recorded provenance values."""
        if isinstance(a, bool) != isinstance(b, bool):
            return False
        try:
            return bool(a == b)
        except Exception:
            return False

    def _replay_deferred_provenance(
        self, file_data: dict, deferred: "ProvenanceStore"
    ) -> None:
        """Merge a deferred file-phase provenance store into the main store.

        Entries are replayed in their original recording order (so override
        chains are preserved), skipping any key whose recorded value no longer
        matches the effective value in ``file_data`` — stale or ambiguous
        provenance must not win. Validating against ``file_data`` (not the
        final merged data) ensures a leaf that a later file replaced away
        cannot win merely by matching a surviving default value.
        """
        for key in list(deferred.all_entries()):
            history = deferred.get_history(key)
            current = history[-1] if history else None
            if current is None:
                continue
            effective = self._effective_value_at(file_data, key)
            if effective is _PROVENANCE_PATH_UNRESOLVED:
                continue
            if not self._provenance_value_matches(effective, current.value):
                continue
            for entry in history:
                if self._provenance is not None:
                    self._provenance.record(key, entry.value, entry.source)

    def _has_competing_dotted_key(self, path_tuple: tuple[str, ...]) -> bool:
        """Detect an alternative structural spelling of a nested path.

        The legacy provenance store is keyed by dot-joined strings, so a
        nested path ``("a", "b")`` and a literal mapping key ``"a.b"``
        collapse to the same provenance key. Whenever the active mapping
        contains such a competing literal key (two or more of the remaining
        components joined by dots) at any level of the path, attribution is
        ambiguous and the snapshot must withhold provenance.

        All lookups are literal (``dict.get``), because ``Config.__contains__``
        resolves dot-notation and would mask exactly the ambiguity tested
        here. Components with literal dots already report unknown elsewhere.
        """
        node: Any = self
        for i, component in enumerate(path_tuple):
            remaining = path_tuple[i:]
            if len(remaining) >= 2 and isinstance(node, dict):
                for j in range(2, len(remaining) + 1):
                    if dict.__contains__(node, ".".join(remaining[:j])):
                        return True
            if i + 1 < len(path_tuple):
                if not isinstance(node, dict):
                    return False
                node = dict.get(node, component, _PROVENANCE_PATH_UNRESOLVED)
                if node is _PROVENANCE_PATH_UNRESOLVED:
                    return False
        return False

    def _snapshot_history(
        self,
    ) -> "_Callable[[tuple[str, ...]], tuple[str, ...]] | None":
        """Build the trusted history callback for snapshot projection.

        Returns ``None`` when provenance tracking is disabled. The callback
        refuses paths containing literal dots (ambiguous against dot-notation
        provenance keys) and paths whose current effective value no longer
        matches the last recorded provenance value.
        """
        if self._provenance is None:
            return None
        store = self._provenance

        def _history(path_tuple: tuple[str, ...]) -> tuple[str, ...]:
            if any("." in component for component in path_tuple):
                return ()
            key = ".".join(path_tuple)
            # Withhold provenance when a literal dotted mapping key could
            # produce the same dot-joined provenance key as this nested path.
            if self._has_competing_dotted_key(path_tuple):
                return ()
            current = store.get(key)
            if current is None:
                return ()
            effective = self._effective_value_at(self, key)
            if effective is _PROVENANCE_PATH_UNRESOLVED:
                return ()
            if not self._provenance_value_matches(effective, current.value):
                return ()
            return tuple(entry.source for entry in store.get_history(key))

        return _history

    def snapshot_view(
        self,
        selector: tuple[str, ...] = (),
        *,
        disclosure_policy: "_Callable[[tuple[str, ...], Any], str]",
        source_labeler: "_Callable[[str], str | None] | None" = None,
    ) -> "_SnapshotView":
        """Project this effective configuration into a safe snapshot view.

        Delegates to
        :func:`confy.provenance.project_snapshot` using this config's optional
        provenance. See the project_snapshot documentation for the policy and
        descriptor semantics.
        """
        if not isinstance(selector, tuple) or not all(
            isinstance(component, str) for component in selector
        ):
            raise TypeError("selector must be a tuple of literal string key components")
        # Pass this config itself: project_snapshot resolves the selector and
        # keeps full row paths starting at the requested selector.
        return _project_snapshot(
            self,
            tuple(selector),
            disclosure_policy=disclosure_policy,
            source_labeler=source_labeler,
            history=self._snapshot_history(),
        )

    # --- Standard Representation Methods ---
    def __repr__(self) -> str:
        return f"{type(self).__name__}({super().__repr__()})"

    def __str__(self) -> str:
        """Return a JSON representation of the configuration."""
        try:
            return json.dumps(self.as_dict(), indent=2)
        except Exception:
            return repr(self)
