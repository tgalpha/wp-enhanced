import os
import os.path as osp
import re
import shlex
import subprocess
import logging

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
    def __init__(self, remote_root: str = '', keep: int = 3):
        # `remote_root`/`keep` are wired up by ticket #01 (CLI --remote-root/--keep
        # and GlobalConfig keys); defaults keep the agent runnable standalone.
        self.remote_root = remote_root
        self.keep = keep
        self._app = Flask('BuildAgent', static_folder=None)

    def start(self, port: int, remote_root: str = '', keep: int = 3):
        # #01 wires these via __init__ (CLI --remote-root/--keep + GlobalConfig keys);
        # #02 lets start() override them for standalone runs. Explicit start()
        # args (non-default) win; default ''/3 keeps the __init__ values.
        if remote_root:
            self.remote_root = remote_root
        if keep != 3:
            self.keep = keep
        self._app.add_url_rule('/git_sync', 'git_sync', self.git_sync, methods=['POST'])
        self._app.add_url_rule('/premake', 'premake', self.premake, methods=['POST'])
        self._app.add_url_rule('/build', 'build', self.build, methods=['POST'])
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
            return jsonify({'succeeded': False,
                            'error': ("Invalid /git_sync request body: expected {'repo_url': ..., 'branch': ...}. "
                                      "Legacy body formats (e.g. with a 'root' field) are no longer supported; "
                                      "请升级 build-agent/客户端到配套版本 (please upgrade the build-agent and the "
                                      "client (hook template) to matching versions).")}), 400
        repo_url = data.get('repo_url')
        branch = data.get('branch')
        if not repo_url or not branch:
            return jsonify({'succeeded': False,
                            'error': ("Invalid /git_sync request body: 'repo_url' and 'branch' are both required. "
                                      "请升级 build-agent/客户端到配套版本 (please upgrade the build-agent and the "
                                      "client (hook template) to matching versions).")}), 400
        if not isinstance(branch, str) or not _BRANCH_NAME_RE.match(branch):
            return jsonify({'succeeded': False,
                            'error': f'Invalid branch name: {branch!r}'}), 400

        repo_dir, error = self._repo_dir_for_url(repo_url)
        if repo_dir is None:
            return jsonify({'succeeded': False,
                            'error': error}), 400

        if osp.isdir(osp.join(repo_dir, '.git')):
            # Same-repo hit: the target dir already holds a git checkout, so we
            # only fetch the remote and reset the working tree to it.
            fetch_result = self.run_command(f'git -C {_shell_quote(repo_dir)} fetch origin', root=repo_dir)
            checkout_result = self.run_command(
                f'git -C {_shell_quote(repo_dir)} checkout {_shell_quote(branch)}', root=repo_dir)
            reset_result = self.run_command(
                f'git -C {_shell_quote(repo_dir)} reset --hard origin/{_shell_quote(branch)}', root=repo_dir)
            results = {'git fetch': fetch_result,
                       'git checkout': checkout_result,
                       'git reset': reset_result}
        else:
            # First request for this repo: full clone (not shallow) so any
            # branch can be checked out later, then track the remote branch.
            os.makedirs(repo_dir, exist_ok=True)
            clone_result = self.run_command(
                f'git clone {_shell_quote(_normalize_repo_url(repo_url))} {_shell_quote(repo_dir)}', root=repo_dir)
            checkout_result = self.run_command(
                f'git -C {_shell_quote(repo_dir)} checkout {_shell_quote(branch)}', root=repo_dir)
            reset_result = self.run_command(
                f'git -C {_shell_quote(repo_dir)} reset --hard origin/{_shell_quote(branch)}', root=repo_dir)
            results = {'git clone': clone_result,
                       'git checkout': checkout_result,
                       'git reset': reset_result}

        succeeded = all(result.succeeded for result in results.values())
        retcode = 200 if succeeded else 500
        return jsonify({'succeeded': succeeded,
                        'root': repo_dir,
                        **{name: result.to_json() for name, result in results.items()}}), retcode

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
