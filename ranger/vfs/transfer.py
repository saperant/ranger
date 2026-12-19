# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""Moving files between locations, and local working copies of remote files.

Programs started by rifle can only open local files, so a remote file is
downloaded into ranger's cache directory first, opened from there, and
uploaded again if the program changed it (when the program ran in the
foreground; ranger cannot know when a forked program is done).
"""

from __future__ import (absolute_import, division, print_function)

import os
import stat as statmod
import tempfile

from ranger import vfs


def cache_root():
    import ranger  # pylint: disable=import-outside-toplevel
    base = getattr(getattr(ranger, 'args', None), 'cachedir', None) \
        or os.path.expanduser('~/.cache/ranger')
    return os.path.join(base, 'remote')


def neutral_cwd():
    """An empty local directory to work in while browsing a remote."""
    path = os.path.join(cache_root(), 'cwd')
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


def local_copy_path(path):
    scheme, authority, rest = vfs.split_url(path)
    safe_authority = authority.replace('/', '_') or '_'
    return os.path.join(cache_root(), scheme, safe_authority, rest.lstrip('/'))


class WorkingCopy(object):  # pylint: disable=too-few-public-methods
    """A downloaded remote file and the state needed to upload changes."""

    def __init__(self, remote, local):
        self.remote = remote
        self.local = local
        self.mtime = os.stat(local).st_mtime
        self.size = os.stat(local).st_size

    def changed(self):
        try:
            st = os.stat(self.local)
        except OSError:
            return False
        return st.st_mtime != self.mtime or st.st_size != self.size

    def upload(self):
        vfs.get_backend(self.remote).upload(self.local, vfs.remote_path(self.remote))
        self.mtime = os.stat(self.local).st_mtime
        self.size = os.stat(self.local).st_size


def fetch(path):
    """Download a remote file into the cache and return a WorkingCopy."""
    local = local_copy_path(path)
    parent = os.path.dirname(local)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    vfs.get_backend(path).download(vfs.remote_path(path), local)
    return WorkingCopy(path, local)


# ---------------------------------------------------------------------------
# Generic operations that accept local and remote paths alike
# ---------------------------------------------------------------------------

def _backend_and_path(path):
    return vfs.get_backend(path), (vfs.remote_path(path) if vfs.is_remote(path) else path)


def mkdir(path, parents=True):
    backend, inner = _backend_and_path(path)
    backend.mkdir(inner, parents=parents)


def touch(path):
    backend, inner = _backend_and_path(path)
    backend.touch(inner)


def remove(path):
    backend, inner = _backend_and_path(path)
    backend.remove(inner)


def rename(src, dest):
    if vfs.prefix(src) != vfs.prefix(dest):
        for _ in copy(src, dest):
            pass
        remove(src)
        return
    backend, inner_src = _backend_and_path(src)
    backend.rename(inner_src, _backend_and_path(dest)[1])


def copy(src, dest, progress=None):
    """Copy a file or a directory tree, between any two locations.

    ``progress`` is called with the number of bytes copied so far, if given.
    Returns a generator so that a loader can run it bit by bit.
    """
    src_backend, src_inner = _backend_and_path(src)
    dest_backend, dest_inner = _backend_and_path(dest)

    if src_backend is dest_backend:
        src_backend.copy(src_inner, dest_inner)
        yield
        return

    st = src_backend.stat(src_inner, follow=False)
    if statmod.S_ISDIR(st.st_mode):
        dest_backend.mkdir(dest_inner, parents=True)
        _, entries = src_backend.scandir(src_inner)
        for name, _ in entries:
            for step in copy(vfs.join(src, name), vfs.join(dest, name), progress):
                yield step
        return

    if not vfs.is_remote(src):
        dest_backend.upload(src_inner, dest_inner)
    elif not vfs.is_remote(dest):
        src_backend.download(src_inner, dest_inner)
    else:  # between two different remotes: go through a temporary file
        fd, tmp = tempfile.mkstemp(prefix='ranger-transfer-')
        os.close(fd)
        try:
            src_backend.download(src_inner, tmp)
            dest_backend.upload(tmp, dest_inner)
        finally:
            os.remove(tmp)
    if progress:
        progress(st.st_size)
    yield


# ---------------------------------------------------------------------------
# Previews
# ---------------------------------------------------------------------------

PREVIEW_BYTES = 32 * 1024


def _as_text(data):
    if b'\x00' in data[:8192]:
        return None
    return data.decode('utf-8', 'replace')


def script_interpreter(script):
    """The shell named in a script's #! line (scope.sh needs bash), or sh."""
    first = script.split(b'\n', 1)[0].decode('utf-8', 'replace')
    if not first.startswith('#!'):
        return 'sh'
    words = first[2:].split()
    if not words:
        return 'sh'
    if os.path.basename(words[0]) == 'env' and len(words) > 1:
        return words[1]
    return os.path.basename(words[0])


def remote_preview(backend, path, width, height, script=None):
    """Text preview of a remote file, or None.

    With a preview script and a backend that runs commands, the script runs
    on the remote side (fed through ``sh -s``), following scope.sh's exit
    code conventions for text output.  Otherwise, or when the script asks
    for it (exit code 2), the file's first bytes are shown if they are text.
    """
    if script is not None:
        try:
            code, out, _ = backend.run_command(
                [script_interpreter(script), '-s', '--', path, str(width), str(height),
                 '/tmp/.ranger-remote-preview', 'False'],
                stdin=script, timeout=15)
        except OSError:
            code = None  # cannot run commands there: read the file instead
        if code in (0, 3, 4, 5):
            return out.decode('utf-8', 'replace')
        if code not in (2, None):
            return None
    return _as_text(backend.read(path, 0, PREVIEW_BYTES))
