# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""The local file system, behind the same interface as the remote backends.

ranger's core still talks to ``os`` directly for local paths; this backend
exists so that transfers between two locations can treat both ends alike.
"""

from __future__ import (absolute_import, division, print_function)

import os
import shutil

from ranger.vfs.backend import Backend


class LocalBackend(Backend):
    name = 'local'
    stat_ttl = 0

    def _stat(self, path, follow):
        return os.stat(path) if follow else os.lstat(path)

    def _scandir(self, path):
        entries = []
        for name in os.listdir(path):
            full = os.path.join(path, name)
            try:
                lst = os.lstat(full)
                st = os.stat(full) if os.path.islink(full) else lst
                entries.append((name, (st, lst)))
            except OSError:
                entries.append((name, None))
        return os.stat(path), entries

    def read(self, path, offset=0, size=-1):
        with open(path, 'rb') as fobj:
            fobj.seek(offset)
            return fobj.read(size)

    def write(self, path, data, append=False):
        with open(path, 'ab' if append else 'wb') as fobj:
            fobj.write(data)

    def _mkdir(self, path, parents):
        if parents:
            os.makedirs(path)
        else:
            os.mkdir(path)

    def _touch(self, path):
        with open(path, 'ab'):
            os.utime(path, None)

    def _rename(self, src, dest):
        os.renames(src, dest)

    def _remove(self, path):
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)

    def _copy(self, src, dest):
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dest, symlinks=True)
        else:
            shutil.copy2(src, dest)

    def set_mtime(self, path, mtime):
        os.utime(path, (mtime, mtime))
        return True

    def download(self, path, local_path):
        shutil.copy2(path, local_path)

    def upload(self, local_path, path):
        shutil.copy2(local_path, path)
