# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""Synchronizing two folders, one way or both ways.

A sync *job* pairs two folders, called left and right.  Either one can be a
local path or any location of ranger.vfs (ssh://, rclone://), so a job can
keep a laptop folder in step with a server or a cloud drive.

Modes
-----
two-way   changes on either side are carried to the other.  Deletions too:
          the state recorded after the previous run tells "deleted on the
          left" apart from "new on the right".  Changed on both sides is a
          conflict for the user to decide.
mirror    the right becomes an exact copy of the left (extra files on the
          right are deleted).
update    like mirror, but nothing is deleted on the right, and files that
          are newer on the right are left alone.

A run is always compare first, then a *plan* the user can review and change
in the sync view, then the transfers.  See ranger.sync.engine for the rules.

Jobs are configured in rc.conf with ``sync_add``::

    sync_add photos ~/Pictures ssh://nas/srv/photos
    sync_add backup mirror ~/Documents rclone://drive/Documents
"""

from __future__ import (absolute_import, division, print_function)

MODES = ('two-way', 'mirror', 'update')
CONFLICT_POLICIES = ('ask', 'newer', 'left', 'right')
DELETION_POLICIES = ('trash', 'delete')


class SyncJob(object):  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """What to synchronize, and how.

    Options that are None are taken from ranger's settings when the job is
    compared (see ``from_settings``), so ``set sync_...`` in rc.conf applies
    to every job that does not override it.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self, left, right, mode='two-way', name=None, conflict='ask',
            deletion='trash', time_tolerance=2.0, max_delete_percent=50, exclude=()):
        if mode not in MODES:
            raise ValueError('Unknown sync mode: %s (use %s)' % (mode, ', '.join(MODES)))
        if conflict not in CONFLICT_POLICIES:
            raise ValueError('Unknown conflict policy: %s' % conflict)
        if deletion not in DELETION_POLICIES:
            raise ValueError('Unknown deletion policy: %s' % deletion)
        self.left = left
        self.right = right
        self.mode = mode
        self.name = name
        self.conflict = conflict
        self.deletion = deletion
        self.time_tolerance = float(time_tolerance)
        self.max_delete_percent = float(max_delete_percent)
        self.exclude = tuple(exclude)

    @property
    def title(self):
        arrow = '<->' if self.mode == 'two-way' else '->'
        label = '%s %s %s' % (self.left, arrow, self.right)
        return '%s: %s' % (self.name, label) if self.name else label

    @classmethod
    def from_settings(cls, settings, left, right, mode=None, name=None):
        def get(key, default):
            try:
                value = getattr(settings, key)
            except (AttributeError, KeyError):
                return default
            return default if value is None else value
        exclude = [pattern for pattern in
                   get('sync_exclude', '').replace(',', ' ').split() if pattern]
        return cls(left, right, mode=mode or get('sync_mode', 'two-way'), name=name,
                   conflict=get('sync_conflict', 'ask'),
                   deletion=get('sync_deletion', 'trash'),
                   time_tolerance=get('sync_time_tolerance', 2),
                   max_delete_percent=get('sync_max_delete_percent', 50),
                   exclude=exclude)


# name -> (mode or None, left, right), in the order they were added
_JOBS = []


def add_job(name, left, right, mode=None):
    if mode is not None and mode not in MODES:
        raise ValueError('Unknown sync mode: %s (use %s)' % (mode, ', '.join(MODES)))
    remove_job(name)
    _JOBS.append((name, (mode, left, right)))


def remove_job(name):
    found = any(n == name for n, _ in _JOBS)
    _JOBS[:] = [(n, j) for (n, j) in _JOBS if n != name]
    return found


def get_job(name):
    for job_name, job in _JOBS:
        if job_name == name:
            return job
    return None


def jobs():
    return list(_JOBS)
