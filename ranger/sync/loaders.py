# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""Running comparisons and syncs in the background, through ranger's loader.

Both can take long (a big tree on a slow remote), so the blocking work runs
in a thread (ranger.vfs.Job) and the loader only polls it.  The tasks show up
in the task view (``w``) like copy operations do; removing a running sync
there stops it after the item it is working on.
"""

from __future__ import (absolute_import, division, print_function)

import time

from ranger import vfs
from ranger.core.loader import Loadable
from ranger.core.shared import FileManagerAware
from ranger.sync import engine


def state_dir(fm):
    path = fm.datapath('sync')
    return path or engine.default_state_dir()


class SyncCompareLoader(Loadable, FileManagerAware):
    def __init__(self, job, view=None):
        self.job = job
        self.view = view
        Loadable.__init__(self, self.generate(), 'Comparing %s' % job.title)

    def generate(self):
        task = vfs.Job(engine.compare, self.job, state_dir(self.fm))
        while not task.wait(0.02):
            yield
        try:
            plan = task.result()
        except (engine.SyncError, OSError, IOError) as ex:
            self.fm.notify('Sync: %s' % ex, bad=True)
            if self.view is not None:
                self.view.comparing = False
            return
        self.fm.ui.open_syncview(plan)
        if not plan.pending() and not plan.unresolved():
            self.fm.notify('Sync: %s is in sync' % self.job.title)


class SyncRunLoader(Loadable, FileManagerAware):
    progressbar_supported = True

    def __init__(self, plan):
        self.plan = plan
        self.stop = False
        Loadable.__init__(self, self.generate(), 'Syncing %s' % plan.job.title)

    def get_description(self):
        if self.plan.current:
            return '%s: %s' % (self.description, self.plan.current)
        return self.description

    def destroy(self):
        self.stop = True

    def generate(self):
        plan = self.plan
        started = time.time()
        task = vfs.Job(engine.run, plan, state_dir(self.fm), lambda: self.stop)
        while not task.wait(0.02):
            done, total = plan.progress
            items = plan.pending()
            finished = sum(1 for item in items if item.status)
            if total:
                self.percent = 100.0 * done / total
            elif items:
                self.percent = 100.0 * finished / len(items)
            self.fm.ui.syncview.need_redraw = True
            yield
        try:
            task.result()
        except (engine.SyncError, OSError, IOError) as ex:
            self.fm.notify('Sync failed: %s' % ex, bad=True)
        self.percent = 100
        self.reload_directories()
        counts = engine.results(plan)
        text = ', '.join('%d %s' % (count, status) for status, count in sorted(counts.items()))
        bad = any(status != 'done' for status in counts)
        self.fm.notify('Sync %s after %ds: %s' % (
            'stopped' if plan.cancelled else 'finished', time.time() - started,
            text or 'nothing to do'), bad=bad)
        self.fm.ui.syncview.need_redraw = True

    def reload_directories(self):
        roots = [self.plan.job.left, self.plan.job.right]
        for path, directory in list(self.fm.directories.items()):
            if any(path == root or path.startswith(root.rstrip('/') + '/') for root in roots):
                if vfs.is_remote(path):
                    vfs.get_backend(path).invalidate()
                directory.request_reload()
        self.fm.thisdir.request_reload()


def start_compare(fm, job, view=None):
    fm.loader.add(SyncCompareLoader(job, view))


def start_run(fm, plan):
    if plan.running:
        return fm.notify('This sync is already running', bad=True)
    if plan.done:
        return fm.notify('Already synchronized. Press r to compare again', bad=True)
    if not plan.pending():
        return fm.notify('Nothing to do', bad=False)

    def go(answer='y'):
        if answer in ('y', 'Y'):
            fm.loader.add(SyncRunLoader(plan))

    warnings = plan.deletion_warnings()
    if warnings:
        fm.ui.console.ask('Sync: %s. Continue? (y/N)' % '; '.join(warnings), go,
                          ('n', 'N', 'y', 'Y'))
    else:
        go()
    return None
