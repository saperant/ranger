# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""locations:// - the virtual directory above "/".

It lists the local root "/" next to every remote location, so that moving
left from "/" shows the remote servers side by side with the local disk.
"""

from __future__ import (absolute_import, division, print_function)

import os
import re

from ranger import vfs
from ranger.vfs.backend import Backend, synthetic_stat

_DISCOVERED = {}


def ssh_config_hosts(path=None):
    """Concrete host aliases from ~/.ssh/config (wildcard patterns skipped)."""
    path = path or os.path.expanduser('~/.ssh/config')
    hosts = []
    try:
        with open(path, 'r') as fobj:  # pylint: disable=unspecified-encoding
            for line in fobj:
                match = re.match(r'^\s*Host\s+(.*)$', line, re.I)
                if not match:
                    continue
                for host in match.group(1).split():
                    if not any(c in host for c in '*?!') and host not in hosts:
                        hosts.append(host)
    except (IOError, OSError):
        pass
    return hosts


def _setting(fm, name):
    if fm is None:
        return False
    try:
        return getattr(fm.settings, name)
    except (AttributeError, KeyError):
        return False


def discover(fm):
    """Remotes found in ~/.ssh/config and rclone's config, if enabled."""
    found = []
    if _setting(fm, 'remote_ssh_hosts'):
        if 'ssh' not in _DISCOVERED:
            _DISCOVERED['ssh'] = ['ssh://%s/' % host for host in ssh_config_hosts()]
        found += _DISCOVERED['ssh']
    if _setting(fm, 'remote_rclone_remotes'):
        if 'rclone' not in _DISCOVERED:
            from ranger.vfs.rclone import list_remotes  # pylint: disable=import-outside-toplevel
            _DISCOVERED['rclone'] = ['rclone://%s/' % name for name in list_remotes()]
        found += _DISCOVERED['rclone']
    return found


def forget_discovered():
    _DISCOVERED.clear()


def location_roots():
    """Paths shown in locations://, local root first."""
    roots = ['/']
    for _, url in vfs.remotes():
        root = vfs.location_root(url)
        if root not in roots:
            roots.append(root)
    for root in vfs.discovered_remotes():
        if root not in roots:
            roots.append(root)
    return roots


class LocationsBackend(Backend):
    name = 'locations'
    stat_ttl = 0

    def _stat(self, path, follow):
        return synthetic_stat(True)

    def _scandir(self, path):
        # Remote roots get a synthetic stat: listing locations:// must never
        # wait for a network connection.
        entries = []
        for root in location_roots():
            if root == '/':
                try:
                    stats = (os.stat('/'), os.lstat('/'))
                except OSError:
                    stats = None
            else:
                stats = (synthetic_stat(True), synthetic_stat(True))
            entries.append((root, stats))
        return synthetic_stat(True), entries
