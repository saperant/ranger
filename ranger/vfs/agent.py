# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""Backends that talk to ranger's remote agent (ranger/vfs/server.py).

This is the VS Code remote model: instead of turning every file system call
into a shell command, ranger starts a small agent on the other side once and
then exchanges JSON messages with it over a pipe.  The agent is sent along
with the command that starts it, so nothing has to be installed remotely
except a Python interpreter (2.6+ or 3.x).

The pipe can be anything that runs a command somewhere and connects its
stdin/stdout: ``ssh host`` is the common case, but the same agent works
through ``docker exec -i``, ``kubectl exec -i`` or just locally.
"""

from __future__ import (absolute_import, division, print_function)

import base64
import errno
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import zlib

from ranger.vfs import StatResult, lookup_remote, split_url
from ranger.vfs.backend import Backend

_ERRORS = 'surrogateescape' if sys.version_info[0] >= 3 else 'replace'

# Programs run through rifle expect $EDITOR and $PAGER; give the remote side
# sensible defaults without overriding the remote user's own choice.
REMOTE_ENV = (': "${EDITOR:=${VISUAL:-vi}}" "${PAGER:=less}"; '
              'export EDITOR PAGER; ')


def shell_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


DEFAULT_SSH_COMMAND = ('ssh -T -o BatchMode=yes -o ConnectTimeout=10 '
                       '-o ServerAliveInterval=15')


def agent_source():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'server.py')
    with open(path, 'rb') as fobj:
        return fobj.read()


def bootstrap_code():
    """A one line Python program that unpacks and runs the agent.

    It contains no quote characters other than double quotes, so it can be
    wrapped in single quotes for a remote shell.
    """
    packed = base64.b64encode(zlib.compress(agent_source(), 9)).decode('ascii')
    return ('import base64,zlib;exec(compile(zlib.decompress(base64.b64decode("%s")),'
            '"ranger-agent","exec"))' % packed)


class AgentBackend(Backend):
    """Runs the agent through an arbitrary command and talks to it."""

    name = 'agent'

    def __init__(self, argv, label=None):
        Backend.__init__(self)
        self.argv = list(argv)
        self.label = label or ' '.join(self.argv[:2])
        self._proc = None
        self._stderr = None
        self._lock = threading.RLock()
        self._next_id = 0
        self.info = None

    # -- connection handling -------------------------------------------------

    def _connect(self):
        self._stderr = tempfile.TemporaryFile()
        try:
            self._proc = subprocess.Popen(  # pylint: disable=consider-using-with
                self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self._stderr, bufsize=0, close_fds=True)
        except OSError as ex:
            self._proc = None
            raise OSError(ex.errno, 'Cannot start %s: %s' % (self.argv[0], ex.strerror))
        try:
            self.info = self._call_connected('hello', {}, connecting=True)
        except OSError:
            self.close()
            raise

    def _ensure_connected(self):
        if self._proc is None or self._proc.poll() is not None:
            self._proc = None
            self._connect()

    def _error_output(self):
        if self._stderr is None:
            return ''
        try:
            self._stderr.seek(0)
            text = self._stderr.read().decode('utf-8', 'replace').strip()
        except (OSError, ValueError):
            return ''
        return text.splitlines()[-1] if text else ''

    def close(self):
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None:
                for stream in (proc.stdin, proc.stdout):
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
                try:
                    proc.terminate()
                    proc.wait()
                except OSError:
                    pass
            if self._stderr is not None:
                self._stderr.close()
                self._stderr = None

    # -- RPC -----------------------------------------------------------------

    def call(self, op, **args):
        with self._lock:
            self._ensure_connected()
            return self._call_connected(op, args)

    def _call_connected(self, op, args, connecting=False):
        self._next_id += 1
        rid = self._next_id
        line = json.dumps({'id': rid, 'op': op, 'args': args}) + '\n'
        try:
            self._proc.stdin.write(line.encode('utf-8', _ERRORS))
            self._proc.stdin.flush()
            reply = self._proc.stdout.readline()
        except (OSError, IOError, ValueError):
            reply = b''
        if not reply:
            detail = self._error_output()
            self.close()
            what = 'Cannot connect to %s' if connecting else 'Connection to %s lost'
            raise OSError(errno.EIO, (what % self.label) + ((': ' + detail) if detail else ''))
        try:
            response = json.loads(reply.decode('utf-8', _ERRORS))
        except ValueError:
            self.close()
            raise OSError(errno.EIO, 'Garbled reply from %s: %r' % (self.label, reply[:80]))
        if response.get('id') != rid:
            self.close()
            raise OSError(errno.EIO, 'Out of order reply from %s' % self.label)
        if 'err' in response:
            code, message = response['err']
            raise OSError(code or errno.EIO, message)
        return response.get('ok')

    # -- Backend interface ---------------------------------------------------

    def _stat(self, path, follow):
        return StatResult.from_list(self.call('stat', path=path, follow=follow))

    def _scandir(self, path):
        result = self.call('scandir', path=path)
        entries = []
        for name, pair in result['entries']:
            if pair is None:
                entries.append((name, None))
            else:
                lst = StatResult.from_list(pair[1])
                st = StatResult.from_list(pair[0]) if pair[0] is not None else None
                entries.append((name, (st, lst) if st is not None else None))
        return StatResult.from_list(result['stat']), entries

    def read(self, path, offset=0, size=-1):
        return base64.b64decode(self.call('read', path=path, offset=offset, size=size))

    def write(self, path, data, append=False):
        self.call('write', path=path, data=base64.b64encode(data).decode('ascii'),
                  append=append)
        self.invalidate(path)

    def run_command(self, argv, cwd=None, stdin=None, timeout=30):
        """Run a non-interactive command remotely: (exit code, stdout bytes, stderr)"""
        result = self.call('exec', argv=list(argv), cwd=cwd, timeout=timeout,
                           stdin=base64.b64encode(stdin).decode('ascii') if stdin else None)
        return result['rc'], base64.b64decode(result['out']), result['err']

    def realpath(self, path):
        return self.call('realpath', path=path)

    def _mkdir(self, path, parents):
        self.call('mkdir', path=path, parents=parents)

    def _touch(self, path):
        self.call('touch', path=path)

    def _rename(self, src, dest):
        self.call('rename', src=src, dest=dest)

    def _remove(self, path):
        self.call('remove', path=path)

    def _copy(self, src, dest):
        self.call('copy', src=src, dest=dest)

    def set_mtime(self, path, mtime):
        self.call('utime', path=path, mtime=mtime)
        self.invalidate(path)
        return True

    def walk(self, path):
        """The whole tree in one round trip instead of one per directory."""
        result = self.call('walk', path=path)
        return (dict((rel, StatResult.from_list(st)) for rel, st in result['entries']),
                [tuple(err) for err in result['errors']])


def parse_authority(authority):
    """'user@host:22' -> ('user', 'host', '22')"""
    user = port = None
    host = authority
    if '@' in host:
        user, host = host.rsplit('@', 1)
    if host.startswith('['):  # [ipv6]:port
        end = host.find(']')
        if end != -1:
            rest = host[end + 1:]
            host = host[1:end]
            if rest.startswith(':'):
                port = rest[1:]
    elif host.count(':') == 1:
        host, port = host.split(':')
    return user, host, port or None


def _setting(name, default):
    from ranger import vfs  # pylint: disable=import-outside-toplevel
    fm = vfs.FM
    if fm is None:
        return default
    try:
        value = getattr(fm.settings, name)
    except (AttributeError, KeyError):
        return default
    return value or default


class SSHBackend(AgentBackend):
    """The agent over SSH: ssh://[user@]host[:port]/path

    The ssh command comes from the remote_ssh_command setting.  ranger cannot
    answer password prompts, so use keys, an ssh-agent or a ControlMaster
    connection.
    """

    name = 'ssh'

    def __init__(self, authority):
        configured = lookup_remote(authority)
        if configured is not None and split_url(configured)[0] == 'ssh':
            authority = split_url(configured)[1]
        user, host, port = parse_authority(authority)
        argv = shlex.split(_setting('remote_ssh_command', DEFAULT_SSH_COMMAND))
        if port:
            argv += ['-p', port]
        if user:
            argv += ['-l', user]
        self.ssh_argv = argv + ['--', host]
        python = _setting('remote_python', 'python3')
        argv = self.ssh_argv + ["%s -c '%s'" % (python, bootstrap_code())]
        AgentBackend.__init__(self, argv, label=authority)

    def terminal_command(self, command, cwd=None):
        # Same connection settings, but with a terminal (-t instead of -T).
        argv = [arg for arg in self.ssh_argv if arg != '-T']
        argv.insert(1, '-t')
        script = REMOTE_ENV + command
        if cwd:
            script = 'cd %s && %s' % (shell_quote(cwd), script)
        return argv + ['exec sh -c %s' % shell_quote(script)]
