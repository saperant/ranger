# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""Comparing two folders, planning what to do, and doing it.

compare(job) scans both sides and relates every path to the *state*: what
both sides looked like right after the previous successful run.  Each path
gets a change per side (new, modified, deleted, unchanged) and, from those
and the job's mode, an action.  Two-way decisions are a three-way merge:

    left        right       action
    ---------   ---------   -----------------------------------------
    modified    unchanged   copy left -> right
    unchanged   modified    copy right -> left
    deleted     unchanged   delete on the right
    deleted     modified    copy right -> left (a change beats a deletion)
    new         absent      copy left -> right
    modified    modified    conflict, unless both are equal again
    new         new         conflict, unless both are equal

Without state (the first run) nothing can look deleted, so nothing is
deleted: the two folders are merged, and differing files are conflicts.

run(plan) carries the plan out.  It is careful:

* every item is checked again right before it is changed, and left alone
  (status "changed") if it is no longer what was compared;
* files are written under a temporary name and renamed into place, and get
  the source's modification time;
* overwritten and deleted items are moved to ``.ranger-sync/trash/<time>/``
  inside that folder (unless the job says deletion=delete);
* a side whose folder vanished (an unmounted disk, say) stops the run, and
  the caller is told when a run would delete more than max_delete_percent of
  a side's files, so it can ask first;
* the state is saved even when items failed or the run was cancelled, with
  the old record kept for everything that was not done.

Everything here is independent of the user interface, so it is easy to test
and could be driven from a script as well.
"""

from __future__ import (absolute_import, division, print_function)

import errno
import fnmatch
import hashlib
import json
import os
import posixpath
import stat as statmod
import tempfile
import threading
import time

from ranger import vfs

FILE = 'f'
DIR = 'd'

META_DIR = '.ranger-sync'
TMP_SUFFIX = '.ranger-sync-tmp'
STATE_VERSION = 1

# Changes of one side since the last run
UNKNOWN = 'unknown'
NEW = 'new'
MODIFIED = 'modified'
DELETED = 'deleted'
UNCHANGED = 'unchanged'
ABSENT = 'absent'

# Actions
NONE = 'none'
COPY_LR = 'copy->'
COPY_RL = '<-copy'
DELETE_L = 'delete-left'
DELETE_R = 'delete-right'
SKIP = 'skip'

COPY_TO = {'left': COPY_RL, 'right': COPY_LR}
DELETE_ON = {'left': DELETE_L, 'right': DELETE_R}
OTHER = {'left': 'right', 'right': 'left'}

_RUNNING = set()
_RUNNING_LOCK = threading.Lock()


class SyncError(Exception):
    """Something that stops a whole comparison or run."""


class Entry(object):  # pylint: disable=too-few-public-methods
    """What a side holds at a path: a file (with size and time) or a folder."""
    __slots__ = ('kind', 'size', 'mtime')

    def __init__(self, kind, size=0, mtime=0.0):
        self.kind = kind
        self.size = size
        self.mtime = mtime

    @classmethod
    def from_stat(cls, st):
        if statmod.S_ISDIR(st.st_mode):
            return cls(DIR)
        return cls(FILE, int(st.st_size), float(st.st_mtime))

    def __repr__(self):
        if self.kind == DIR:
            return '<Entry dir>'
        return '<Entry file %d %.3f>' % (self.size, self.mtime)


def same(one, two, tolerance):
    """Do two entries hold the same thing (by size and modification time)?"""
    if one is None or two is None:
        return one is None and two is None
    if one.kind != two.kind:
        return False
    if one.kind == DIR:
        return True
    return one.size == two.size and abs(one.mtime - two.mtime) <= tolerance


class Item(object):  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """One path of the comparison and what is going to happen to it."""

    def __init__(self, path, left, right):
        self.path = path
        self.left = left
        self.right = right
        self.lchange = UNKNOWN
        self.rchange = UNKNOWN
        self.action = NONE
        self.default_action = NONE
        self.conflict = False
        self.reason = ''
        self.covered = False  # removed together with a deleted folder above it
        self.status = ''  # after the run: done, failed, changed, skipped
        self.error = ''

    def entry(self, side):
        return self.left if side == 'left' else self.right

    @property
    def is_dir(self):
        entry = self.left or self.right
        return entry is not None and entry.kind == DIR

    @property
    def kind_differs(self):
        return self.left is not None and self.right is not None \
            and self.left.kind != self.right.kind

    @property
    def depth(self):
        return self.path.count('/')

    @property
    def name(self):
        return posixpath.basename(self.path)

    @property
    def transfer_size(self):
        source = {COPY_LR: self.left, COPY_RL: self.right}.get(self.action)
        if source is None or source.kind != FILE:
            return 0
        return source.size

    def allowed_actions(self):
        actions = []
        if self.left is not None:
            actions.append(COPY_LR)
        if self.right is not None:
            actions.append(COPY_RL)
        if self.left is not None:
            actions.append(DELETE_L)
        if self.right is not None:
            actions.append(DELETE_R)
        actions.append(SKIP)
        return actions

    def __repr__(self):
        return '<Item %s %s>' % (self.path, self.action)


class Plan(object):  # pylint: disable=too-many-instance-attributes
    """The result of compare(): every item and what to do with it."""

    def __init__(self, job, items, state, state_found):
        self.job = job
        self.items = sorted(items, key=lambda item: item.path.split('/'))
        self.by_path = dict((item.path, item) for item in self.items)
        self.state = state  # path -> (left Entry, right Entry)
        self.state_found = state_found
        self.left_exists = True
        self.right_exists = True
        self.counts = {'left': 0, 'right': 0}  # files on each side
        self.warnings = []
        self.protected = set()  # unreadable folders: left alone, state kept
        self.done = False
        self.cancelled = False
        self.running = False
        self.progress = [0, 0]  # bytes copied, bytes to copy
        self.current = ''
        self.compared_at = time.time()

    def children(self, item):
        """Everything below a folder item (not only direct children)."""
        prefix = item.path + '/'
        return [other for other in self.items if other.path.startswith(prefix)]

    def pending(self):
        return [item for item in self.items
                if item.action not in (NONE, SKIP) and not item.covered]

    def unresolved(self):
        return [item for item in self.items if item.conflict and item.action == SKIP]

    def changed_items(self):
        """What the sync view shows by default: everything not already equal."""
        return [item for item in self.items
                if item.action != NONE or item.conflict or item.default_action != NONE]

    def summary(self):
        counts = {}
        for item in self.pending():
            counts[item.action] = counts.get(item.action, 0) + 1
        parts = []
        for action, label in ((COPY_LR, '%d ->'), (COPY_RL, '%d <-'),
                              (DELETE_L, '%d deleted left'),
                              (DELETE_R, '%d deleted right')):
            if counts.get(action):
                parts.append(label % counts[action])
        if self.unresolved():
            parts.append('%d conflict(s)' % len(self.unresolved()))
        nbytes = self.transfer_bytes()
        if nbytes:
            parts.append(format_size(nbytes))
        return ', '.join(parts) or 'nothing to do'

    def transfer_bytes(self):
        return sum(item.transfer_size for item in self.pending())

    def deletions(self, side):
        """Files that would be deleted on a side, folders' contents included."""
        action = DELETE_ON[side]
        count = 0
        for item in self.items:
            entry = item.entry(side)
            if entry is None or entry.kind != FILE:
                continue
            if item.action == action or (item.covered and self._covering(item) == action):
                count += 1
            elif item.action == COPY_TO[side] and item.kind_differs:
                count += 1
        return count

    def _covering(self, item):
        parts = item.path.split('/')
        for end in range(len(parts) - 1, 0, -1):
            parent = self.by_path.get('/'.join(parts[:end]))
            if parent is not None and not parent.covered:
                return parent.action
        return None

    def deletion_warnings(self):
        """Messages for sides that would lose more than max_delete_percent."""
        limit = self.job.max_delete_percent
        messages = []
        if limit <= 0:
            return messages
        for side in ('left', 'right'):
            count = self.deletions(side)
            total = self.counts[side]
            if count and total and 100.0 * count / total > limit:
                messages.append('%d of %d files on the %s would be deleted' % (count, total, side))
        return messages

    def set_action(self, item, action):
        """Change an item's action.  For a folder, its contents follow."""
        if action not in item.allowed_actions():
            return False
        item.action = action
        if item.is_dir and not item.kind_differs:
            for child in self.children(item):
                if action in child.allowed_actions():
                    child.action = action
                elif action in (COPY_LR, COPY_RL):
                    # nothing to copy from the other side: delete instead
                    side = 'left' if action == COPY_RL else 'right'
                    if child.entry(side) is not None and child.entry(OTHER[side]) is None:
                        child.action = DELETE_ON[side]
                    else:
                        child.action = SKIP
                else:
                    child.action = SKIP if child.action != NONE else NONE
        self.update_covered()
        return True

    def reset_action(self, item):
        item.action = item.default_action
        if item.is_dir:
            for child in self.children(item):
                child.action = child.default_action
        self.update_covered()

    def update_covered(self):
        """A folder deleted as a whole takes everything inside along."""
        for item in self.items:
            item.covered = False
        for item in self.items:
            if item.covered or not item.is_dir or item.action not in (DELETE_L, DELETE_R):
                continue
            side = 'left' if item.action == DELETE_L else 'right'
            children = self.children(item)
            if all(child.entry(side) is None or child.action == item.action
                   for child in children):
                for child in children:
                    child.covered = True


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

class Side(object):
    """One end of a job: a folder on some backend."""

    def __init__(self, url, name):
        self.url = url
        self.name = name
        self.remote = vfs.is_remote(url)
        self.backend = vfs.get_backend(url)
        self.root = vfs.remote_path(url) if self.remote else url
        self.is_rclone = vfs.split_url(url)[0] == 'rclone'

    def inner(self, rel):
        if not rel:
            return self.root
        return posixpath.join(self.root, rel) if self.remote else os.path.join(self.root, rel)

    def stat(self, rel):
        """A fresh look at a path (no cache): an Entry, or None if missing."""
        path = self.inner(rel)
        self.backend.invalidate(path)
        try:
            return Entry.from_stat(self.backend.stat(path, follow=False))
        except OSError as ex:
            if ex.errno in (errno.ENOENT, errno.ENOTDIR):
                return None
            raise

    def scan(self, exclude):
        """{relative path: Entry} of everything to synchronize, and problems."""
        try:
            stats, errors = self.backend.walk(self.root)
        except OSError as ex:
            if ex.errno in (errno.ENOENT, errno.ENOTDIR):
                return None, [], 0
            raise SyncError('Cannot read %s: %s' % (self.url, ex.strerror or ex))
        entries = {}
        skipped_links = 0
        for rel, st in stats.items():
            if os.sep != '/' and not self.remote:
                rel = rel.replace(os.sep, '/')
            if excluded(rel, exclude):
                continue
            if statmod.S_ISLNK(st.st_mode):
                skipped_links += 1
                continue
            if not (statmod.S_ISDIR(st.st_mode) or statmod.S_ISREG(st.st_mode)
                    or (self.is_rclone and st.st_mode == 0)):
                continue  # sockets, fifos, devices
            entries[rel] = Entry.from_stat(st)
        # A folder listed below an excluded one cannot be there; but a folder
        # we could not read must not look empty, or its contents would look
        # deleted.  Those are reported and left out of this run.
        bad = [rel for rel, _ in errors if not excluded(rel, exclude)]
        return entries, bad, skipped_links

    def mkdir(self, rel):
        path = self.inner(rel)
        try:
            self.backend.mkdir(path, parents=True)
        except OSError as ex:
            if ex.errno != errno.EEXIST:
                raise

    def move(self, src_rel, dst_rel):
        """Rename inside this side, creating the target's folder if needed."""
        src = self.inner(src_rel)
        dst = self.inner(dst_rel)
        parent = posixpath.dirname(dst_rel)
        if parent and self.stat(parent) is None:
            self.mkdir(parent)
        if self.remote:
            self.backend.rename(src, dst)
        else:
            # not os.renames, which removes the source's emptied folders
            os.rename(src, dst)
            self.backend.invalidate(src, dst)

    def remove(self, rel):
        self.backend.remove(self.inner(rel))

    def is_empty_dir(self, rel):
        _, entries = self.backend.scandir(self.inner(rel))
        return not entries


def excluded(rel, patterns):
    parts = rel.split('/')
    if parts[0] == META_DIR or parts[-1].endswith(TMP_SUFFIX):
        return True
    for pattern in patterns:
        if '/' in pattern:
            if fnmatch.fnmatch(rel, pattern.strip('/')) \
                    or any(fnmatch.fnmatch('/'.join(parts[:n]), pattern.strip('/'))
                           for n in range(1, len(parts))):
                return True
        elif any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def normalize_location(path, cwd=None):
    """An absolute, normalized form of a local path or URL."""
    if vfs.is_remote(path):
        return vfs.normpath(path)
    path = os.path.expanduser(path)
    if cwd is not None and not os.path.isabs(path):
        if vfs.is_remote(cwd):
            return vfs.normpath(vfs.join(cwd, path))
        path = os.path.join(cwd, path)
    return os.path.normpath(os.path.abspath(path))


def overlapping(one, two):
    """True if one folder contains the other (or they are the same)."""
    if vfs.prefix(one) != vfs.prefix(two):
        return False
    one_path = vfs.remote_path(one).rstrip('/') + '/'
    two_path = vfs.remote_path(two).rstrip('/') + '/'
    return one_path.startswith(two_path) or two_path.startswith(one_path)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def default_state_dir():
    base = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
    return os.path.join(base, 'ranger', 'sync')


def state_file(job, state_dir):
    key = job.left + '\0' + job.right
    if not isinstance(key, bytes):
        key = key.encode('utf-8', 'surrogateescape')
    return os.path.join(state_dir, hashlib.sha1(key).hexdigest()[:16] + '.json')


def load_state(job, state_dir):
    """{path: (left Entry, right Entry)} recorded by the last run, or None."""
    try:
        with open(state_file(job, state_dir)) as fobj:  # pylint: disable=unspecified-encoding
            data = json.load(fobj)
    except (IOError, OSError, ValueError):
        return None
    if data.get('version') != STATE_VERSION or data.get('left') != job.left \
            or data.get('right') != job.right:
        return None
    state = {}
    for path, (kind, lsize, lmtime, rsize, rmtime) in data.get('entries', {}).items():
        state[path] = (Entry(kind, lsize, lmtime), Entry(kind, rsize, rmtime))
    return state


def save_state(job, state_dir, state):
    if not os.path.isdir(state_dir):
        os.makedirs(state_dir)
    entries = {}
    for path, (left, right) in state.items():
        entries[path] = [left.kind, left.size, left.mtime, right.size, right.mtime]
    data = {'version': STATE_VERSION, 'left': job.left, 'right': job.right,
            'mode': job.mode, 'time': time.time(), 'entries': entries}
    target = state_file(job, state_dir)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix='.state-')
    with os.fdopen(fd, 'w') as fobj:
        json.dump(data, fobj)
    os.rename(tmp, target)


# ---------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------

def change(now, before, tolerance):
    if before is None:
        return ABSENT if now is None else NEW
    if now is None:
        return DELETED
    return UNCHANGED if same(now, before, tolerance) else MODIFIED


def compare(job, state_dir=None):
    # pylint: disable=too-many-locals,too-many-statements,too-many-branches
    """Scan both sides of a job and decide what to do.  Returns a Plan."""
    if state_dir is None:
        state_dir = default_state_dir()
    if overlapping(job.left, job.right):
        raise SyncError('The folders overlap: %s and %s' % (job.left, job.right))
    left_side = Side(job.left, 'left')
    right_side = Side(job.right, 'right')

    scans = {}

    def scan(side):
        try:
            scans[side.name] = side.scan(job.exclude)
        except (SyncError, OSError) as ex:
            scans[side.name] = ex

    threads = [threading.Thread(target=scan, args=(side,)) for side in (left_side, right_side)]
    for thread in threads:
        thread.daemon = True
        thread.start()
    for thread in threads:
        thread.join()
    for name in ('left', 'right'):
        if isinstance(scans[name], Exception):
            ex = scans[name]
            raise ex if isinstance(ex, SyncError) else SyncError(str(ex))

    left, left_bad, left_links = scans['left']
    right, right_bad, right_links = scans['right']
    state = load_state(job, state_dir)
    state_found = state is not None

    for name, entries in (('left', left), ('right', right)):
        if entries is None and state:
            raise SyncError('The %s folder %s is gone (unmounted?). Nothing was changed.'
                            % (name, job.left if name == 'left' else job.right))
    if left is None and job.mode != 'two-way':
        raise SyncError('The source folder %s does not exist' % job.left)

    plan_state = dict((path, pair) for path, pair in (state or {}).items()
                      if not excluded(path, job.exclude))
    items = []
    left = left or {}
    right = right or {}
    protected = set(left_bad) | set(right_bad)

    def is_protected(path):
        return any(path == bad or path.startswith(bad + '/') for bad in protected)

    for path in set(left) | set(right) | set(plan_state):
        if is_protected(path):
            continue
        litem = left.get(path)
        ritem = right.get(path)
        if litem is None and ritem is None:
            continue
        item = Item(path, litem, ritem)
        before = plan_state.get(path, (None, None))
        item.lchange = change(litem, before[0], job.time_tolerance)
        item.rchange = change(ritem, before[1], job.time_tolerance)
        decide(job, item)
        items.append(item)

    plan = Plan(job, items, plan_state, state_found)
    plan.left_exists = bool(scans['left'][0] is not None)
    plan.right_exists = bool(scans['right'][0] is not None)
    plan.protected = protected
    plan.counts = {'left': sum(1 for e in left.values() if e.kind == FILE),
                   'right': sum(1 for e in right.values() if e.kind == FILE)}
    fix_folders(plan)
    for item in plan.items:
        item.default_action = item.action
    plan.update_covered()

    for bad in sorted(protected):
        plan.warnings.append('Cannot read %s: left out of this run' % bad)
    if left_links or right_links:
        plan.warnings.append('Symbolic links are not synchronized (%d skipped)'
                             % (left_links + right_links))
    if not state_found and job.mode == 'two-way' and left and right:
        plan.warnings.append('First run: nothing is deleted, differing files are conflicts')
    return plan


def decide(job, item):  # pylint: disable=too-many-branches
    """Choose an item's action from its changes and the job's mode."""
    left, right = item.left, item.right
    tol = job.time_tolerance
    if job.mode in ('mirror', 'update'):
        if left is None:
            item.action = DELETE_R if job.mode == 'mirror' else NONE
            if job.mode == 'update':
                item.reason = 'only on the right'
        elif same(left, right, tol):
            item.action = NONE
        elif (job.mode == 'update' and right is not None and left.kind == FILE
              and right.kind == FILE and right.mtime > left.mtime + tol):
            item.action = SKIP
            item.reason = 'newer on the right'
        else:
            item.action = COPY_LR
        return

    lch, rch = item.lchange, item.rchange
    if left is not None and right is not None:
        if same(left, right, tol):
            item.action = NONE
        elif lch in (NEW, MODIFIED) and rch == UNCHANGED:
            item.action = COPY_LR
        elif rch in (NEW, MODIFIED) and lch == UNCHANGED:
            item.action = COPY_RL
        else:
            make_conflict(job, item)
    elif right is None:
        if rch == DELETED and lch == UNCHANGED:
            item.action = DELETE_L
        else:
            item.action = COPY_LR
            if rch == DELETED:
                item.reason = 'deleted on the right but changed on the left'
    else:
        if lch == DELETED and rch == UNCHANGED:
            item.action = DELETE_R
        else:
            item.action = COPY_RL
            if lch == DELETED:
                item.reason = 'deleted on the left but changed on the right'


def make_conflict(job, item):
    item.conflict = True
    left, right = item.left, item.right
    if item.kind_differs:
        item.reason = 'a file on one side, a folder on the other'
    elif item.lchange == NEW and item.rchange == NEW:
        item.reason = 'different files on both sides'
    else:
        item.reason = 'changed on both sides'
    policy = job.conflict
    if policy == 'left':
        item.action = COPY_LR
    elif policy == 'right':
        item.action = COPY_RL
    elif policy == 'newer' and not item.kind_differs and left.mtime != right.mtime:
        item.action = COPY_LR if left.mtime > right.mtime else COPY_RL
    else:
        item.action = SKIP


def fix_folders(plan):
    """Make folder actions agree with what happens inside them.

    A folder deleted on one side but still needed there (something inside
    it is copied there, or kept there) is created again or left alone.
    """
    for item in reversed(plan.items):  # deepest first
        if not item.is_dir or item.action not in (DELETE_L, DELETE_R):
            continue
        side = 'left' if item.action == DELETE_L else 'right'
        other = OTHER[side]
        children = plan.children(item)
        if any(child.action == COPY_TO[other] for child in children):
            item.action = COPY_TO[other]
            item.reason = 'deleted on the %s, but holds changed items' % other
        elif any(child.entry(side) is not None and child.action != item.action
                 for child in children):
            item.action = SKIP
            item.reason = 'holds items that are kept'
    for item in plan.items:  # a copied file needs its folder on the other side
        if item.action not in (COPY_LR, COPY_RL):
            continue
        target = 'right' if item.action == COPY_LR else 'left'
        parts = item.path.split('/')
        for end in range(1, len(parts)):
            parent = plan.by_path.get('/'.join(parts[:end]))
            if parent is not None and parent.entry(target) is None \
                    and parent.action in (SKIP, NONE, DELETE_ON[OTHER[target]]):
                parent.action = item.action


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def format_size(nbytes):
    for unit in ('B', 'K', 'M', 'G', 'T'):
        if nbytes < 1024 or unit == 'T':
            return ('%d %s' if unit == 'B' else '%.1f %s') % (nbytes, unit)
        nbytes /= 1024.0
    return str(nbytes)


class Runner(object):  # pylint: disable=too-many-instance-attributes
    """Carries out a plan.  Use run() below."""

    def __init__(self, plan, state_dir, cancelled):
        self.plan = plan
        self.job = plan.job
        self.state_dir = state_dir
        self.cancelled = cancelled
        self.sides = {'left': Side(self.job.left, 'left'),
                      'right': Side(self.job.right, 'right')}
        self.stamp = time.strftime('%Y%m%d-%H%M%S')
        self.state = dict(plan.state)

    # -- helpers ---------------------------------------------------------

    def check(self, item, side):
        """Is the side still what was compared?"""
        current = self.sides[side].stat(item.path)
        expected = item.entry(side)
        if expected is None:
            return current is None
        return current is not None and current.kind == expected.kind and (
            current.kind == DIR or (current.size == expected.size
                                    and abs(current.mtime - expected.mtime) < 1e-3))

    def discard(self, side, rel):
        """Trash or delete an item on a side."""
        target = self.sides[side]
        if self.job.deletion == 'trash':
            target.move(rel, posixpath.join(META_DIR, 'trash', self.stamp, rel))
        else:
            target.remove(rel)

    def copy_file(self, item, src, dst):
        source, target = self.sides[src], self.sides[dst]
        entry = item.entry(src)
        replace = item.entry(dst) is not None and (self.job.deletion == 'trash'
                                                   or item.kind_differs)
        parent = posixpath.dirname(item.path)
        if parent and target.stat(parent) is None:
            target.mkdir(parent)
        if target.is_rclone:
            # A rename is a full copy on many cloud storages: write in place.
            if replace:
                self.discard(dst, item.path)
            transfer(source, source.inner(item.path), target, target.inner(item.path),
                     entry.mtime)
        else:
            tmp_rel = posixpath.join(parent, '.' + item.name + TMP_SUFFIX)
            try:
                transfer(source, source.inner(item.path), target, target.inner(tmp_rel),
                         entry.mtime)
                try:
                    target.backend.set_mtime(target.inner(tmp_rel), entry.mtime)
                except OSError:
                    pass
                if replace:
                    self.discard(dst, item.path)
                target.move(tmp_rel, item.path)
            except BaseException:
                try:
                    if target.stat(tmp_rel) is not None:
                        target.remove(tmp_rel)
                except OSError:
                    pass
                raise
        result = target.stat(item.path)
        if result is not None and abs(result.mtime - entry.mtime) > 0.01:
            try:
                if target.backend.set_mtime(target.inner(item.path), entry.mtime):
                    result = target.stat(item.path)
            except OSError:
                pass
        return result

    def unchanged_below(self, item, side):
        """Is a folder's content on a side still what was compared?"""
        target = self.sides[side]
        stats, errors = target.backend.walk(target.inner(item.path))
        if errors:
            return False
        expected = dict((child.path, child.entry(side)) for child in self.plan.children(item)
                        if child.entry(side) is not None)
        found = {}
        for rel, st in stats.items():
            path = item.path + '/' + rel.replace(os.sep, '/')
            if excluded(path, self.job.exclude) or statmod.S_ISLNK(st.st_mode):
                return False  # would be deleted without having been shown
            found[path] = Entry.from_stat(st)
        if set(found) != set(expected):
            return False
        return all(same(entry, expected[path], 1e-3) for path, entry in found.items())

    def record(self, item, left, right):
        if left is None or right is None:
            self.state.pop(item.path, None)
        else:
            self.state[item.path] = (left, right)

    def forget_below(self, path):
        prefix = path + '/'
        for key in [key for key in self.state if key.startswith(prefix)]:
            del self.state[key]

    # -- the run ---------------------------------------------------------

    def run(self):
        plan = self.plan
        plan.running = True
        plan.progress = [0, plan.transfer_bytes()]
        try:
            for name, exists in (('left', plan.left_exists), ('right', plan.right_exists)):
                if not exists and any(i.action == COPY_TO[name] for i in plan.pending()):
                    self.sides[name].mkdir('')
            for item in plan.items:
                if item.action == NONE and not item.covered:
                    if item.left is not None and item.right is not None \
                            and same(item.left, item.right, self.job.time_tolerance):
                        self.record(item, item.left, item.right)
                    elif item.left is None or item.right is None:
                        if self.job.mode == 'two-way':
                            self.state.pop(item.path, None)
            # folders first (top down), then deletions (bottom up), then files
            pending = plan.pending()
            folders = [i for i in pending if i.action in (COPY_LR, COPY_RL) and i.is_dir
                       and not (i.kind_differs and (i.left if i.action == COPY_LR
                                                    else i.right).kind == FILE)]
            files = [i for i in pending if i.action in (COPY_LR, COPY_RL) and i not in folders]
            deletions = [i for i in pending if i.action in (DELETE_L, DELETE_R)]
            deletions.sort(key=lambda i: -i.depth)
            for group in (folders, deletions, files):
                for item in group:
                    if self.cancelled():
                        plan.cancelled = True
                        return
                    plan.current = item.path
                    self.do(item)
        finally:
            plan.current = ''
            plan.running = False
            plan.done = True
            save_state(self.job, self.state_dir, self.state)

    def do(self, item):  # pylint: disable=too-many-branches
        try:
            if item.action in (COPY_LR, COPY_RL):
                src, dst = ('left', 'right') if item.action == COPY_LR else ('right', 'left')
                if not (self.check(item, src) and self.check(item, dst)):
                    item.status = 'changed'
                    return
                if item.entry(src).kind == DIR:
                    if item.entry(dst) is not None:  # a file in the folder's way
                        self.discard(dst, item.path)
                    self.sides[dst].mkdir(item.path)
                    new = Entry(DIR)
                else:
                    new = self.copy_file(item, src, dst)
                    self.plan.progress[0] += item.entry(src).size
                if new is None:
                    raise OSError(errno.EIO, 'the copy vanished')
                if src == 'left':
                    self.record(item, item.left, new)
                else:
                    self.record(item, new, item.right)
            else:
                side = 'left' if item.action == DELETE_L else 'right'
                if not self.check(item, side) or not self.check(item, OTHER[side]):
                    item.status = 'changed'
                    return
                if item.is_dir and not self.covers_all(item):
                    if not self.sides[side].is_empty_dir(item.path):
                        item.status = 'skipped'
                        item.error = 'not empty'
                        return
                elif item.is_dir and not self.unchanged_below(item, side):
                    item.status = 'changed'
                    return
                self.discard(side, item.path)
                self.state.pop(item.path, None)
                if item.is_dir:
                    self.forget_below(item.path)
                    for child in self.plan.children(item):
                        if child.covered:
                            child.status = 'done'
            item.status = 'done'
        except (OSError, IOError) as ex:
            item.status = 'failed'
            item.error = getattr(ex, 'strerror', None) or str(ex)

    def covers_all(self, item):
        return all(child.covered for child in self.plan.children(item)
                   if child.entry('left' if item.action == DELETE_L else 'right') is not None)


def transfer(source, src_path, target, dst_path, mtime):
    """Copy one file between two sides, whatever their backends are."""
    if source.backend is target.backend:
        source.backend.copy(src_path, dst_path)
    elif not source.remote:
        target.backend.upload(src_path, dst_path)
    elif not target.remote:
        source.backend.download(src_path, dst_path)
    else:  # between two different remotes: through a temporary file
        fd, tmp = tempfile.mkstemp(prefix='ranger-sync-')
        os.close(fd)
        try:
            source.backend.download(src_path, tmp)
            os.utime(tmp, (mtime, mtime))
            target.backend.upload(tmp, dst_path)
        finally:
            os.remove(tmp)


def run(plan, state_dir=None, cancelled=lambda: False):
    """Carry out a plan (blocking).  Item results are in item.status."""
    if state_dir is None:
        state_dir = default_state_dir()
    key = state_file(plan.job, state_dir)
    with _RUNNING_LOCK:
        if key in _RUNNING:
            raise SyncError('This sync is already running')
        _RUNNING.add(key)
    try:
        Runner(plan, state_dir, cancelled).run()
    finally:
        with _RUNNING_LOCK:
            _RUNNING.discard(key)
    return plan


def results(plan):
    """{'done': n, 'failed': n, ...} after a run."""
    counts = {}
    for item in plan.pending():
        status = item.status or ('cancelled' if plan.cancelled else 'not done')
        counts[status] = counts.get(status, 0) + 1
    return counts
