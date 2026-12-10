# griptape-nodes-library-nuke

A Griptape Nodes library for Foundry Nuke integration. Two integration directions:

1. **Griptape → Nuke** (shipped, v0.2.0): Publish a Griptape workflow as a versioned `.gizmo` installable in Nuke. See `publish_gizmo/`.
2. **Nuke → Griptape** (shipped): A `NukeScriptNode` that accepts a `.nk` script, runs it headlessly via `nuke -t`, and surfaces annotated inputs/outputs as typed ports in the Griptape canvas.

---

## Key Files

```
nuke_nodes/              Griptape node classes (NukeScriptNode, NukeConfiguration; deprecated NukeStartFlow/NukeEndFlow)
  nuke_script_node.py      NukeScriptNode — dynamic ports, expose-knob, Open in Nuke, render
  artifacts.py             CameraMatrixArtifact for 4×4 camera-to-world matrix outputs
publish_gizmo/           Gizmo publisher — packages workflows as versioned .gizmo files
  nuke_discovery.py        Nuke installation auto-discovery (macOS/Windows/Linux)
  nuke_gizmo_builder.py    Generates .gizmo TCL from a workflow shape
  run_button.py            Executes inside Nuke's Python; PySide6/PySide2 progress dialog
  output_paths.py          Output Directory resolution + macro/artifact → Nuke-openable paths
nuke_runner/             Headless runner — scripts that run inside nuke -t (stdlib only)
  runner.py                Entry point; reads manifest, runs Write nodes, collects outputs
  introspect.py            Knob schema introspection; writes JSON to temp file
  baker.py                 Bakes knob override values into a copy of the .nk before render
  read_input.py            Points an annotated Read node at an input, carrying a sequence's frame range
  exporter.py              Extracts camera matrices and converts meshes to GLB for 3D outputs
  manifest.py              JobManifest dataclass and schema
execution/               Execution layer — launches and polls Nuke subprocesses
  provider.py              JobStatus and JobResult types
  direct.py                DirectSubprocessProvider
  installations.py         NukeInstallation, per-install launch modes and env overrides
script_parser/           Pure-Python .nk parser (no Nuke dependency)
  parser.py                Parses .nk into node/knob tree
  annotation.py            Reads gt_* knobs; GriptapeAnnotation and ExposedKnob dataclasses
  sidecar.py               Reads/writes .gt.json sidecar files
  knob_filter.py           Drops Obsolete_Knob and internal panel knobs from sidecar schema
  knob_type_map.py         Maps Nuke knob types to Griptape parameter types
nuke_plugin/             Griptape Annotator — dockable panel that runs inside Nuke GUI
  panel.py                 PySide2 panel: Annotate tab, Overview tab, expose-knob UI
  installer.py             get_plugin_path() — resolves versioned plugin directory
  nuke14/ … nuke17/        Version-specific menu.py registrations
tests/integration/fixtures/canary/  Shared canary-workflow builder used by tests/integration
  canary_workflow_builder.py  Registers canary_library, builds/saves/publishes the canary gizmo bundle
presets/                 (planned) Bundled preset .nk scripts
griptape-nodes-library.json   Library manifest — register nodes here
pyproject.toml           Dependencies and tool config
Makefile                 All dev workflows (check, fix, version, deps)
```

---

## Coding Rules

**Language and runtime**
- Griptape-side code: Python 3.12 (matches `pyproject.toml`).
- Nuke-runner scripts (`nuke_runner/runner.py`, `nuke_runner/baker.py`, `nuke_runner/introspect.py`, `nuke_runner/read_input.py`): Python 3.10+ (must run inside Nuke 15+'s bundled interpreter). These files must be **stdlib only** — no third-party imports. `nuke` itself is available.
- PySide6 first, PySide2 fallback. Match the pattern in `publish_gizmo/run_button.py`.

**Dependencies**
- Use `uv` only — never `pip install` directly.
- Dev tooling lives in `.venv-dev`; `.venv` beside the manifest belongs to the engine. Run tools through `make` targets, or set `UV_PROJECT_ENVIRONMENT=.venv-dev` for a direct `uv sync` or `uv run`. Installing the dev group into `.venv` makes the library load FLAWED. See CONTRIBUTING.md.
- Adding a new dependency: edit `pyproject.toml`, then run `make deps/sync` to sync `pip_dependencies` into the library JSON.

**Style**
- Ruff (format + lint) and pyright for type checking. Run `make check` before every commit.
- `make fix` auto-corrects format and lint issues.
- No comments unless the WHY is non-obvious (a hidden constraint, a workaround, a subtle invariant). Do not describe what the code does.
- One-sentence docstrings max on public classes. No multi-line docstrings.
- `nuke_host_api/` is a long-lived plugin protocol; preserve engine constraints, reserved values, and versioning decisions.
- `from __future__ import annotations` first in every file. Stdlib → third-party → local import order.

---

## Hard Constraints

**Never write `.nk` file content by hand.**
Nuke's format is a TCL dialect with delta-from-defaults encoding and many undocumented edge cases. Always generate scripts via `nuke -t <script.py>` using Nuke's own Python API. The preset scripts in `presets/` must be created and validated by actually running them through Nuke.

**`nuke_runner/` scripts must stay stdlib-only.**
These run inside Nuke's bundled Python where only the standard library and the `nuke` module are available. Never add a third-party import to `runner.py` or `introspect.py`.

**Forward slashes for all paths passed to or from Nuke.**
Nuke's TCL layer treats backslashes as escape characters when saving `.nk` files. Always call `.replace("\\", "/")` on paths before passing them into Nuke knobs or writing them to manifests.

**Never hardcode license server addresses.**
The `foundry_LICENSE` environment variable is set by the Griptape secrets panel and injected into the subprocess at launch. Never embed a license server string in code.

**Never call `subprocess.Popen()` from node code directly.**
All Nuke process launch goes through `DirectSubprocessProvider` (`execution/direct.py`). Node code calls `provider.submit(manifest)` only.

**Never modify a `.nk` file by string manipulation.**
Annotations are stored in `.gt.json` sidecars (preferred) or as `gt_*` user knobs written by Nuke's own Python API — not by string-patching the file.

---

## VFX Platform

Target VFX Platform CY2024 (Nuke 14+, Python 3.10) as minimum; CY2025 (Nuke 16, Python 3.11, PySide6) as primary.

---

## Testing

### Structure

```
tests/
  unit/              Pure-Python tests — no Nuke, no subprocess, no network
  integration/       Tests that invoke a real Nuke installation
```

### Rules

**Write a test for every new module.** The rule is simple: if you add a file to `script_parser/`, `execution/`, `nuke_runner/manifest.py`, or any utility module, a corresponding `tests/unit/test_<module>.py` must land in the same commit.

**Unit tests must not depend on Nuke.** `script_parser/`, `execution/provider.py`, `execution/direct.py`, and `execution/installations.py` are pure Python — test them without spawning any process. Use `unittest.mock` for subprocess interactions.

**Integration tests skip when Nuke is absent.** Gate every integration test with:
```python
import pytest, os
nuke_exe = os.environ.get("NUKE_EXECUTABLE")
pytestmark = pytest.mark.skipif(not nuke_exe, reason="NUKE_EXECUTABLE not set")
```
Run integration tests locally with `NUKE_EXECUTABLE=/path/to/nuke make test/integration`.

**Test the manifest schema end-to-end.** Write a test that round-trips a JobManifest through `manifest.py` and asserts every field is preserved.

**Test the sidecar with real `.nk`-like strings.** The parser must handle the delta-from-defaults format correctly. Keep small `.nk` fixture strings in `tests/unit/fixtures/` — do not generate them with Nuke in unit tests.

**Name tests after what they assert, not what they call.** `test_sidecar_warns_when_script_hash_changed` not `test_sidecar_load`.

### What requires an integration test

| Component | Unit testable? | Integration test needed? |
|---|---|---|
| `script_parser/parser.py` | Yes — feed fixture strings | No |
| `script_parser/annotation.py` | Yes — read fixture `.gt.json` | No |
| `execution/provider.py` | Yes — types only, no logic | No |
| `execution/direct.py` | Yes — mock `Popen` | Yes — real Nuke exe |
| `execution/installations.py` | Yes — mock filesystem | No |
| `nuke_runner/runner.py` | No (stdlib + nuke) | Yes — real Nuke exe |
| `nuke_runner/introspect.py` | No (stdlib + nuke) | Yes — real Nuke exe |
| `nuke_plugin/panel.py` | No (PySide2 + nuke) | Yes — real Nuke GUI |
| Annotation round-trip | Yes — fixture `.nk` | Yes — real Nuke for knob defaults |

---

## Common Workflows

```bash
make check                                        # format + lint + types + JSON validation
make fix                                          # auto-fix format and lint
make deps/sync                                    # sync deps after pyproject.toml changes
make test/unit                                    # run unit tests (no Nuke needed)
NUKE_EXECUTABLE=/path/to/nuke make test/integration   # integration tests
make version/patch                                # bump patch version
```

---

## Registering a New Node

1. Create the node class in `nuke_nodes/<name>.py`.
2. Add an entry to the `"nodes"` array in `griptape-nodes-library.json` under the `"FoundryNuke"` category.
3. Run `make check`.

## Changelog

`CHANGELOG.md` follows [Keep a Changelog 2.0.0](https://keepachangelog.com/en/2.0.0/). Each version is the `library_version` in `griptape-nodes-library.json`. Its readers are artists using these nodes and the agents that build workflows with them.

**Add an entry for every user-facing change** - In the same PR, add a file to `changelog.d/` holding the entry. User-facing means anything a user notices after updating the library: a node added, removed, or renamed; a parameter, default, or output that differs; a provider model added or retired; a saved workflow that loads or runs differently. After adding one, tell the user so they can review the wording.

**One file per entry, named for its type** - Never edit `## [Unreleased]` in `CHANGELOG.md` directly; `make check/changelog` rejects it. Create `changelog.d/<type>-<slug>.md`, where `<type>` is one of `added`, `changed`, `deprecated`, `removed`, `fixed`, or `security`, and `<slug>` is a few lowercase words joined by hyphens. The whole file is the bullet, with no heading. `make changelog` prints `[Unreleased]` with these files folded in. `changelog.d/README.md` is the same contract for humans.

**Skip what users never see** - Refactors, tests, CI, docs-only changes, and dev dependency bumps get no entry. Neither does a fix for a bug that never shipped in a version: edit or delete the entry that introduced it.

**Describe the result, not the code** - Name the node and parameter in backticks or by their editor label, say what the user sees now, present tense, one or two sentences. `Fixed` if the old behavior was a bug, `Changed` if it was intentional. Link the GitHub issue on its own last line. Leave out PR numbers and `@handles`. Wrap at about 100 characters, continuation lines indented two spaces.

**Mark breaking changes** - A change that makes a saved workflow stop working, or give a different result, without edits starts with `**Breaking:**`. Say what breaks and what to do about it.

**Leave `CHANGELOG.md` to the version bump** - Do not add version headings or link definitions. `make version/patch`, `make version/minor`, `make version/major`, and `make version/set` fold the `changelog.d/` entries into the new version section and delete them. Fixing a mistake in a released entry is fine.
