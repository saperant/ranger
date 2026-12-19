# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""rclone://remote/path - every storage system rclone supports.

rclone (https://rclone.org) speaks SMB, FTP, SFTP, WebDAV, S3, Google Drive,
OneDrive, Dropbox and many more.  Configure a remote with ``rclone config``
and browse it in ranger as ``rclone://<remote name>/``.

Paths are relative to the remote's own root, so ``rclone://box/a`` is what
rclone calls ``box:a``.
"""

from __future__ import (absolute_import, division, print_function)

import calendar
import errno
import json
import re
import subprocess
import time

from ranger.vfs.backend import Backend, synthetic_stat

_TIME_RE = re.compile(
    r'^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?(Z|([+-])(\d\d):(\d\d))?$')


def parse_time(text):
    """Parse rclone's RFC 3339 ModTime into a unix timestamp."""
    match = _TIME_RE.match(text or '')
    if not match:
        return 0
    parts = [int(match.group(i)) for i in range(1, 7)]
    stamp = calendar.timegm(tuple(parts) + (0, 0, 0))
    if match.group(7):
        stamp += float(match.group(7))
    if match.group(9):
        offset = int(match.group(10)) * 3600 + int(match.group(11)) * 60
        stamp -= offset if match.group(9) == '+' else -offset
    return stamp


def entry_stat(entry):
    return synthetic_stat(entry.get('IsDir', False),
                          size=max(0, entry.get('Size', 0) or 0),
                          mtime=parse_time(entry.get('ModTime')))


class RcloneBackend(Backend):
    name = 'rclone'

    def __init__(self, remote, executable='rclone'):
        Backend.__init__(self)
        self.remote = remote
        self.executable = executable

    def target(self, path):
        return '%s:%s' % (self.remote, path.lstrip('/'))

    def run(self, *args, **kw):
        cmd = [self.executable] + list(args)
        try:
            proc = subprocess.Popen(  # pylint: disable=consider-using-with
                cmd, stdin=subprocess.PIPE if 'data' in kw else None,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
        except OSError as ex:
            raise OSError(ex.errno, 'Cannot run rclone: %s' % ex.strerror)
        out, err = proc.communicate(kw.get('data'))
        if proc.returncode != 0:
            message = err.decode('utf-8', 'replace').strip().splitlines()
            message = message[-1] if message else 'rclone failed'
            code = errno.ENOENT if proc.returncode == 3 or 'not found' in message \
                else errno.EIO
            raise OSError(code, message)
        return out

    def _stat(self, path, follow):
        if path.strip('/') == '':
            return synthetic_stat(True)
        out = self.run('lsjson', '--stat', self.target(path))
        return entry_stat(json.loads(out.decode('utf-8')))

    def _scandir(self, path):
        out = self.run('lsjson', self.target(path))
        entries = []
        for entry in json.loads(out.decode('utf-8')):
            stat = entry_stat(entry)
            entries.append((entry['Name'], (stat, stat)))
        return self.stat(path), entries

    def read(self, path, offset=0, size=-1):
        args = ['cat']
        if offset:
            args += ['--offset', str(offset)]
        if size is not None and size >= 0:
            args += ['--count', str(size)]
        return self.run(*(args + [self.target(path)]))

    def write(self, path, data, append=False):
        if append:
            raise OSError(errno.ENOTSUP, 'rclone cannot append to files')
        self.run('rcat', self.target(path), data=data)
        self.invalidate(path)

    def download(self, path, local_path):
        self.run('copyto', self.target(path), local_path)

    def upload(self, local_path, path):
        self.run('copyto', local_path, self.target(path))
        self.invalidate(path)

    def _mkdir(self, path, parents):
        self.run('mkdir', self.target(path))

    def _touch(self, path):
        self.run('touch', self.target(path))

    def _rename(self, src, dest):
        self.run('moveto', self.target(src), self.target(dest))

    def _remove(self, path):
        if self.isdir(path):
            self.run('purge', self.target(path))
        else:
            self.run('deletefile', self.target(path))

    def _copy(self, src, dest):
        self.run('copyto', self.target(src), self.target(dest))

    def set_mtime(self, path, mtime):
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(int(mtime)))
        fraction = ('%.6f' % (mtime - int(mtime)))[1:]
        self.run('touch', '--no-create', '--timestamp', stamp + fraction, self.target(path))
        self.invalidate(path)
        return True

    def walk(self, path):
        """``rclone lsjson -R``: the whole tree in one request."""
        out = self.run('lsjson', '-R', self.target(path))
        result = {}
        for entry in json.loads(out.decode('utf-8')):
            result[entry['Path']] = entry_stat(entry)
        return result, []


def list_remotes(executable='rclone'):
    """Names of the remotes in the user's rclone config, or [] without rclone."""
    try:
        proc = subprocess.Popen(  # pylint: disable=consider-using-with
            [executable, 'listremotes'], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, close_fds=True)
        out, _ = proc.communicate()
    except OSError:
        return []
    return [line.strip().rstrip(':') for line in out.decode('utf-8', 'replace').splitlines()
            if line.strip()]
