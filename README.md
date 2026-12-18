[![XERJ Corpus Hub contributor](https://hub.xerj.org/contributors/tgalpha/badge.svg)](https://hub.xerj.org/contributors/tgalpha)

# wp-enhanced

A wrapper around the Wwise `wp.py` helper that streamlines Premake, builds, packaging, deployment, and distribution of Wwise plug-ins.

**Requirements:** Python 3.9+, Wwise SDK with `WWISEROOT` / `WWISESDK` set (see below).

---

## Install

1. **Install the CLI**

   ```bash
   pip install wp-enhanced
   ```

2. **Environment variables**

   - **Windows:** set `WWISEROOT` and `WWISESDK` via Wwise Launcher (or manually).

     ![Wwise environment from Launcher](https://github.com/user-attachments/assets/624e498d-1f86-4839-9469-a7106e60a6fc)

   - **macOS:** set `WWISEROOT` and `WWISESDK` manually.

3. **Verify**

   ```bash
   wpe -h
   ```

Subcommands are often shown as short aliases (e.g. `wpe n`). Run `wpe -h` for full names and `wpe <subcommand> -h` for per-command help.

---

## New project

Create a project (equivalent to `python wp.py new`):

```bash
wpe n
```

This creates a `.wpe` directory at the project root:

```text
.wpe/
├── hooks/
│   ├── post_build.py
│   ├── pre_full_pack.py
│   └── pre_premake.py
└── wpe_project.toml
```

- **`wpe_project.toml`** — project settings for wp-enhanced.
- **`hooks/`** — optional scripts for build lifecycle steps (see [Hooks](#hooks)).

---

## Configure the project

Edit `$PROJECT_ROOT/.wpe/wpe_project.toml`. Configuration is grouped into: **version**, **platform targets**, **plug-in info**, and **parameters**.

### Version

Used when packaging the plug-in archive. Bump with:

```bash
wpe B
```

```toml
[project]
version = 1
```

### Platform targets

Controls which platforms Premake / builds target. Use `win_targets` on Windows and `mac_targets` on macOS.

Developing on **Windows** is recommended; macOS Authoring plug-ins are not supported in the same way.

```toml
[project]
version = 1
win_targets = [
    { platform = 'Authoring', architectures = ['x64'], toolset = 'vc160' },
    { platform = 'Windows_vc160', architectures = ['x64'] },
    { platform = 'Android', architectures = ['arm64-v8a', 'armeabi-v7a'] },
]
mac_targets = [
    { platform = 'iOS', architectures = ['iOS'] },
]
```

### Plug-in info

- **`MenuPath`** — groups plug-ins under the same path in the Wwise UI.
- **`platform_support`** — tells Wwise Authoring where the effect can be inserted and if it can be rendered offline.

```toml
[plugin_info]
MenuPath = 'custom'

[plugin_info.platform_support.Any]
CanBeInsertOnBusses = true
CanBeInsertOnAudioObjects = true
CanBeRendered = true
```

### Parameters

The generated config includes example parameter definitions. Reference template:

- [`src/wpe/templates/.wpe/wpe_project.toml`](src/wpe/templates/.wpe/wpe_project.toml)

Generate code from parameters:

```bash
wpe gp
```

**Overwrite behavior:** if a file does **not** contain the marker `[wp-enhanced template]`, `wpe gp` may overwrite it from templates. Typical paths:

| Scope | Files |
|--------|--------|
| Core | `ProjectNameFXParams.cpp`, `ProjectNameFXParams.h`, `ProjectName.xml`, `ProjectNamePlugin.cpp`, `ProjectNamePlugin.h` |
| With `-g` / `--gui` | `ProjectNamePluginGUI.cpp`, `ProjectNamePluginGUI.h`, `resource.h`, `ProjectName.rc` |

Default parameter examples for new projects:

- [`src/wpe/templates/.wpe/wpe_parameters.toml`](src/wpe/templates/.wpe/wpe_parameters.toml)

---

## Common commands

| Action | Command | Notes |
|--------|---------|--------|
| Premake | `wpe p` | All targets from config, or restrict with `-plt` |
| Build | `wpe b` | Default **Debug**; use `-c` for configuration, `-plt` for platforms |
| Pack | `wpe P [-j N]` | Collects artifacts into `dist/`; **does not build**. Targets (Common, Documentation, each platform) are packaged in parallel (`-j`, same default as below), per-target logs go to `Output/wpe_logs/pack_<timestamp>/` |
| Full pack | `wpe FP [-j N]` | Build all platforms (Release/Profile/Debug) then pack for distribution. Platforms build in parallel and targets are packaged in parallel (`-j`, default: CPU core count - 6, at least 1); the terminal shows a progress dashboard and timing summary, all build/hook/pack output goes to `Output/wpe_logs/full_pack_<timestamp>/` |
| Deploy | `wpe d` | Deploy a packaged archive (see below) |
| Clean | `wpe clean` | Remove deployed plug-in files from a destination project (see below) |
| Build agent | `wpe ba` | HTTP service on a **build machine** for remote `premake` / `build` (see below) |
| Upload | `wpe ul` | Snapshot the plugin project and upload it to a build agent via `/upload`; prints the landed project root (see below) |
| Run hook | `wpe rh` | Run one `.wpe/hooks/<name>.py` with the same kwargs as automatic hooks (see [Hooks](#hooks)) |

### Deploy

After packaging:

```bash
wpe d -d <destination>
```

- **Wwise Authoring:** pass the Wwise installation root (e.g. directory containing `Authoring/.../Wwise.exe`).
- **Unreal (Wwise integrated):** pass the UE project root (folder containing `.uproject`).

Use `-a` / `--archive` to point at a specific `.zip`; if omitted, a recent archive under `dist/` is used.

### Clean

Remove files that were previously deployed with `wpe d`. Target detection is the same as deploy (Wwise Authoring vs Unreal):

```bash
wpe clean -d <destination>
# alias: wpe c -d <destination>
```

- **`-d` / `--dest-project`** (required) — Wwise installation root or UE project root, same as `wpe d`.
- **`-n` / `--name`** (optional) — plug-in name to match when deleting files. Defaults to the name of the current plug-in project (from `PremakePlugin.lua`).

Under the destination, wpe recursively finds paths whose names contain the plug-in name and deletes them (Authoring: under the Wwise root; UE: under `Plugins/Wwise/ThirdParty`).

**Caution:** this is a simple filename-based delete, not an uninstaller. Use with care outside local dev; verify paths before running in shared or production environments.

### Build agent (remote builds)

Use this when a platform must be built on another machine (typical case: **iOS** on a Mac, where driving Xcode over SSH is awkward or fails on permissions). You run a small **Flask** HTTP service on the machine that has the toolchain; your dev machine (or CI) calls it to sync Git, run `wpe p`, and `wpe b` on a **checkout path on that machine**.

**Start the agent** on the build host (install `wp-enhanced` and set `WWISEROOT` / `WWISESDK` there first):

```bash
wpe build-agent
# or: wpe ba
# optional: wpe ba -p 5000   (default port is 5000)
wpe ba --remote-root /path/to/remote-builds --keep 3
```

- **`-p` / `--port`** (optional) — port to listen on, default `5000`.
- **`--remote-root`** (required, one way or another) — root directory on the build machine where remote build sources are stored (git clones and uploaded archives). If you don't pass it on the command line, set it once with `wpe config set remote-build-root <dir>`; the agent fails to start when neither is configured.
- **`--keep`** (optional) — how many uploaded archive directories to keep under the remote root (oldest are cleaned on upload); `0` disables cleanup. Default `3`; the same value can be set persistently with `wpe config set remote-build-keep <N>`.

CLI arguments take precedence over `wpe config` values (`wpe config list` shows current settings).

The process listens on `0.0.0.0` and the given port. Only use on trusted networks or behind a firewall; there is no built-in authentication.

The agent offers two ways to put the project sources on the build machine (the **git chain** and the **archive chain**); both answer with the project root landed on the agent, and everything downstream is identical. The client picks a chain with the `_remote_source` constant in the template hook (see the end-to-end example below).

> **Version pairing:** the `/git_sync` request format changed (the client no longer sends a build-machine path; see the table). Old bodies are rejected with an error asking to upgrade — **the client hook template and the build agent must be upgraded together** (both ship with `wp-enhanced`, so upgrading the package on both machines is enough).

**HTTP API** (JSON routes are `POST` with `Content-Type: application/json`):

| Path | Body | What it runs on the agent |
|------|-------------|---------------------------|
| `/git_sync` | `repo_url`, `branch` | Clones `repo_url` into `<remote-root>/<repo name>/` on first request (full clone), then `git fetch origin` + `git checkout <branch>` + `git reset --hard origin/<branch>`; the response `root` is that dir |
| `/upload` | `multipart/form-data`, one ZIP file field named `archive` | Lands the ZIP into a server-generated `remote_<timestamp>/` dir under the remote root (rolling cleanup of older ones per `--keep`); the response `root` is that dir |
| `/premake` | `root`, `platform` | `wpe p -r <root> -plt <platform>` |
| `/build` | `root`, `platform`, `configuration` | `wpe b -r <root> -c <configuration> -plt <platform>` |

In every route, `root` comes from a previous `/git_sync` or `/upload` response — the client never names a build-machine path.

### Upload (archive chain)

`wpe ul` snapshots the current plugin project (entries relative to the project root, excluding `.git/`, `__pycache__/`, `*.tar.xz`, `.wpe/`) into a temp ZIP and multipart-POSTs it to `http://<host>:<port>/upload`. On success it prints the project root landed on the build machine — pass that root to `/premake` and `/build`. This is the alternative to `/git_sync` when you want to build uncommitted or unpushed local changes (e.g. a two-line experiment on the Mac) without the commit/push ceremony.

```bash
wpe ul                        # localhost:5000, current project
wpe ul -H 192.168.1.42        # agent on another machine
wpe ul -H my-mac -p 5001      # custom port
# -r/--root works here like in wpe p / wpe b (project root, default: cwd)
```

A dirty working tree only prints a note (the upload continues); failures are reported distinctly: local packaging (zip) vs. transport (agent unreachable) vs. landing (agent answered but refused/failed to unpack).

`root` must be a project root previously returned by `/git_sync` or `/upload` (the tree that contains `PremakePlugin.lua`). Responses include `succeeded` and command output fields; non-success uses HTTP 500.

**End-to-end example:** the template hook [`src/wpe/templates/.wpe/hooks/pre_full_pack.py`](src/wpe/templates/.wpe/hooks/pre_full_pack.py) shows an optional **remote iOS** flow. Set `_build_agent_host`, `_build_agent_account` (and `_build_agent_port` if you changed `-p` on the agent), then during `wpe FP` the hook asks the agent for the sources, premakes iOS, builds Debug/Profile/Release, and copies binaries back via `scp`. The `_remote_source` constant at the top picks how the agent gets the sources:

- `_remote_source = 'git'` (default) — the **git chain**. Set `_repo_url` to your repo URL; the hook calls `/git_sync {repo_url, branch}` with the current local branch, so it needs a committed **and pushed** worktree (it prompts before continuing otherwise). The agent keeps one clone per repo under the remote root and only fetches on later runs.
- `_remote_source = 'archive'` — the **archive chain**. The hook snapshots the local worktree as-is (`wpe ul` semantics, uncommitted changes included; a dirty worktree only prints a note) and uploads it; no git round-trip at all.

Both chains share the same downstream once the agent answers with its `root`. Re-run `wpe i` (init-wpe) after upgrading `wp-enhanced` to refresh the template hooks in your project — note `wpe i` copies templates unconditionally (no `[wp-enhanced template]` guard, no `-f`), so any hooks you edited by hand under `.wpe/hooks` are **overwritten**; back them up or diff-merge your changes into the new templates first. The build agent and this client template must be on matching versions (see the version-pairing note above).

---

## Hooks

Place scripts under `$PROJECT_ROOT/.wpe/hooks/`. Name files `pre_<command>.py` or `post_<command>.py`, where `<command>` matches the action (e.g. `premake`, `generate_parameters`, `build`, `pack`, `full_pack`; also `test`, `bump`, `rename`, `deploy` when those commands are used).

Each script should define `main(**kwargs)`. wp-enhanced passes at least:

- `proj_root` — project root path  
- `plugin_name` — plug-in name  

Additional keys depend on the command (e.g. build passes `platforms`, `configuration`).

**Hooks in `wpe FP`:** output of every hook goes to its own log file (`Output/wpe_logs/full_pack_<timestamp>/hook_<name>.log`); `input()` prompts are still shown on the terminal (the progress dashboard pauses while waiting for the answer). A hook can declare that it may run in parallel with the local builds:

```python
WPE_PARALLEL_WITH = ['build']
```

Such a hook starts in the background together with the platform builds (after any regular hooks before them, e.g. `pre_build`), and is waited for before the next non-build step (e.g. `post_build`, `pack`). Only `build` is supported for now; the template `pre_full_pack.py` (remote iOS build) uses it.

**Run a hook without running the parent command:** use `wpe run-hook` (alias `wpe rh`) with the hook module name (e.g. `pre_premake`, `post_build`, or `pre_premake.py`). Loads `wpe_project.toml` and passes `proj_root`, `plugin_name`, and the same CLI-derived fields as normal hook invocations (`-r`, `-plt`, `-c`, `-f`, `-g`, plus global options such as `-H` / `--with-hooks`). Example:

```bash
wpe rh pre_premake
wpe run-hook post_build -r /path/to/plugin -c Release -plt Authoring
```

Default hook stubs are created with `wpe n`. See also `-H` / `--with-hooks` in `wpe -h`.

---

## Integrate into an existing project

From the plug-in project root:

```bash
wpe i
```

**Caution:** commit or stash your work first. Parameter generation may overwrite files if the `[wp-enhanced template]` guard is missing.
