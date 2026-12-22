import os
import os.path as osp
import logging
import requests
from pprint import pformat

import kkpyutil as util
from wpe import upload_client

_build_agent_host = '' # YOUR_BUILD_AGENT_HOST_HERE
_build_agent_account = '' # YOUR_BUILD_AGENT_ACCOUNT_HERE
_build_agent_port = 5000
# How the build agent obtains the project sources; both chains share the same
# downstream (premake -> build x3 -> scp the binaries back), they only differ
# in where the project root on the build machine comes from:
# - 'git': the agent clones/fetches _repo_url and checks out the local branch;
#   its /git_sync response carries the landing path as `root`. Requires a
#   committed and pushed worktree (see check_worktree_clean).
# - 'archive': the local worktree is snapshotted (uncommitted changes included)
#   and uploaded via wpe ul; the /upload response carries the landing path.
#   Experimental two-line changes build without the commit/push ceremony;
#   a dirty worktree only prints a note and never blocks.
_remote_source = 'git'
_repo_url = '' # YOUR_REPO_URL_HERE (git chain only, e.g. git@github.com:foo/bar.git)

# Let `wpe full-pack` run this hook in the background while the local platforms are being built:
# the remote iOS build does not touch the local build outputs. The hook starts together with the
# local builds and is waited for before post_build, so the iOS binaries are in place before packing.
WPE_PARALLEL_WITH = ['build']


def _auth_headers() -> dict:
    # Shared secret for the build agent (`wpe config set remote-build-auth-token`);
    # empty (default) keeps the agent open.
    token = upload_client.default_auth_token()
    return {'Authorization': f'Bearer {token}'} if token else {}


def rpc_call(method: str, args: dict):
    logging.info(f'RPC call: {method} with args: {args}')
    response = requests.post(f'http://{_build_agent_host}:{_build_agent_port}/{method}',
                             json=args, headers=_auth_headers())
    response_json = response.json()
    if response.status_code != 200 or not response_json['succeeded']:
        raise RuntimeError(pformat(response_json, width=160, sort_dicts=False))
    logging.info(pformat(response_json, width=160, sort_dicts=False))
    return response


def get_local_branch_name():
    res = util.run_cmd(['git', 'branch', '--show-current'])
    return res.stdout.strip().decode('utf-8')


def check_worktree_clean():
    def need_push():
        local_branch_name = get_local_branch_name()
        _res = util.run_cmd(['git', 'log', f'origin/{local_branch_name}..HEAD'])
        return _res.stdout.strip() != b''

    # Check if worktree is clean
    res = util.run_cmd(['git', 'status', '--porcelain'])
    if res.stdout.strip() != b'':
        res = input('There are uncommitted changes, continue anyway? [y/n]')
        if res.lower() != 'y':
            raise RuntimeError('Worktree is not clean, please commit all changes before remote build.')
    if need_push():
        res = input('There are unpushed commits, continue anyway? [y/n]')
        if res.lower() != 'y':
            raise RuntimeError('Please push all commits before remote build.')


def sync_project_root_git():
    # git chain only: the agent resets the worktree to origin/<branch>, so the
    # local work must be committed and pushed first.
    check_worktree_clean()
    response = rpc_call('git_sync', {'repo_url': _repo_url, 'branch': get_local_branch_name()})
    return response.json()['root']


def sync_project_root_archive(proj_root):
    # archive chain: snapshot the local worktree as-is (wpe ul prints a note
    # when it is dirty but does not block) and let the agent land it; the
    # returned root is the agent-generated remote_<timestamp> directory.
    # upload_snapshot reads the auth token from the GlobalConfig by itself.
    return upload_client.upload_snapshot(root=proj_root,
                                         host=_build_agent_host,
                                         port=_build_agent_port)


def build_ios_plugin(proj_root: str, plugin_name: str):
    # Common downstream for both chains: obtain the project root on the build
    # machine (the only step _remote_source selects), then premake, build the
    # three configurations, and copy the binaries back.
    if _remote_source == 'git':
        root = sync_project_root_git()
    elif _remote_source == 'archive':
        root = sync_project_root_archive(proj_root)
    else:
        raise ValueError(f"Unknown _remote_source: {_remote_source!r} (expected 'git' or 'archive')")
    rpc_call('premake', {'root': root, 'platform': 'iOS'})
    for configuration in ('Debug', 'Profile', 'Release'):
        rpc_call('build', {'root': root, 'platform': 'iOS', 'configuration': configuration})
    return root


def copy_binaries_from_build_machine(plugin_name: str):
    build_machine_sdk_root = util.run_cmd(
        ['ssh', f'{_build_agent_account}@{_build_agent_host}', 'source ~/.bash_profile && echo $WWISESDK']
    ).stdout.strip().decode('utf-8')
    res = util.run_cmd([
        'ssh',
        f'{_build_agent_account}@{_build_agent_host}',
        f'source ~/.bash_profile && find \"${{WWISESDK}}\" -type f -name *{plugin_name}* | grep -v dSYM'
    ])
    build_stuffs = res.stdout.strip().decode('utf-8').split('\n')
    for item in build_stuffs:
        relative_path = osp.relpath(item, start=build_machine_sdk_root)
        target_path = osp.join(os.getenv('WWISESDK'), relative_path)
        os.makedirs(osp.dirname(target_path), exist_ok=True)
        util.run_cmd([
            'scp',
            # disable filename check: https://stackoverflow.com/a/54599326/19741036
            '-T',
            f'{_build_agent_account}@{_build_agent_host}:"{item}"',
            target_path
        ])


def main(**kwargs):
    if not (_build_agent_host and _build_agent_account):
        return
    if _remote_source == 'git' and not _repo_url:
        raise RuntimeError('_repo_url must be set for the git chain (_remote_source == "git").')
    if input('Remote build iOS plugin? [y/n]') == 'y':
        build_ios_plugin(kwargs['proj_root'], kwargs['plugin_name'])
        copy_binaries_from_build_machine(kwargs['plugin_name'])


if __name__ == '__main__':
    _proj_root = osp.abspath(f'{__file__}/../../..')
    _plugin_name = osp.basename(_proj_root)
    main(proj_root=_proj_root, plugin_name=_plugin_name)
