# Unreleased · Reloads, excluded variables and table keys

Three loader changes, found by an application that loads its configuration
more than once in a process.

- **A reloaded `.env` file is read again.** Confy remembers which variables it
  put into `os.environ` from a `.env` file. A later load of the same file takes
  up values the file changed and withdraws values it no longer has (all of
  them when the file is gone), unless
  something else changed the variable meanwhile. Before, the first load's values
  stayed and won. Values from the file keep going into `os.environ`, and the
  environment's own values still win over the file.
- **`.env` values have their own provenance.** They are labelled
  `dotenv:<path>` instead of `env:<PREFIX>*`, and `cfg.dotenv_variables()`
  names the variables a load took from the file.
- **`env_exclude`** names variables (case-insensitive) never read as keys,
  even under the prefix: an application's own `MYAPP_HOME` or `MYAPP_SERVER`.
- **`promote_toml_keys=False`** keeps every key of a TOML table in its table.
  The default keeps the legacy promotion to the root.

Existing callers keep their behaviour, except that a reload now sees the
`.env` file as it is.

# Confy 0.4.6 · Required configuration layers

Callers can pass `required_file_paths` to the loader when a selected
configuration file must exist and parse successfully. Every required path
must also appear among the selected file paths. A `RequiredConfigFileError`
identifies the path and distinguishes a missing file from a load failure.
Import the exception from `confy.exceptions` or `confy.loader`.
Existing callers keep their layer order and optional-file behavior.

# Confy 0.4.5 — registered namespaces keep their own keys

One fix in the loader, and a smaller source archive.

- **A registered application namespace keeps its TOML keys.** When a config
  file is loaded with `app_defaults` or `app_prefixes`, a table that belongs to
  one of those namespaces is no longer treated as a legacy section: keys in it
  that happen to match a root default stay where they were written instead of
  being promoted to the root. Legacy promotion still applies to every other
  section.
- **The source archive no longer contains a link to a local virtual
  environment.** A `venv` symlink had been committed; it is removed and ignored.

Nothing else changes. Install with `pip install namandu-confy`.

# Confy 0.4.4 — published as `namandu-confy`

The distribution is now named `namandu-confy`. The PyPI project named `confy`
belongs to an unrelated package, so this library could not be installed from
PyPI by name, and a requirement written as `confy>=...` could be satisfied by
that other package.

What changes for you:

- Install with `pip install namandu-confy`.
- In another project's requirements, write `namandu-confy>=0.4.4` where it said
  `confy>=...`.
- If an environment has the old distribution installed, remove it first:
  `pip uninstall confy`, then install `namandu-confy`. Both provide the same
  `confy` package directory.

What does not change: `import confy`, the `confy` command, and every API.
`importlib.metadata.version("confy")` no longer finds the package; read
`confy.__version__` or ask for `"namandu-confy"`.

---

# Confy 0.4.3 — nested configuration source isolation

Nested mappings now use a pure internal wrapper instead of recursively
constructing source-loading `Config` instances. Outer `load_dotenv_file=False`
and environment prefixes remain effective through nested tables, list items,
namespace access, and dynamically created mappings. Nested access no longer
silently reintroduces `.env` or unprefixed environment values.

Validation: the full suite passed 849 tests, including regression coverage in
`tests/robustness/test_nested_source_isolation.py`.

---

# Confy Release Notes - June 2026 Boundary Guardrail Release

Prepared for merging `av/improvements_june-2026` into `main`.

Baseline: changes since merge base `efa65b0a73af` with `origin/main`.

## Release Story

This is intentionally a small release. The branch explored shared token counters and capability descriptions, then reverted both changes to keep Confy focused on its core responsibility: configuration loading and overrides. The net result is a boundary test that prevents future ecosystem helpers from drifting back into the config library.

## Highlights

- Adds `tests/unit/test_domain_boundaries.py` to lock Confy's config-only scope.
- Documents the architectural decision that token counting belongs in LLMCore, not Confy.
- Documents the architectural decision that shared capability descriptions should stay outside Confy.
- Keeps the public runtime package unchanged after reverting the exploratory helper APIs.

## Developer Impact

Downstream packages should not depend on Confy for token estimation, model capability metadata, or agent/runtime descriptions. Confy remains the minimal configuration foundation used by the ecosystem, and this test protects that boundary explicitly.

## Operator Impact

There is no expected runtime behavior change. This release reduces future maintenance risk by making the package boundary executable in CI.

## Compatibility Notes

- No new runtime APIs remain in the package after the reverts.
- Existing Confy users should see no behavior change.
- Ecosystem packages that need token accounting should use LLMCore's token counters.

## Validation Focus

Reviewers should focus on:

- The domain-boundary test and whether it captures the intended package ownership rule.
- Confirming that no token or capability helper modules remain exported from Confy.

## By the Numbers

- 5 commits since the merge base.
- 1 file changed after the reverts.
- 62 insertions before this release-note commit.

## Representative Commits

- `4b873c1` and `9164464` - exploratory token/capability helpers.
- `1727ec5` and `18a72d2` - revert those helpers to preserve package boundaries.
- `fb5c8ef` - add the domain boundary regression test.
