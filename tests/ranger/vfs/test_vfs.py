# pylint: disable=redundant-u-string-prefix
# u-prefixes are required for Python 2.7 / pypy2.7 compatibility (pathlib2)
from __future__ import (absolute_import, division, print_function)

import json
import os
import stat
import sys

import pytest

from ranger import vfs
from ranger.vfs import agent, rclone, root, server, transfer


# -- path helpers -----------------------------------------------------------

def test_split_and_prefix():
    assert vfs.split_url('/etc') == (None, None, '/etc')
    assert vfs.split_url('ssh://me@host:22/etc') == ('ssh', 'me@host:22', '/etc')
    assert vfs.split_url('ssh://host') == ('ssh', 'host', '/')
    assert vfs.split_url(vfs.ROOT) == ('locations', '', '/')
    assert vfs.prefix('rclone://nas/a/b') == 'rclone://nas'
    assert vfs.prefix('/a/b') == ''
    # unknown schemes stay local paths
    assert not vfs.is_remote('foo://bar')
    assert vfs.is_remote('ssh://h/') and vfs.is_remote(vfs.ROOT)


def test_path_operations():
    assert vfs.normpath('ssh://h/a/../b/') == 'ssh://h/b'
    assert vfs.normpath('ssh://h/..') == 'ssh://h/'
    assert vfs.normpath('ssh://h') == 'ssh://h/'
    assert vfs.dirname('ssh://h/a/b') == 'ssh://h/a'
    assert vfs.dirname('ssh://h/a') == 'ssh://h/'
    assert vfs.dirname('ssh://h/') == 'ssh://h/'
    assert vfs.basename('ssh://h/a/b') == 'b'
    assert vfs.join('ssh://h/a', 'b') == 'ssh://h/a/b'
    assert vfs.join('ssh://h/', 'b') == 'ssh://h/b'
    assert vfs.join('ssh://h/a', '/etc') == '/etc'
    assert vfs.join('/etc', 'ssh://h/x') == 'ssh://h/x'
    assert vfs.join(vfs.ROOT, '..') == vfs.ROOT
    assert vfs.join(vfs.ROOT, '/') == '/'
    assert vfs.components('ssh://h/a/b') == ['ssh://h/', 'ssh://h/a', 'ssh://h/a/b']
    assert vfs.components('/a') == ['/', '/a']
    assert vfs.depth('ssh://h/') == 0
    assert vfs.depth('ssh://h/a/b') == 2
    assert vfs.relpath('ssh://h/a/b/c', 'ssh://h/a') == 'b/c'
    assert vfs.abspath('ssh://h/a/./b') == 'ssh://h/a/b'


def test_remote_registry():
    try:
        vfs.add_remote('work', 'ssh://me@example.com/home/me')
        assert vfs.basename('ssh://me@example.com/') == 'work'
        assert vfs.lookup_remote('work') == 'ssh://me@example.com/home/me'
        assert vfs.start_path('ssh://me@example.com/') == 'ssh://me@example.com/home/me'
        assert vfs.start_path('ssh://other/') == 'ssh://other/'
        assert vfs.locations_enabled()
        assert root.location_roots() == ['/', 'ssh://me@example.com/']
    finally:
        vfs.remove_remote('work')
    assert not vfs.remotes()


def test_ssh_config_hosts(tmp_path):
    config = tmp_path / 'config'
    config.write_text(u'Host *\n  User x\nHost alpha beta\nhost gamma*\n  Host delta\n')
    assert root.ssh_config_hosts(str(config)) == ['alpha', 'beta', 'delta']


def test_parse_authority():
    assert agent.parse_authority('host') == (None, 'host', None)
    assert agent.parse_authority('me@host:2222') == ('me', 'host', '2222')
    assert agent.parse_authority('[::1]:22') == (None, '::1', '22')


# -- the agent ----------------------------------------------------------------

def test_server_handle(tmp_path):
    (tmp_path / 'f').write_text(u'hello')
    reply = server.handle(json.dumps({'id': 7, 'op': 'scandir',
                                      'args': {'path': str(tmp_path)}}))
    assert reply['id'] == 7
    assert [e[0] for e in reply['ok']['entries']] == ['f']
    reply = server.handle(json.dumps({'id': 8, 'op': 'stat',
                                      'args': {'path': str(tmp_path / 'nope')}}))
    assert reply['err'][0] == 2
    assert 'unknown' in server.handle('{"id": 1, "op": "rm_rf"}')['err'][1]


def test_bootstrap_has_no_single_quotes():
    assert "'" not in agent.bootstrap_code()


@pytest.fixture(name='backend')
def fixture_backend():
    # The real agent, started the way ssh would start it, but locally.
    backend = agent.AgentBackend([sys.executable, '-c', agent.bootstrap_code()],
                                 label='test')
    yield backend
    backend.close()


def test_agent_backend(backend, tmp_path):
    base = str(tmp_path)
    assert backend.call('hello')['protocol'] == server.PROTOCOL_VERSION
    backend.mkdir(base + '/dir/sub', parents=True)
    backend.write(base + '/dir/file', b'abc')
    backend.write(base + '/dir/file', b'def', append=True)
    assert backend.read(base + '/dir/file') == b'abcdef'
    assert backend.read(base + '/dir/file', 2, 2) == b'cd'
    os.symlink('file', base + '/dir/link')

    dir_stat, entries = backend.scandir(base + '/dir')
    assert stat.S_ISDIR(dir_stat.st_mode)
    entries = dict(entries)
    assert sorted(entries) == ['file', 'link', 'sub']
    st, lst = entries['link']
    assert stat.S_ISREG(st.st_mode) and stat.S_ISLNK(lst.st_mode)
    assert st.st_size == 6
    assert st.st_owner  # names come from the remote side

    backend.rename(base + '/dir/file', base + '/dir/renamed')
    assert not backend.exists(base + '/dir/file')
    assert backend.exists(base + '/dir/renamed')
    backend.remove(base + '/dir')
    assert not os.path.exists(base + '/dir')

    with pytest.raises(OSError) as err:
        backend.stat(base + '/missing')
    assert err.value.errno == 2


def test_agent_reconnects(backend, tmp_path):
    backend.stat(str(tmp_path))
    backend._proc.kill()  # pylint: disable=protected-access
    backend._proc.wait()  # pylint: disable=protected-access
    backend.invalidate()
    # the dead agent is noticed and replaced
    assert stat.S_ISDIR(backend.stat(str(tmp_path)).st_mode)


def test_agent_connection_failure():
    backend = agent.AgentBackend(['false'], label='broken')
    with pytest.raises(OSError):
        backend.stat('/')


def test_ssh_backend_command():
    backend = agent.SSHBackend('me@example.com:2222')
    assert backend.argv[:2] == ['ssh', '-T']
    assert backend.argv[-4:-1] == ['-l', 'me', '--'] or '-p' in backend.argv
    assert backend.argv[-2] == 'example.com'
    assert backend.argv[-1].startswith("python3 -c 'import base64")


# -- transfers between locations ----------------------------------------------

@pytest.fixture(name='remote')
def fixture_remote(backend, tmp_path):
    """ssh://testhost/<tmp_path>/remote served by a local agent."""
    os.mkdir(str(tmp_path / 'remote'))
    vfs._BACKENDS[('ssh', 'testhost')] = backend  # pylint: disable=protected-access
    yield 'ssh://testhost' + str(tmp_path / 'remote')
    vfs._BACKENDS.pop(('ssh', 'testhost'), None)  # pylint: disable=protected-access


def test_copy_between_locations(remote, tmp_path):
    local = tmp_path / 'local'
    (local / 'tree' / 'deep').mkdir(parents=True)
    (local / 'tree' / 'deep' / 'x.txt').write_text(u'x' * 3000000)
    (local / 'tree' / 'empty').write_text(u'')

    for _ in transfer.copy(str(local / 'tree'), remote + '/tree'):
        pass
    remote_fs = tmp_path / 'remote' / 'tree'
    assert (remote_fs / 'deep' / 'x.txt').read_text() == 'x' * 3000000
    assert (remote_fs / 'empty').read_text() == ''

    for _ in transfer.copy(remote + '/tree', str(tmp_path / 'back')):
        pass
    assert (tmp_path / 'back' / 'deep' / 'x.txt').read_text() == 'x' * 3000000

    transfer.rename(remote + '/tree', remote + '/moved')
    assert (tmp_path / 'remote' / 'moved' / 'empty').exists()
    transfer.rename(remote + '/moved', str(tmp_path / 'pulled'))
    assert not (tmp_path / 'remote' / 'moved').exists()
    assert (tmp_path / 'pulled' / 'deep' / 'x.txt').exists()


def test_working_copy(remote, tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, 'cache_root', lambda: str(tmp_path / 'cache'))
    (tmp_path / 'remote' / 'notes.txt').write_text(u'old')
    copy = transfer.fetch(remote + '/notes.txt')
    assert copy.local.startswith(str(tmp_path / 'cache'))
    assert not copy.changed()
    with open(copy.local, 'w') as fobj:  # pylint: disable=unspecified-encoding
        fobj.write('new and longer')
    assert copy.changed()
    copy.upload()
    assert (tmp_path / 'remote' / 'notes.txt').read_text() == 'new and longer'


# -- rclone ---------------------------------------------------------------------

def test_rclone_helpers():
    assert rclone.parse_time('1970-01-01T00:00:10Z') == 10
    assert rclone.parse_time('1970-01-01T01:00:10+01:00') == 10
    assert abs(rclone.parse_time('2017-05-31T16:15:57.5-02:00') - 1496254557.5) < 1e-6
    assert rclone.parse_time('garbage') == 0
    assert rclone.RcloneBackend('nas').target('/a/b') == 'nas:a/b'
    assert rclone.RcloneBackend('nas').target('/') == 'nas:'
    st = rclone.entry_stat({'IsDir': True, 'Size': -1})
    assert stat.S_ISDIR(st.st_mode) and st.st_size == 0


# -- running commands remotely ------------------------------------------------

def test_agent_run_command(backend, tmp_path):
    code, out, _ = backend.run_command(['sh', '-c', 'pwd; cat'], cwd=str(tmp_path),
                                       stdin=b'piped')
    assert code == 0
    assert out == (str(tmp_path) + '\npiped').encode()
    code, _, err = backend.run_command(['sh', '-c', 'echo oops >&2; exit 3'])
    assert code == 3 and 'oops' in err
    code, _, _ = backend.run_command(['sleep', '5'], timeout=0.5)
    assert code != 0  # killed


def test_ssh_terminal_command(tmp_path):
    import subprocess  # pylint: disable=import-outside-toplevel
    backend = agent.SSHBackend('me@example.com')
    argv = backend.terminal_command('vim "$@"', cwd='/tmp')
    assert argv[:2] == ['ssh', '-t'] and '-T' not in argv
    assert argv[-2] == 'example.com'
    assert argv[-1].startswith('exec sh -c ')

    # Run the last argument the way the remote login shell would.
    odd = tmp_path / "it's here"
    odd.mkdir()
    remote = backend.terminal_command('echo "$EDITOR"; pwd', cwd=str(odd))[-1]
    out = subprocess.check_output(['sh', '-c', remote],
                                  env={'PATH': os.environ.get('PATH', '/bin:/usr/bin')})
    assert out.decode().splitlines() == ['vi', str(odd)]


def test_rclone_has_no_terminal():
    assert rclone.RcloneBackend('nas').terminal_command('ls') is None


def test_remote_preview(backend, tmp_path):
    (tmp_path / 'a.txt').write_text(u'line one\n')
    (tmp_path / 'b.bin').write_bytes(b'\x00\x01\x02')
    path = str(tmp_path / 'a.txt')
    # without a script: the file's first bytes
    assert transfer.remote_preview(backend, path, 80, 24) == 'line one\n'
    assert transfer.remote_preview(backend, str(tmp_path / 'b.bin'), 80, 24) is None
    # with a script: it runs on the remote side, with scope.sh's exit codes
    script = b'echo "preview of $1 at ${2}x$3"; exit 5\n'
    assert transfer.remote_preview(backend, path, 80, 24, script) == \
        'preview of %s at 80x24\n' % path
    assert transfer.remote_preview(backend, path, 80, 24, b'exit 1') is None
    assert transfer.remote_preview(backend, path, 80, 24, b'exit 2') == 'line one\n'


def test_script_interpreter():
    assert transfer.script_interpreter(b'#!/usr/bin/env bash\nset -o pipefail') == 'bash'
    assert transfer.script_interpreter(b'#!/bin/zsh -f\n') == 'zsh'
    assert transfer.script_interpreter(b'echo hi') == 'sh'
