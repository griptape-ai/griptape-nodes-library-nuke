---
title: Setting up Nuke
description: Where the library finds Nuke, how to add an installation, the license, and the Nuke settings.
---

The nodes in this library do not include Nuke. They run the copy of Foundry Nuke that is installed on your machine, so they need to know where it is and how to get a license for it. This page explains how the library finds Nuke, how to add an installation it does not find, and what to check when the **Nuke Version** list on the Nuke Script node is empty or Nuke cannot find its license.

Some settings here are environment variables. These are named values that the operating system passes to a program when it starts. Pipeline teams often use them to tell Nuke where its license and plugins are. If your studio set Nuke up for you, ask your pipeline team for the values.

## What you need

- A Foundry Nuke installation on the same machine as Griptape Nodes. The Annotator is a panel the library adds to Nuke (see [The Griptape Annotator panel](annotator-panel.md)). Annotator builds ship for Nuke 14, 15, 16 and 17.
- A Nuke licence. If Nuke needs an environment variable to find it, see [Foundry licence](#foundry-licence).

Publishing a workflow as a gizmo does not start Nuke, so it needs neither. See [Publishing a workflow as a gizmo](publishing-a-gizmo.md).

## Finding Nuke

The **Nuke Version** list on a Nuke Script node holds the installations from Engine Settings first, then the ones the library finds. It looks when you add the node and when you click **Refresh UI** on it, so click that after installing a new version. An installation the library finds uses the Nuke major version in the executable path to pick its Annotator build.

| System | Where it looks |
|--------|----------------|
| macOS | `/Applications/Nuke*` |
| Windows | `%ProgramFiles%\Nuke*` and `%ProgramFiles(x86)%\Nuke*` |
| Linux | `/usr/local/Nuke*`, `/opt/Nuke*` and `~/Nuke*` |

It also looks for a program named `Nuke` or `nuke` on your `PATH`. The Nuke crash reporter is left out.

## Adding Nuke from another location

Edit `nuke.installations` in the engine's `griptape_nodes_config.json` on the machine running the engine. The default location is `$XDG_CONFIG_HOME/griptape_nodes/griptape_nodes_config.json` (`~/.config/griptape_nodes/griptape_nodes_config.json` when `XDG_CONFIG_HOME` is unset). When `GTN_ENGINE_CONFIG_DIR` is set, look in that directory. Restart the engine after editing the file, then click **Refresh UI** on existing Nuke Script nodes.

Each entry describes one Nuke installation. This example uses a list:

```json
{
  "nuke": {
    "installations": [
      {
        "display_name": "Nuke 16.0v7",
        "executable_path": "/opt/nuke/16.0v7/Nuke16.0",
        "annotator_nuke_version": 16
      }
    ]
  }
}
```

| Field | Required | Meaning |
|-------|----------|---------|
| `display_name` | Yes | The name shown in **Nuke Version**. |
| `executable_path` | For direct launches | Absolute path to the Nuke program, written as a JSON string. See [Choosing which Nuke runs](#choosing-which-nuke-runs). |
| `annotator_nuke_version` | No | The Nuke major version. It picks which Annotator build **Open in Nuke** loads. A version with no Annotator build of its own uses the nearest lower one. Default 16. |
| `env_overrides` | No | Extra environment variables, as name and value pairs, for Nuke runs with this installation. |
| `launch_mode` | No | `direct` starts Nuke itself and is the default. `rez` starts it through `rez-env` (the command of the rez package manager), with the packages listed in `launch_args`, or `nuke` if none. `custom` starts the command in `launch_args`, or `executable_path` if `launch_args` is empty. These modes apply when renders and baked copies use a selected installation. **Open in Nuke** launches the chosen executable directly. |
| `launch_args` | No | One JSON string containing the Rez packages or the custom launch command. |
| `notes` | No | Your own notes. Not used. |

You can also use an object keyed by display name. This Rez entry supplies a command for renders and baked copies:

```json
{
  "nuke": {
    "installations": {
      "Studio Nuke": { "launch_mode": "rez", "launch_args": "nuke-16" }
    }
  }
}
```

`launch_args` uses POSIX quoting on Linux and macOS. On Windows, use double quotes around
arguments containing spaces. Double a trailing backslash immediately before a closing quote.
Single quotes are literal characters on Windows. Use double quotes when migrating an existing
Windows configuration that used POSIX single quotes.

JSON requires its own escaping for quotes and backslashes. This Windows custom entry passes
`C:\Program Files\Nuke\` as one argument:

```json
{
  "launch_mode": "custom",
  "launch_args": "\"\\\\server\\share\\Studio Tools\\launch.exe\" --directory \"C:\\Program Files\\Nuke\\\\\""
}
```

The `{display_name}` and `{script}` placeholders in custom commands keep their values within
the argument where they appear.

If an installation has an invalid `launch_args` or `executable_path` type, the Nuke Script node
names the installation and field and explains how to fix it. Fix the entry before using the
installation list, even when you want a different installation. An explicit **Nuke Executable
(override)** can still launch Nuke directly.

A Rez or custom launcher must keep Nuke in the foreground and wait for it to exit. It must forward termination to Nuke and wait for it to stop, or replace itself with Nuke where the platform supports this. The job provider can terminate only the process it started. A launcher that leaves Nuke running can cause it to keep rendering after job cleanup. The editor's Cancel button does not currently stop an in-progress Nuke subprocess.

## Other Nuke settings

Set these alongside `installations` in the same config file.

| Setting | Meaning |
|---------|---------|
| `nuke.executable` | Absolute path to the fallback Nuke program. See [Choosing which Nuke runs](#choosing-which-nuke-runs). |
| `nuke.env` | Environment variables for every Nuke run. An installation's `env_overrides` win over these. |
| `nuke.nuke_path` | Extra folders for `NUKE_PATH`, the list of folders where Nuke looks for plugins and gizmos. When this list is not empty, renders and baked copies use it in place of the `NUKE_PATH` from your environment. **Open in Nuke** puts them after the Annotator's own folder and before your environment's `NUKE_PATH`. |
| `nuke.annotator_nuke_version` | The Annotator major for a global launch with no selected installation, or when neither `--version` nor the path gives a version. Default 16. |

## Foundry licence

In **Settings > API Keys & Secrets**, use **Add Secret** to store `FOUNDRY_LICENSE`. The library passes the value to Nuke as `foundry_LICENSE`. If more than one value is available, the order is:

1. `foundry_LICENSE` in the active installation's `env_overrides`.
2. `foundry_LICENSE` in `nuke.env`.
3. `foundry_LICENSE` already set in the engine process environment.
4. The Secrets panel value.

## Choosing which Nuke runs

The **Nuke Executable (override)** field on the Nuke Script node holds an absolute path to a Nuke program. It is in the **Advanced** group, which starts collapsed.

If a workflow or Engine Setting uses a relative executable path for a direct launch, replace it with an absolute path before running the workflow. This also applies to custom mode with blank `launch_args`. Explicit Rez and custom wrapper commands can still use command lookup.

**Open in Nuke**, renders, and **Save Baked Copy** choose Nuke in this order:

1. **Nuke Executable (override)**, if filled in. All three actions launch this executable directly with global Nuke settings. The selected installation's launch mode, arguments, and environment overrides are skipped. If the executable is missing, the action reports its path and stops.
2. The selected **Nuke Version**. Renders and baked copies use the installation's launch mode. **Open in Nuke** launches its executable directly when configured. A configured path that cannot be used is reported as an error.
3. The `nuke.executable` Engine Setting, when no installation is selected. **Open in Nuke** also uses this executable when the selected Rez or explicit custom entry omits its executable path. In that case the selected installation's `env_overrides` take precedence over `nuke.env`. Renders and baked copies still use the wrapper.

For an override or a wrapper's GUI fallback, **Open in Nuke** runs the executable with `--version` and reads the major version from the `Nuke 17.0v1 ...` line it prints. If that fails, times out after 10 seconds, or prints no such line, it looks for a versioned Nuke name in the executable, such as `Nuke17.0.exe`, then in the nearest matching parent folder, such as `Nuke15.1v3` or `Nuke16.0v7.app`. An installation the library finds takes its version from the path. If the path has none, or a configured installation sets `annotator_nuke_version` to `0`, **Open in Nuke** asks the executable the same way. It accepts major versions from 10 to 30. If neither gives a version, it uses `nuke.annotator_nuke_version`.
