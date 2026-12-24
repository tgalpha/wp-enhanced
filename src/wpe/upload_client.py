"""Client side of the build-agent `/upload` route.

`wpe upload` (alias `wpe ul`) snapshots the local plugin project into a ZIP
and multipart-POSTs it to a build agent; the agent lands it under its remote
root in a server-generated `remote_YYYYMMDD_HHMMSS` directory and answers
with that path, which subsequent `/premake` and `/build` calls should use as
`root`.

The three failure modes are kept apart as distinct exception types so the CLI
can tell the user whether the problem was local packaging, transport, or the
agent refusing/failing to land the upload.
"""

import logging
import os
import os.path as osp
import subprocess
import tempfile
import zipfile

import requests

# The /upload route reads a single ZIP file from this multipart field
# (see build_agent.BuildAgent.upload); the filename must end with .zip.
UPLOAD_FILE_FIELD = 'archive'
UPLOAD_FILE_NAME = 'snapshot.zip'
DEFAULT_PORT = 5000
AUTH_HEADER = 'Authorization'


def default_auth_token():
    '''Shared secret from the wpe GlobalConfig (`remote-build-auth-token`).
    Empty (default) sends no auth header: the agent stays open unless the
    operator sets the same token on both ends. GlobalConfig is imported
    lazily: importing it at module top level would be circular
    (global_config -> util -> pathman -> wp_wrapper -> global_config), so
    wpe.util is imported FIRST to drive that cycle to completion; without
    it the global_config import fails inside the broad except below and
    silently degrades to no-auth (a real 401 on a token-checked agent).'''
    try:
        import wpe.util  # noqa: F401  (completes the import cycle above)
        import wpe.global_config as wpe_global_config
        return str(wpe_global_config.GlobalConfig().get(
            wpe_global_config.ConfigKey.REMOTE_BUILD_AUTH_TOKEN) or '')
    except Exception:
        return ''
# A full-repo snapshot minus .git/ is far below chunked-upload sizes; one
# generous timeout covers slow links without any retry logic.
UPLOAD_TIMEOUT_SECONDS = 600

# Never part of a build: VCS internals, bytecode caches, wpe-local state
# (hooks, caches), pack artifacts. Dirs are pruned during the walk (nothing
# under them is ever visited); the suffix is skipped per file.
# `.wpe/` is skipped as a directory EXCEPT `wpe_project.toml`: it is a
# required build input (ProjectConfig refuses to start without it), so it
# is copied into the snapshot at the same `.wpe/` relative path.
EXCLUDED_DIR_NAMES = frozenset({'.git', '__pycache__', '.wpe'})
EXCLUDED_FILE_SUFFIXES = ('.tar.xz',)
WPE_PROJECT_CONFIG_REL = osp.join('.wpe', 'wpe_project.toml')

# [upload] section of wpe_project.toml: `include`/`exclude` accept project-
# relative dirs and files (glob-free). When `include` is absent, this is the
# default: the minimal set a SoundEngine premake/build needs on the agent.
# Override per project, e.g. add "WwisePlugin" when the agent should also
# premake/build the Authoring plugin, or "test" to run its test suite there.
DEFAULT_UPLOAD_INCLUDE = [
    'PremakePlugin.lua',          # found by PathMan; also names the plugin
    WPE_PROJECT_CONFIG_REL,       # required by ProjectConfig (platforms, version)
    # <PluginName>Config.h is parsed by PathMan for the plugin id; its name
    # derives from Plugin.name in PremakePlugin.lua, so it cannot be a static
    # entry — it is resolved and appended at snapshot time (see below).
    'SoundEnginePlugin',          # plugin source (static + shared)
    'Meta',                       # shared metadata/plugin glue sources
    'external',                   # vendored third-party (e.g. LibMiaDSP)
]


class LocalPackagingError(RuntimeError):
    """Creating the snapshot ZIP on this machine failed."""


class TransportError(RuntimeError):
    """The build agent could not be reached (connection-level failure)."""


class LandingError(RuntimeError):
    """The agent answered but did not land the upload (HTTP error or succeeded=False)."""


def warn_dirty_worktree(root):
    '''Print a hint when the working tree has uncommitted changes; never blocks
    the upload. Silently skipped when git is unusable or the root is not a
    git repository (the check must not turn non-git projects into errors).'''
    try:
        proc = subprocess.run(['git', 'status', '--porcelain'],
                               cwd=root, capture_output=True, text=True)
    except OSError:
        return  # git not installed / not runnable: skip the check
    if proc.returncode != 0:
        return  # not a git repository (or git failed): skip the check
    if proc.stdout.strip():
        print(f'Note: working tree of {root} is dirty (uncommitted changes). '
              'Uploading anyway - this snapshot builds uncommitted experimental code.')


def _resolve_plugin_config_header(root):
    '''<PluginName>Config.h at the project root: parse Plugin.name from
    PremakePlugin.lua the same way PathMan does. Returns the project-relative
    path or None when it cannot be resolved (PathMan will raise on the agent).'''
    import re
    premake = osp.join(root, 'PremakePlugin.lua')
    if not osp.isfile(premake):
        return None
    try:
        with open(premake, encoding='utf-8') as f:
            for line in f:
                matched = re.match(r'Plugin\.name = "(.*)"', line.strip())
                if matched:
                    return f'{matched.group(1)}Config.h'
    except OSError:
        return None
    return None


# Premake essentials packed into every snapshot regardless of the [upload]
# rules: an explicit include replaces the default set below, but without
# these the landed archive cannot be premade on the build agent.
_MANDATORY_UPLOAD_INCLUDE = ('PremakePlugin.lua', WPE_PROJECT_CONFIG_REL)


def _load_upload_rules(root):
    '''Read the optional [upload] include/exclude rules from the project's
    wpe_project.toml. Returns (include, exclude) as lists of project-relative
    paths; include defaults to DEFAULT_UPLOAD_INCLUDE when the section or key
    is absent, exclude defaults to []. An explicit include replaces the
    default set except for the premake essentials (_MANDATORY_UPLOAD_INCLUDE
    and the resolved <PluginName>Config.h): those are always packed.
    Missing paths are reported (and skipped) so renaming a directory does
    not silently shrink the snapshot.'''
    include = list(DEFAULT_UPLOAD_INCLUDE)
    exclude = []
    missing = []
    project_config = osp.join(root, WPE_PROJECT_CONFIG_REL)
    if osp.isfile(project_config):
        import wpe.util as wpe_util
        try:
            config = wpe_util.load_toml(project_config)
            upload = config.get('upload', {}) or {}
            if 'include' in upload:
                include = [path for path in _MANDATORY_UPLOAD_INCLUDE
                           if path not in upload['include']]
                include += list(upload['include'])
            exclude = list(upload.get('exclude', []) or [])
        except Exception as e:
            raise LocalPackagingError(f'cannot read {WPE_PROJECT_CONFIG_REL}: {e}') from e
    for path in include + exclude:
        if not osp.exists(osp.join(root, path)):
            missing.append(path)
    if missing:
        logging.warning(f'[upload] rules reference missing paths (skipped): {missing}')
    # PathMan parses <PluginName>Config.h for the plugin id; its name derives
    # from Plugin.name in PremakePlugin.lua, so resolve it here instead of a
    # static default entry.
    config_header = _resolve_plugin_config_header(root)
    if config_header and config_header not in include:
        include.insert(0, config_header)
    return (include, exclude,
            [p for p in include if osp.exists(osp.join(root, p))],
            [p for p in exclude if osp.exists(osp.join(root, p))])


def _is_under(path, roots):
    '''True when project-relative `path` equals or lives under one of `roots`.'''
    return any(path == r or path.startswith(r.rstrip('/') + '/') for r in roots)


# Outside-of-root include entries (leading ../) are packed with their ../
# prefix preserved (e.g. "../../Shared" -> "../Shared" from the plugin root,
# matching what PremakePlugin.lua references). The agent allows exactly this
# controlled ../ depth on upload (see build_agent._check_zip_entry_names):
# every entry's ../-prefix must be covered by an include that starts with ../.
def _max_parent_prefix(paths):
    depth = 0
    for p in paths:
        n = 0
        while p.startswith('../'):
            p = p[3:]
            n += 1
        depth = max(depth, n)
    return depth


def create_snapshot_zip(root, zip_path):
    '''Write a ZIP snapshot of the plugin project under `root` into `zip_path`.

    The snapshot follows the [upload] include/exclude rules of the project's
    wpe_project.toml; without them it is the minimal SoundEngine build set
    (see DEFAULT_UPLOAD_INCLUDE). Entry names are relative to `root` with
    forward slashes (no absolute paths in the archive); include entries with
    a leading ../ (deps outside the plugin dir, e.g. "../../Shared") keep
    their ../ prefix so the landed layout matches PremakePlugin.lua paths.
    Returns the number of written entries; raises LocalPackagingError.'''
    _include, _exclude, include, exclude = _load_upload_rules(root)
    excluded_dir_names = set(EXCLUDED_DIR_NAMES) - {'.wpe'}  # .wpe handled via rules
    entries = 0
    try:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for rel in include:
                rel = rel.replace(os.sep, '/')
                full = osp.join(root, rel)
                if osp.isfile(full):
                    if _is_under(rel, exclude):
                        continue
                    if full.endswith(EXCLUDED_FILE_SUFFIXES):
                        continue
                    zf.write(full, rel)
                    entries += 1
                elif osp.isdir(full):
                    for dirpath, dirnames, filenames in os.walk(full):
                        dirnames[:] = [name for name in dirnames
                                       if name not in excluded_dir_names]
                        for filename in filenames:
                            if filename.endswith(EXCLUDED_FILE_SUFFIXES):
                                continue
                            full_path = osp.join(dirpath, filename)
                            rel_path = osp.relpath(full_path, root).replace(os.sep, '/')
                            if _is_under(rel_path, exclude):
                                continue
                            zf.write(full_path, rel_path)
                            entries += 1
    except Exception as e:
        raise LocalPackagingError(f'{type(e).__name__}: {e}') from e
    return entries


def _landing_detail(response, payload):
    '''Human-readable failure reason from an agent answer: the `error` field
    of the 400 shape, the `stderr` of the 500 shape, or the raw body.'''
    if isinstance(payload, dict):
        for key in ('error', 'stderr'):
            if payload.get(key):
                return f'{key}: {payload[key]}'
    return (response.text or '<empty body>').strip()[:500] or '<empty body>'


def _auth_headers(auth_token):
    '''Authorization headers for the agent; None (default) reads the shared
    secret from the wpe GlobalConfig, empty string sends no header.'''
    if auth_token is None:
        auth_token = default_auth_token()
    return {AUTH_HEADER: f'Bearer {auth_token}'} if auth_token else {}


def agent_rpc(method, args, host, port=DEFAULT_PORT, timeout=600,
              auth_token=None):
    '''POST JSON to the agent's /<method> route (premake/build/git_sync) with
    the same Authorization: Bearer header upload_snapshot sends, so a
    token-checked agent accepts the whole remote-build chain. Returns the
    parsed response body; raises TransportError when the agent is unreachable
    and RuntimeError when the agent answered but succeeded=False.'''
    url = f'http://{host}:{port}/{method}'
    try:
        response = requests.post(url, json=args, timeout=timeout,
                                  headers=_auth_headers(auth_token))
    except requests.RequestException as e:
        raise TransportError(f'agent unreachable at {url}: {e}') from e
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or not body.get('succeeded'):
        raise RuntimeError(_landing_detail(response, body))
    return body


def upload_snapshot(root, host, port=DEFAULT_PORT, timeout=UPLOAD_TIMEOUT_SECONDS,
                    auth_token=None):
    '''Snapshot `root`, multipart-POST the ZIP to http://host:port/upload and
    return the project root landed on the build machine (the agent-generated
    `remote_...` directory to pass as `root` to /premake and /build).

    auth_token: the shared secret the agent expects as `Authorization: Bearer
    <token>`; None (default) reads it from the wpe GlobalConfig
    (`remote-build-auth-token`), empty string sends no header.

    Raises LocalPackagingError (zip creation failed on this machine),
    TransportError (agent unreachable) or LandingError (agent answered but
    did not land the upload: HTTP error code or succeeded=False).'''
    url = f'http://{host}:{port}/upload'
    headers = _auth_headers(auth_token)
    warn_dirty_worktree(root)
    # The snapshot lives in the system temp dir (outside `root`, so it never
    # ends up inside itself) and is removed whether the upload succeeds or not.
    fd, temp_zip = tempfile.mkstemp(prefix='wpe_upload_', suffix='.zip')
    os.close(fd)
    try:
        entries = create_snapshot_zip(root, temp_zip)
        # Tell the agent how deep a leading ../ prefix the snapshot may carry
        # (deps outside the plugin dir, e.g. ../../Shared): the agent's zip
        # guard rejects any parent traversal beyond this depth.
        _include, _exclude, include, _ = _load_upload_rules(root)
        parent_depth = _max_parent_prefix(include)
        data = {}
        if parent_depth:
            data['parent_depth'] = str(parent_depth)
        logging.info(f'Created snapshot of {root!r}: {entries} entries, '
                     f'{osp.getsize(temp_zip)} bytes -> {url}')
        try:
            with open(temp_zip, 'rb') as zip_file:
                response = requests.post(
                    url,
                    data=data,
                    files={UPLOAD_FILE_FIELD: (UPLOAD_FILE_NAME, zip_file, 'application/zip')},
                    headers=headers,
                    timeout=timeout,
                )
        except requests.RequestException as e:
            raise TransportError(f'{type(e).__name__}: {e}') from e
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code != 200 or not isinstance(payload, dict) or not payload.get('succeeded'):
            raise LandingError(f'HTTP {response.status_code} from {url}: '
                               f'{_landing_detail(response, payload)}')
        agent_root = payload.get('root')
        if not agent_root:
            raise LandingError(f'the agent reported success but no root: '
                                f'HTTP {response.status_code} from {url}: '
                                f'{_landing_detail(response, payload)}')
        return agent_root
    finally:
        try:
            os.remove(temp_zip)
        except OSError:
            logging.warning(f'wpe upload could not remove temp snapshot file {temp_zip!r}')
