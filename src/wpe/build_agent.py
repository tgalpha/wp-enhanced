import hmac
import os
import os.path as osp
import re
import shlex
import shutil
import subprocess
import logging
import zipfile
from datetime import datetime

from flask import Flask, request, jsonify


def _shell_quote(value) -> str:
    '''Quote a value for safe interpolation into a shell command line.'''
    return shlex.quote(str(value))


def _normalize_repo_url(repo_url: str) -> str:
    '''Canonical form of a repo URL so that the same repo addressed with or
    without a trailing ".git" (or trailing slashes) maps to one identity.'''
    url = repo_url.strip()
    while url.endswith('/'):
        url = url[:-1]
    if url.endswith('.git'):
        url = url[:-len('.git')]
    return url


def _repo_top_level_name(normalized_url: str):
    '''Top-level repo name from a normalized URL, e.g.
    "https://github.com/foo/bar" -> "bar"; "git@github.com:foo/bar" -> "bar".'''
    name = normalized_url.rstrip('/').split('/')[-1]
    name = name.split(':')[-1]
    return name


# Branch names never contain whitespace or shell metacharacters; anything
# outside this set is rejected before it ever reaches a shell command line.
_BRANCH_NAME_RE = re.compile(r'^[A-Za-z0-9._/-]+$')

# Repo URLs never contain whitespace or quotes; anything else is rejected
# up front (defense in depth on top of shell quoting).
_REPO_URL_RE = re.compile(r'^[^\s\'"`;&|$<>\\]+$')

# Archive snapshot dirs land under the remote root as remote_YYYYMMDD_HHMMSS.
# The `remote_` prefix is what keeps them distinguishable from the git dirs
# (repo top-level names) in the rolling cleanup below.
_ARCHIVE_DIR_PREFIX = 'remote_'


class _CommandResult:
    def __init__(self, root=None):
        self.succeeded = True
        self.command = []
        self.stdout = ''
        self.stderr = ''
        self.root = root

    @staticmethod
    def from_completed_process(completed_process: subprocess.CompletedProcess, root=None):
        result = _CommandResult(root=root)
        result.parse_completed_process(completed_process)
        return result

    def parse_completed_process(self, completed_process: subprocess.CompletedProcess):
        self.succeeded = completed_process.returncode == 0
        self.command = completed_process.args
        self.stdout = completed_process.stdout.strip()
        self.stderr = completed_process.stderr.strip()

    def __str__(self):
        return f'''succeeded: {self.succeeded}
        args: {self.command}
        root: {self.root}
        stdout: {self.stdout}
        stderr: {self.stderr}'''

    def to_json(self):
        return {'succeeded': self.succeeded,
                'args': self.command,
                'root': self.root,
                'stdout': self.stdout,
                'stderr': self.stderr}

class BuildAgent:
    def __init__(self, remote_root: str = '', keep: int = 3, auth_token: str = ''):
        # `remote_root`/`keep` are wired up by ticket #01 (CLI --remote-root/--keep
        # and GlobalConfig keys); defaults keep the agent runnable standalone.
        self.remote_root = remote_root
        self.keep = keep
        # Shared secret required on every request as `Authorization: Bearer <token>`;
        # empty keeps the agent open (backward compatibility). Compared with
        # hmac.compare_digest to avoid leaking the token through timing.
        self.auth_token = auth_token
        self._app = Flask('BuildAgent', static_folder=None)

    def _check_auth(self):
        '''Reject non-matching requests with 401 when an auth token is set.
        Registered before every route; open access while the token is unset.'''
        if not self.auth_token:
            return None
        header = request.headers.get('Authorization', '')
        scheme, _, credential = header.partition(' ')
        if scheme.lower() != 'bearer' or not hmac.compare_digest(credential.strip(), self.auth_token):
            return jsonify({'succeeded': False, 'error': 'unauthorized'}), 401
        return None

    def start(self, port: int):
        # Configuration (remote_root/keep) is injected only via __init__
        # (CLI --remote-root/--keep + GlobalConfig keys; see core.start_build_agent).
        self._app.before_request(self._check_auth)
        self._app.add_url_rule('/git_sync', 'git_sync', self.git_sync, methods=['POST'])
        self._app.add_url_rule('/premake', 'premake', self.premake, methods=['POST'])
        self._app.add_url_rule('/build', 'build', self.build, methods=['POST'])
        self._app.add_url_rule('/upload', 'upload', self.upload, methods=['POST'])
        self._app.run(host='0.0.0.0', port=port)

    def _repo_dir_for_url(self, repo_url: str):
        '''Target directory for a repo URL: <remote_root>/<repo top-level name>.
        The dir name (repo top-level name, no remote_ prefix) is also the marker
        that keeps git dirs out of the archive rolling cleanup in ticket #03.
        Returns (repo_dir, error): repo_dir is None with an error message when
        the URL or remote_root is unusable.'''
        if not isinstance(repo_url, str) or not _REPO_URL_RE.match(repo_url):
            return None, f'Invalid repo_url: {repo_url!r}'
        if not self.remote_root:
            error = ('BuildAgent remote root is not configured; set it via the build-agent '
                     '--remote-root CLI argument or the remote-build-root config key.')
            logging.error(error)
            return None, error
        return osp.join(self.remote_root, _repo_top_level_name(_normalize_repo_url(repo_url))), None

    @staticmethod
    def _error(msg, code: int = 400):
        return jsonify({'succeeded': False, 'error': msg}), code

    @staticmethod
    def _checkout_branch(repo_dir: str, branch: str):
        '''Checkout a branch and hard-reset the working tree to it. Shared by
        the clone and fetch branches of /git_sync.'''
        checkout_result = BuildAgent.run_command(
            f'git -C {_shell_quote(repo_dir)} checkout {_shell_quote(branch)}', root=repo_dir)
        reset_result = BuildAgent.run_command(
            f'git -C {_shell_quote(repo_dir)} reset --hard origin/{_shell_quote(branch)}', root=repo_dir)
        return checkout_result, reset_result

    @staticmethod
    def run_command(command, root=None) -> _CommandResult:
        try:
            logging.info(f'Running command: {command}')
            proc = subprocess.run(command, shell=True, capture_output=True, text=True)
            result = _CommandResult.from_completed_process(proc, root=root)
            logging.info(result)
            return result
        except Exception as e:
            result = _CommandResult(root=root)
            result.command = command
            result.succeeded = False
            result.stdout = 'Run command failed with exception.'
            result.stderr = str(e)
            return result

    def git_sync(self):
        data = request.get_json()
        if not isinstance(data, dict) or 'repo_url' not in data or 'root' in data:
            return self._error("Invalid /git_sync request body: expected {'repo_url': ..., 'branch': ...}. "
                               "Legacy body formats (e.g. with a 'root' field) are no longer supported; "
                               "请升级 build-agent/客户端到配套版本 (please upgrade the build-agent and the "
                               "client (hook template) to matching versions).")
        repo_url = data.get('repo_url')
        branch = data.get('branch')
        if not repo_url or not branch:
            return self._error("Invalid /git_sync request body: 'repo_url' and 'branch' are both required. "
                               "请升级 build-agent/客户端到配套版本 (please upgrade the build-agent and the "
                               "client (hook template) to matching versions).")
        if not isinstance(branch, str) or not _BRANCH_NAME_RE.match(branch):
            return self._error(f'Invalid branch name: {branch!r}')

        repo_dir, error = self._repo_dir_for_url(repo_url)
        if repo_dir is None:
            return self._error(error)

        if osp.isdir(osp.join(repo_dir, '.git')):
            # Same-repo hit: the target dir already holds a git checkout, so we
            # only fetch the remote and reset the working tree to it.
            fetch_result = self.run_command(f'git -C {_shell_quote(repo_dir)} fetch origin', root=repo_dir)
            checkout_result, reset_result = self._checkout_branch(repo_dir, branch)
            results = {'git fetch': fetch_result,
                       'git checkout': checkout_result,
                       'git reset': reset_result}
        else:
            # First request for this repo: full clone (not shallow) so any
            # branch can be checked out later, then track the remote branch.
            # Clone the repo URL as given (a local bare-repo path like
            # /srv/git/foo.git only clones as-is); _normalize_repo_url is used
            # for identity/directory naming only, never for the clone command.
            os.makedirs(repo_dir, exist_ok=True)
            clone_result = self.run_command(
                f'git clone {_shell_quote(repo_url)} {_shell_quote(repo_dir)}', root=repo_dir)
            checkout_result, reset_result = self._checkout_branch(repo_dir, branch)
            results = {'git clone': clone_result,
                       'git checkout': checkout_result,
                       'git reset': reset_result}

        succeeded = all(result.succeeded for result in results.values())
        retcode = 200 if succeeded else 500
        return jsonify({'succeeded': succeeded,
                        'root': repo_dir,
                        **{name: result.to_json() for name, result in results.items()}}), retcode

    def _new_archive_dir_name(self):
        '''Unique dir name for one upload: remote_YYYYMMDD_HHMMSS (local time),
        with a _1/_2/... suffix when the same second sees more than one request.
        The suffix keeps names unique AND preserves lexicographic time order:
        remote_..._HHMMSS sorts before remote_..._HHMMSS_1, which still sorts
        before remote_..._HHMMSS+1, so sorted() stays chronological.'''
        base = _ARCHIVE_DIR_PREFIX + datetime.now().strftime('%Y%m%d_%H%M%S')
        candidates = [base] + [f'{base}_{i}' for i in range(1, 1000)]
        for name in candidates:
            if not osp.exists(osp.join(self.remote_root, name)):
                return name
        raise RuntimeError(f'Could not find a free archive dir name for {base!r}')

    @staticmethod
    def _check_zip_entry_names(zf: zipfile.ZipFile, allowed_parent_depth: int = 0):
        '''Reject zip entries that would escape the extraction dir: absolute
        paths (/ or drive letters), backslash tricks, and ".." components.
        `allowed_parent_depth` permits a controlled leading ../ prefix: the
        upload client packs deps outside the plugin dir (e.g. ../../Shared
        referenced by PremakePlugin.lua) as ../Shared with the prefix kept,
        so the landed layout matches the premake paths. A leading ../ run is
        then allowed up to that depth and only as a prefix - ".." in the
        middle of a path is always rejected.'''
        for name in zf.namelist():
            parts = name.replace('\\', '/').split('/')
            if name.startswith('/') or name.startswith('\\') or re.match(r'^[A-Za-z]:', name):
                raise ValueError(f'Unsafe zip entry path (absolute): {name!r}')
            # Strip one controlled leading ../ run, then reject any remaining ..
            normalized = name.replace('\\', '/')
            prefix_dots = 0
            while normalized.startswith('../'):
                normalized = normalized[3:]
                prefix_dots += 1
            if prefix_dots > allowed_parent_depth:
                raise ValueError(f'Unsafe zip entry path (parent traversal beyond '
                                 f'allowed depth {allowed_parent_depth}): {name!r}')
            if '..' in normalized.split('/'):
                raise ValueError(f'Unsafe zip entry path (parent traversal): {name!r}')

    @staticmethod
    def _extract_entries(zf: zipfile.ZipFile, target_dir: str):
        '''Extract entries honoring a controlled leading ../ prefix. zipfile's
        own extract/extractall strip ".." components from entry names, which
        would land a ../Shared dep inside the archive dir instead of as a
        sibling of it - the layout PremakePlugin.lua's SoundEnginePlugin-relative
        ../../ paths expect. The ../ depth was already validated against
        parent_depth by _check_zip_entry_names before we get here.'''
        for info in zf.infolist():
            rel = info.filename.replace('\\', '/')
            dest = osp.normpath(osp.join(target_dir, rel))
            if info.is_dir():
                os.makedirs(dest, exist_ok=True)
                continue
            os.makedirs(osp.dirname(dest), exist_ok=True)
            with zf.open(info) as src, open(dest, 'wb') as dst:
                shutil.copyfileobj(src, dst)
            # Preserve the unix permission bits zipfile.extract would have
            # applied (external_attr high 16 bits); 0 means defaults apply.
            mode = info.external_attr >> 16
            if mode:
                os.chmod(dest, mode)

    def _cleanup_old_archives(self, current_name: str):
        '''Rolling cleanup: delete the oldest archive dirs (remote_ prefix)
        beyond self.keep. Git dirs (no remote_ prefix) are exempt by naming.
        keep == 0 is the explicit "never clean" value, not "clean everything".
        Returns a list of warning strings; never raises (an already-landed
        upload must not fail because cleanup of older dirs errored).'''
        warnings = []
        if self.keep <= 0:
            return warnings
        try:
            names = [name for name in os.listdir(self.remote_root)
                     if name.startswith(_ARCHIVE_DIR_PREFIX)
                     and osp.isdir(osp.join(self.remote_root, name))]
        except OSError as e:
            warnings.append(f'Archive cleanup failed while listing {self.remote_root!r}: {e}')
            return warnings
        names.sort()  # lexicographic == chronological for remote_YYYYMMDD_HHMMSS
        for name in names[:max(0, len(names) - self.keep)]:
            if name == current_name:
                continue
            try:
                logging.info(f'Build agent cleanup: removing old archive dir {name!r}')
                shutil.rmtree(osp.join(self.remote_root, name))
            except OSError as e:
                warnings.append(f'Archive cleanup failed for {name!r}: {e}')
        return warnings

    def upload(self):
        '''multipart/form-data POST with one ZIP file field (e.g. "archive").
        The ZIP is unpacked into a server-generated remote_YYYYMMDD_HHMMSS
        subdir under remote_root (the client cannot choose the landing path);
        the response root is what /premake and /build should be pointed at.'''
        if not self.remote_root:
            error = ('BuildAgent remote root is not configured; set it via the build-agent '
                     '--remote-root CLI argument or the remote-build-root config key.')
            logging.error(error)
            return self._error(error)

        upload_file = request.files.get('archive')
        if upload_file is None:
            return self._error("Invalid /upload request: expected multipart/form-data "
                               "with a single ZIP file field named 'archive'.")
        filename = upload_file.filename or ''
        if not filename.lower().endswith('.zip'):
            return self._error(f'Invalid /upload file {filename!r}: only .zip archives are accepted.')

        os.makedirs(self.remote_root, exist_ok=True)
        dir_name = self._new_archive_dir_name()
        target_dir = osp.join(self.remote_root, dir_name)
        # Controlled ../ depth for deps packed outside the plugin dir (the
        # client sends parent_depth=N when its [upload] include has entries
        # like ../../Shared; see upload_client.create_snapshot_zip).
        try:
            parent_depth = int(request.form.get('parent_depth', '0'))
        except ValueError:
            parent_depth = 0
        # Land the raw upload outside the target dir first: the ZIP check and
        # the guarded extraction run against this temp copy, so a rejected or
        # half-extracted upload never leaves a buildable remote_ dir behind.
        temp_zip = osp.join(self.remote_root, f'.upload_tmp_{os.getpid()}_{dir_name}.zip')
        result = _CommandResult(root=target_dir)
        result.command = ['upload', filename]
        try:
            upload_file.save(temp_zip)
            if not zipfile.is_zipfile(temp_zip):
                return self._error(f'Invalid /upload file {filename!r}: not a valid ZIP archive.')
            os.makedirs(target_dir, exist_ok=True)
            with zipfile.ZipFile(temp_zip) as zf:
                self._check_zip_entry_names(zf, allowed_parent_depth=parent_depth)
                # Custom extraction honors the leading ../ prefix so a
                # ../Shared dep lands as a sibling of the archive dir -
                # the layout PremakePlugin.lua's SoundEnginePlugin-relative
                # ../../ paths expect (zipfile.extractall strips "..").
                self._extract_entries(zf, target_dir)
                entry_count = len(zf.namelist())
            result.stdout = f'Unpacked {entry_count} entries into {target_dir}'
        except Exception as e:
            logging.exception('Build agent /upload failed')
            shutil.rmtree(target_dir, ignore_errors=True)
            result.succeeded = False
            result.stderr = str(e)
            return jsonify(result.to_json()), 500
        finally:
            try:
                os.remove(temp_zip)
            except OSError:
                logging.warning(f'Build agent could not remove temp upload file {temp_zip!r}')

        for warning in self._cleanup_old_archives(dir_name):
            logging.warning(warning)
            result.stderr = f'{result.stderr}\n{warning}'.strip()
        return jsonify(result.to_json()), 200

    def premake(self):
        data = request.get_json()
        root = data.get('root')
        platform = data.get('platform')
        result = self.run_command(f'wpe p -r {root} -plt {platform}')
        retcode = 200 if result.succeeded else 500
        return jsonify(result.to_json()), retcode

    def build(self):
        data = request.get_json()
        root = data.get('root')
        configuration = data.get('configuration')
        platform = data.get('platform')
        result = self.run_command(f'wpe b -r {root} -c {configuration} -plt {platform}')
        retcode = 200 if result.succeeded else 500
        return jsonify(result.to_json()), retcode
