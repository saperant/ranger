# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""The ranger remote agent.

This is the "server half" of ranger's remote support, in the spirit of the
VS Code remote server: ranger starts this script on the remote machine (for
example through ``ssh host python3 -c ...``) and talks to it over the
process's stdin/stdout with a tiny line based JSON protocol.

The file must stay self contained: it may only import the Python standard
library, it must not import anything from ranger and it has to work on both
Python 2 and Python 3, because it is sent verbatim to machines we know
nothing about.

Protocol: every request is one line of JSON:

    {"id": 1, "op": "stat", "args": {"path": "/etc"}}

and every response is one line of JSON:

    {"id": 1, "ok": <result>}            on success, or
    {"id": 1, "err": [errno, "message"]} on failure.
"""

from __future__ import (absolute_import, division, print_function)

import base64
import json
import os
import shutil
import stat as statmod
import subprocess
import sys
import threading

PROTOCOL_VERSION = 2
MAX_OUTPUT = 4 * 1024 * 1024

try:
    import pwd
    import grp
except ImportError:  # pragma: no cover (Windows)
    pwd = None
    grp = None

_OWNERS = {}
_GROUPS = {}


def _owner(uid):
    if uid not in _OWNERS:
        try:
            _OWNERS[uid] = pwd.getpwuid(uid)[0]
        except Exception:  # pylint: disable=broad-except
            _OWNERS[uid] = str(uid)
    return _OWNERS[uid]


def _group(gid):
    if gid not in _GROUPS:
        try:
            _GROUPS[gid] = grp.getgrgid(gid)[0]
        except Exception:  # pylint: disable=broad-except
            _GROUPS[gid] = str(gid)
    return _GROUPS[gid]


def _stat_to_list(st):
    return [st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
            st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
            _owner(st.st_uid), _group(st.st_gid)]


def _stat_pair(path):
    """Return [stat, lstat] like ranger's preload tuples, or None."""
    try:
        lst = os.lstat(path)
    except OSError:
        return None
    if statmod.S_ISLNK(lst.st_mode):
        try:
            st = os.stat(path)
        except OSError:
            return [None, _stat_to_list(lst)]
        return [_stat_to_list(st), _stat_to_list(lst)]
    lst_list = _stat_to_list(lst)
    return [lst_list, lst_list]


def op_hello(**_):
    return {
        'protocol': PROTOCOL_VERSION,
        'python': sys.version.split()[0],
        'platform': sys.platform,
        'home': os.path.expanduser('~'),
    }


def op_stat(path, follow=True):
    return _stat_to_list(os.stat(path) if follow else os.lstat(path))


def op_scandir(path):
    names = os.listdir(path)
    entries = []
    for name in names:
        full = os.path.join(path, name)
        entries.append([name, _stat_pair(full)])
    return {'stat': _stat_to_list(os.stat(path)), 'entries': entries}


def op_readlink(path):
    return os.readlink(path)


def op_realpath(path):
    return os.path.realpath(path)


def op_read(path, offset=0, size=-1):
    with open(path, 'rb') as fobj:
        fobj.seek(offset)
        data = fobj.read(size)
    return base64.b64encode(data).decode('ascii')


def op_write(path, data, append=False):
    with open(path, 'ab' if append else 'wb') as fobj:
        fobj.write(base64.b64decode(data.encode('ascii')))
    return True


def op_mkdir(path, parents=False):
    if parents:
        os.makedirs(path)
    else:
        os.mkdir(path)
    return True


def op_touch(path):
    with open(path, 'ab'):
        os.utime(path, None)
    return True


def op_rename(src, dest):
    parent = os.path.dirname(dest)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    os.rename(src, dest)
    return True


def op_remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
    return True


def op_copy(src, dest):
    if os.path.isdir(src) and not os.path.islink(src):
        shutil.copytree(src, dest, symlinks=True)
    else:
        shutil.copy2(src, dest)
    return True


def op_utime(path, mtime):
    os.utime(path, (mtime, mtime))
    return True


def op_walk(path):
    """Every item below a directory, as [[relative path, lstat], ...]"""
    entries = []
    errors = []
    os.lstat(path)  # a missing root is an error, not an empty tree
    pending = ['']
    while pending:
        rel = pending.pop()
        full = os.path.join(path, rel) if rel else path
        try:
            names = os.listdir(full)
        except OSError as ex:
            if not rel:
                raise
            errors.append([rel, ex.strerror or str(ex)])
            continue
        for name in names:
            child = os.path.join(rel, name) if rel else name
            try:
                lst = os.lstat(os.path.join(full, name))
            except OSError as ex:
                errors.append([child, ex.strerror or str(ex)])
                continue
            entries.append([child, _stat_to_list(lst)])
            if statmod.S_ISDIR(lst.st_mode):
                pending.append(child)
    return {'entries': entries, 'errors': errors}


def op_chmod(path, mode):
    os.chmod(path, mode)
    return True


def op_exec(argv, cwd=None, stdin=None, timeout=30):
    """Run a non-interactive command and return its exit code and output.

    stdin and stdout travel base64 encoded; output is capped at MAX_OUTPUT.
    """
    proc = subprocess.Popen(  # pylint: disable=consider-using-with
        argv, cwd=cwd or None, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, close_fds=True)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        out, err = proc.communicate(
            base64.b64decode(stdin.encode('ascii')) if stdin else None)
    finally:
        timer.cancel()
    return {'rc': proc.returncode,
            'out': base64.b64encode(out[:MAX_OUTPUT]).decode('ascii'),
            'err': err[-2000:].decode('utf-8', 'replace')}


OPS = dict((name[3:], func) for name, func in list(globals().items())
           if name.startswith('op_'))


def _decode_str(value):
    """On Python 2, json gives us unicode; turn it into a native str."""
    # pylint: disable=undefined-variable
    if sys.version_info[0] < 3 and isinstance(value, unicode):  # noqa: F821
        return value.encode(sys.getfilesystemencoding() or 'utf-8', 'replace')
    return value


def handle(line):
    try:
        request = json.loads(line)
    except ValueError:
        return {'id': None, 'err': [0, 'malformed request']}
    rid = request.get('id')
    func = OPS.get(request.get('op'))
    if func is None:
        return {'id': rid, 'err': [0, 'unknown operation %r' % request.get('op')]}
    args = dict((str(k), _decode_str(v)) for k, v in request.get('args', {}).items())
    try:
        return {'id': rid, 'ok': func(**args)}
    except EnvironmentError as ex:
        return {'id': rid, 'err': [ex.errno or 0, ex.strerror or str(ex)]}
    except Exception as ex:  # pylint: disable=broad-except
        return {'id': rid, 'err': [0, '%s: %s' % (type(ex).__name__, ex)]}


def _streams():
    if sys.version_info[0] >= 3:
        import io  # pylint: disable=import-outside-toplevel
        # surrogateescape keeps undecodable file names round-trippable.
        stdin = io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8',
                                 errors='surrogateescape')
        stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                  errors='surrogateescape', line_buffering=True)
        return stdin, stdout
    return sys.stdin, sys.stdout


def main():
    stdin, stdout = _streams()
    while True:
        line = stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        stdout.write(json.dumps(handle(line)) + '\n')
        stdout.flush()


if __name__ == '__main__':
    main()
