# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""A small virtual file system layer for remote locations.

ranger was written for the local file system and calls ``os`` directly almost
everywhere.  This package lets other places be browsed as well, VS Code
style: the user interface stays local while a *backend* answers file system
questions for paths that are not local.

Paths
-----
Local paths stay plain strings (``/home/me``).  Every other location is a URL
whose path part is a normal POSIX path::

    ssh://[user@]host[:port]/some/path   remote agent over SSH (see agent.py)
    ssh://name/some/path                 same, for a remote added with
                                         :remote_add name ssh://...
    rclone://remote/some/path            any rclone remote: SMB, FTP, SFTP,
                                         WebDAV, S3, Google Drive, ...
    locations://                         virtual root listing "/" and the
                                         configured remotes side by side

The helpers in this module (``join``, ``dirname``, ``normpath``, ...) work on
both kinds of paths, so the rest of ranger can keep treating paths as
strings.
"""

from __future__ import (absolute_import, division, print_function)

import os
import posixpath
import re
import stat as statmod
import threading

ROOT = 'locations://'
ROOT_NAME = 'locations'

# Only known schemes count, so that a local file named 'foo://x' stays local.
SCHEMES = ('ssh', 'rclone')
_URL_RE = re.compile(r'^(%s)://([^/]*)(/.*)?$' % '|'.join(SCHEMES), re.S)

# name -> url of the user's configured remotes, in insertion order
_REMOTES = []
_BACKENDS = {}
_BACKEND_LOCK = threading.Lock()

# The FM object, so backends can read settings.  Set by ranger.core.fm.
FM = None


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def split_url(path):
    """Split a path into (scheme, authority, path).

    Local paths give (None, None, path).
    """
    if path == ROOT:
        return ('locations', '', '/')
    match = _URL_RE.match(path)
    if not match:
        return (None, None, path)
    return (match.group(1), match.group(2), match.group(3) or '/')


def is_remote(path):
    """True for every path that is not on the local file system."""
    return path == ROOT or _URL_RE.match(path) is not None


def is_root(path):
    return path == ROOT


def prefix(path):
    """'ssh://host/a/b' -> 'ssh://host', local paths -> ''"""
    scheme, authority, _ = split_url(path)
    if scheme is None or path == ROOT:
        return ''
    return '%s://%s' % (scheme, authority)


def location_root(path):
    """The root directory of the location the path belongs to."""
    if path == ROOT:
        return ROOT
    pre = prefix(path)
    return pre + '/' if pre else '/'


def normpath(path):
    if path == ROOT:
        return ROOT
    scheme, _, rest = split_url(path)
    if scheme is None:
        return posixpath.normpath(path)
    return prefix(path) + '/' + posixpath.normpath(rest).lstrip('/')


def abspath(path):
    if is_remote(path):
        return normpath(path)
    return os.path.abspath(path)


def expanduser(path):
    if is_remote(path):
        return path
    return os.path.expanduser(path)


def join(base, *parts):
    """Like os.path.join.  A part that is absolute (local or URL) restarts."""
    result = base
    for part in parts:
        if not part:
            continue
        if part.startswith('/') or is_remote(part):
            result = part
        elif result == ROOT:
            pass  # only absolute paths live below the virtual root
        elif result.endswith('/'):
            result += part
        else:
            result += '/' + part
    return result


def dirname(path):
    if path == ROOT:
        return ROOT
    scheme, _, rest = split_url(path)
    if scheme is None:
        return posixpath.dirname(path)
    return prefix(path) + posixpath.dirname(rest)


def basename(path):
    if path == ROOT:
        return ROOT_NAME
    scheme, _, rest = split_url(path)
    if scheme is None:
        return posixpath.basename(path)
    if rest.rstrip('/') == '':
        return display_name(path)
    return posixpath.basename(rest.rstrip('/'))


def relpath(path, start):
    if not is_remote(path):
        return os.path.relpath(path, start)
    if prefix(path) != prefix(start):
        return path
    return posixpath.relpath(split_url(path)[2], split_url(start)[2])


def remote_path(path):
    """The plain path part that the backend understands."""
    return split_url(path)[2]


def components(path):
    """Directories from the location root down to the path, inclusive."""
    if path == ROOT:
        return [ROOT]
    root = location_root(path)
    result = [root]
    current = root
    for comp in remote_path(path).split('/') if is_remote(path) else path.split('/'):
        if not comp:
            continue
        current = join(current, comp)
        result.append(current)
    return result


def depth(path):
    return len(components(path)) - 1


def display_name(path):
    """A user friendly name for a location root."""
    if path in ('/', ''):
        return '/'
    pre = prefix(path)
    for name, url in _REMOTES:
        if prefix(url) == pre:
            return name
    return pre


# ---------------------------------------------------------------------------
# Stat results
# ---------------------------------------------------------------------------

class StatResult(object):  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """Duck-typed replacement for os.stat_result.

    st_owner and st_group carry the owner and group names as the remote side
    sees them, since numeric ids mean nothing on this machine.
    """
    __slots__ = ('st_mode', 'st_ino', 'st_dev', 'st_nlink', 'st_uid', 'st_gid',
                 'st_size', 'st_atime', 'st_mtime', 'st_ctime', 'st_owner', 'st_group')

    _DEFAULTS = (0, 0, 0, 1, 0, 0, 0, 0, 0, None, None, None)

    def __init__(self, *values, **kwargs):
        values = tuple(values) + self._DEFAULTS[len(values):]
        (self.st_mode, self.st_ino, self.st_dev, self.st_nlink, self.st_uid,
         self.st_gid, self.st_size, self.st_atime, self.st_mtime, self.st_ctime,
         self.st_owner, self.st_group) = values
        for name, value in kwargs.items():
            setattr(self, name, value)
        if self.st_ctime is None:
            self.st_ctime = self.st_mtime

    @classmethod
    def from_list(cls, values):
        if values is None:
            return None
        return cls(*values)

    @classmethod
    def directory(cls, mtime=0):
        return cls(st_mode=statmod.S_IFDIR | 0o755, st_mtime=mtime)

    def __repr__(self):
        return '<StatResult mode=%o size=%d>' % (self.st_mode, self.st_size)


def is_dir_stat(st):
    return st is not None and statmod.S_ISDIR(st.st_mode)


# ---------------------------------------------------------------------------
# Remote registry
# ---------------------------------------------------------------------------

def add_remote(name, url):
    url = normpath(url)
    remove_remote(name)
    _REMOTES.append((name, url))


def remove_remote(name):
    """Forget a remote and close the connections that belong to it."""
    keys = set()
    for remote_name, url in _REMOTES:
        if remote_name == name:
            scheme, authority, _ = split_url(url)
            keys.update([(scheme, authority), (scheme, name)])
    _REMOTES[:] = [(n, u) for (n, u) in _REMOTES if n != name]
    with _BACKEND_LOCK:
        for key in keys:
            backend = _BACKENDS.pop(key, None)
            if backend is not None:
                backend.close()


def remotes():
    return list(_REMOTES)


def lookup_remote(authority):
    """Map 'name' to the URL the user configured for it, if any."""
    for name, url in _REMOTES:
        if name == authority:
            return url
    return None


def start_path(path):
    """Where to land when a location root is entered from locations://

    For a remote added as ``:remote_add work ssh://me@host/home/me`` that is
    /home/me rather than the remote's "/".
    """
    if path == ROOT or location_root(path) != path:
        return path
    for _, url in _REMOTES:
        if location_root(url) == path:
            return url
    return path


def locations_enabled():
    """Show the virtual root above "/" only when there is something to show."""
    return bool(_REMOTES) or bool(discovered_remotes())


def discovered_remotes():
    from ranger.vfs.root import discover  # pylint: disable=import-outside-toplevel
    return discover(FM)


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

def get_backend(path):
    """Return the backend object responsible for a (remote) path."""
    scheme, authority, _ = split_url(path)
    key = (scheme, authority)
    with _BACKEND_LOCK:
        backend = _BACKENDS.get(key)
        if backend is None:
            backend = _create_backend(scheme, authority)
            _BACKENDS[key] = backend
        return backend


def _create_backend(scheme, authority):
    # pylint: disable=import-outside-toplevel
    if scheme is None:
        from ranger.vfs.local import LocalBackend
        return LocalBackend()
    if scheme == 'locations':
        from ranger.vfs.root import LocationsBackend
        return LocationsBackend()
    if scheme == 'ssh':
        from ranger.vfs.agent import SSHBackend
        return SSHBackend(authority)
    if scheme == 'rclone':
        from ranger.vfs.rclone import RcloneBackend
        return RcloneBackend(authority)
    raise OSError(0, 'Unsupported location type: %s://' % scheme)


def shutdown():
    """Close every connection.  Called when ranger exits."""
    with _BACKEND_LOCK:
        for backend in _BACKENDS.values():
            try:
                backend.close()
            except Exception:  # pylint: disable=broad-except
                pass
        _BACKENDS.clear()


def stat(path, follow=True):
    return get_backend(path).stat(remote_path(path), follow=follow)


def isdir(path):
    if not is_remote(path):
        return os.path.isdir(path)
    try:
        return is_dir_stat(stat(path))
    except OSError:
        return False


def exists(path):
    if not is_remote(path):
        return os.path.lexists(path)
    try:
        stat(path, follow=False)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Running blocking backend calls without freezing the UI
# ---------------------------------------------------------------------------

class Job(object):
    """Run a function in a thread.  A minimal concurrent.futures.Future."""

    def __init__(self, func, *args, **kwargs):
        self._event = threading.Event()
        self._result = None
        self._error = None
        thread = threading.Thread(target=self._run, args=(func, args, kwargs))
        thread.daemon = True
        thread.start()

    def _run(self, func, args, kwargs):
        try:
            self._result = func(*args, **kwargs)
        except BaseException as ex:  # pylint: disable=broad-except
            self._error = ex
        self._event.set()

    def done(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        self._event.wait(timeout)
        return self._event.is_set()

    def result(self):
        self._event.wait()
        if self._error is not None:
            raise self._error  # pylint: disable=raising-bad-type
        return self._result
