# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""The interface every location backend implements."""

from __future__ import (absolute_import, division, print_function)

import errno
import os
import posixpath
import threading
import time

from ranger.vfs import StatResult, is_dir_stat

CHUNK_SIZE = 1024 * 1024


class Backend(object):
    """Base class of all backends.

    All paths given to a backend are plain POSIX paths *inside* the location
    (the URL prefix is already stripped).  Errors are raised as OSError, just
    like the os module does, so callers can treat local and remote alike.

    Subclasses implement the ``_stat`` and ``_scandir`` primitives plus
    whatever mutating operations they support.  Stat results are cached for
    ``stat_ttl`` seconds because the user interface asks for them on every
    redraw and a network round trip per frame would be far too slow.
    """

    stat_ttl = 3.0
    name = 'backend'

    def __init__(self):
        self._cache = {}
        self._cache_lock = threading.Lock()

    # -- primitives to implement ---------------------------------------------

    def _stat(self, path, follow):
        raise NotImplementedError

    def _scandir(self, path):
        """Return (dir_stat, [(name, (stat, lstat) or None), ...])"""
        raise NotImplementedError

    def read(self, path, offset=0, size=-1):
        raise OSError(errno.ENOTSUP, 'Reading is not supported here')

    def write(self, path, data, append=False):
        raise OSError(errno.ENOTSUP, 'Writing is not supported here')

    def _mkdir(self, path, parents):
        raise OSError(errno.ENOTSUP, 'Creating directories is not supported here')

    def _touch(self, path):
        self.write(path, b'', append=True)

    def _rename(self, src, dest):
        raise OSError(errno.ENOTSUP, 'Renaming is not supported here')

    def _remove(self, path):
        raise OSError(errno.ENOTSUP, 'Deleting is not supported here')

    def _copy(self, src, dest):
        raise OSError(errno.ENOTSUP, 'Copying inside this location is not supported')

    def set_mtime(self, path, mtime):  # pylint: disable=unused-argument
        """Set a file's modification time.  Returns False if unsupported."""
        return False

    def walk(self, path):
        """Everything below a directory: {relative path: lstat}.

        Unreadable directories are reported in a second return value, a
        list of (relative path, error message), instead of aborting.
        Backends that can list a whole tree in one request override this.
        """
        result = {}
        errors = []
        pending = ['']
        while pending:
            rel = pending.pop()
            try:
                _, entries = self._scandir(posixpath.join(path, rel) if rel else path)
            except OSError as ex:
                if not rel:
                    raise
                errors.append((rel, ex.strerror or str(ex)))
                continue
            for name, stats in entries:
                child = posixpath.join(rel, name) if rel else name
                if stats is None:
                    errors.append((child, 'cannot stat'))
                    continue
                lst = stats[1]
                result[child] = lst
                if is_dir_stat(lst):
                    pending.append(child)
        return result, errors

    def close(self):
        pass

    # -- running commands on the other side ------------------------------------

    def run_command(self, argv, cwd=None, stdin=None, timeout=30):
        # pylint: disable=unused-argument
        """Run a non-interactive command there: (exit code, stdout, stderr)"""
        raise OSError(errno.ENOTSUP, 'Running commands is not supported here')

    def terminal_command(self, command, cwd=None):  # pylint: disable=unused-argument
        """A local argv that runs a shell command there, attached to our
        terminal (for vim, less, a shell, ...), or None if impossible."""
        return None

    # -- cached public API ---------------------------------------------------

    def stat(self, path, follow=True):
        key = (path, follow)
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(key)
        if hit is not None and now - hit[0] < self.stat_ttl:
            if isinstance(hit[1], OSError):
                raise hit[1]
            return hit[1]
        try:
            result = self._stat(path, follow)
        except OSError as ex:
            with self._cache_lock:
                self._cache[key] = (now, ex)
            raise
        with self._cache_lock:
            self._cache[key] = (now, result)
        return result

    def scandir(self, path):
        dir_stat, entries = self._scandir(path)
        now = time.time()
        with self._cache_lock:
            self._cache[(path, True)] = (now, dir_stat)
            for name, stats in entries:
                if stats is not None and stats[0] is not None:
                    self._cache[(posixpath.join(path, name), True)] = (now, stats[0])
                    self._cache[(posixpath.join(path, name), False)] = (now, stats[1])
        return dir_stat, entries

    def invalidate(self, *paths):
        with self._cache_lock:
            if not paths:
                self._cache.clear()
                return
            for path in paths:
                for target in (path, posixpath.dirname(path)):
                    self._cache.pop((target, True), None)
                    self._cache.pop((target, False), None)

    def mkdir(self, path, parents=False):
        self._mkdir(path, parents)
        self.invalidate(path)

    def touch(self, path):
        self._touch(path)
        self.invalidate(path)

    def rename(self, src, dest):
        self._rename(src, dest)
        self.invalidate(src, dest)

    def remove(self, path):
        self._remove(path)
        self.invalidate(path)

    def copy(self, src, dest):
        self._copy(src, dest)
        self.invalidate(dest)

    def isdir(self, path):
        try:
            return is_dir_stat(self.stat(path))
        except OSError:
            return False

    def exists(self, path):
        try:
            self.stat(path, follow=False)
            return True
        except OSError:
            return False

    # -- transfers, built on read/write --------------------------------------

    def iter_read(self, path):
        """Yield the file's contents chunk by chunk."""
        offset = 0
        while True:
            data = self.read(path, offset, CHUNK_SIZE)
            if not data:
                return
            offset += len(data)
            yield data
            if len(data) < CHUNK_SIZE:
                return

    def download(self, path, local_path):
        parent = os.path.dirname(local_path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(local_path, 'wb') as fobj:
            for chunk in self.iter_read(path):
                fobj.write(chunk)

    def upload(self, local_path, path):
        with open(local_path, 'rb') as fobj:
            first = True
            while True:
                data = fobj.read(CHUNK_SIZE)
                if not data and not first:
                    break
                self.write(path, data, append=not first)
                first = False
                if len(data) < CHUNK_SIZE:
                    break
        self.invalidate(path)


def synthetic_stat(is_dir, size=0, mtime=0, mode=None):
    import stat as statmod  # pylint: disable=import-outside-toplevel
    if mode is None:
        mode = (statmod.S_IFDIR | 0o755) if is_dir else (statmod.S_IFREG | 0o644)
    return StatResult(st_mode=mode, st_size=size, st_mtime=mtime)
