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


def create_snapshot_zip(root, zip_path):
    '''Write a ZIP snapshot of the working tree under `root` into `zip_path`.

    Entry names are relative to `root` with forward slashes (no absolute
    paths in the archive). Excluded: `.git/`, `__pycache__/`, `.wpe/`
    directories (pruned top-down during the walk; `wpe_project.toml` is
    written back in separately) and `*.tar.xz` files.
    Returns the number of written entries; raises LocalPackagingError.'''
    entries = 0
    try:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirnames, filenames in os.walk(root):
                # os.walk is top-down: rewriting dirnames prunes the excluded
                # dirs from the rest of the walk, so nothing under them is read.
                dirnames[:] = [name for name in dirnames if name not in EXCLUDED_DIR_NAMES]
                for filename in filenames:
                    if filename.endswith(EXCLUDED_FILE_SUFFIXES):
                        continue
                    full_path = osp.join(dirpath, filename)
                    arcname = osp.relpath(full_path, root).replace(osp.sep, '/')
                    zf.write(full_path, arcname)
                    entries += 1
            # .wpe/ is excluded above, but wpe_project.toml is a required
            # build input on the agent (ProjectConfig raises without it):
            # copy it into the snapshot at its .wpe/ relative path, if present.
            project_config = osp.join(root, WPE_PROJECT_CONFIG_REL)
            if osp.isfile(project_config):
                zf.write(project_config, WPE_PROJECT_CONFIG_REL.replace(osp.sep, '/'))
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


def upload_snapshot(root, host, port=DEFAULT_PORT, timeout=UPLOAD_TIMEOUT_SECONDS):
    '''Snapshot `root`, multipart-POST the ZIP to http://host:port/upload and
    return the project root landed on the build machine (the agent-generated
    `remote_...` directory to pass as `root` to /premake and /build).

    Raises LocalPackagingError (zip creation failed on this machine),
    TransportError (agent unreachable) or LandingError (agent answered but
    did not land the upload: HTTP error code or succeeded=False).'''
    url = f'http://{host}:{port}/upload'
    warn_dirty_worktree(root)
    # The snapshot lives in the system temp dir (outside `root`, so it never
    # ends up inside itself) and is removed whether the upload succeeds or not.
    fd, temp_zip = tempfile.mkstemp(prefix='wpe_upload_', suffix='.zip')
    os.close(fd)
    try:
        entries = create_snapshot_zip(root, temp_zip)
        logging.info(f'Created snapshot of {root!r}: {entries} entries, '
                     f'{osp.getsize(temp_zip)} bytes -> {url}')
        try:
            with open(temp_zip, 'rb') as zip_file:
                response = requests.post(
                    url,
                    files={UPLOAD_FILE_FIELD: (UPLOAD_FILE_NAME, zip_file, 'application/zip')},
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
