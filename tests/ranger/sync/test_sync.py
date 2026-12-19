from __future__ import (absolute_import, division, print_function)

import os
import sys
import time

import pytest

from ranger import sync, vfs
from ranger.sync import engine
from ranger.sync.engine import COPY_LR, COPY_RL, DELETE_L, DELETE_R, NONE, SKIP
from ranger.vfs import agent


def write(path, text='x', mtime=None):
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    with open(path, 'w') as fobj:  # pylint: disable=unspecified-encoding
        fobj.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def read(path):
    with open(path) as fobj:  # pylint: disable=unspecified-encoding
        return fobj.read()


def tree(root):
    """{relative path: content or None for folders}, without .ranger-sync"""
    result = {}
    for dirpath, dirnames, filenames in os.walk(root):
        if '.ranger-sync' in dirnames:
            dirnames.remove('.ranger-sync')
        rel = os.path.relpath(dirpath, root)
        for name in dirnames:
            result[os.path.normpath(os.path.join(rel, name))] = None
        for name in filenames:
            result[os.path.normpath(os.path.join(rel, name))] = read(os.path.join(dirpath, name))
    return result


@pytest.fixture(name='dirs')
def fixture_dirs(tmp_path):
    left = str(tmp_path / 'left')
    right = str(tmp_path / 'right')
    state = str(tmp_path / 'state')
    os.makedirs(left)
    os.makedirs(right)
    return left, right, state


def sync_once(left, right, state, mode='two-way', **kw):
    job = sync.SyncJob(left, right, mode=mode, **kw)
    plan = engine.compare(job, state)
    engine.run(plan, state)
    return plan


def actions(plan):
    return dict((item.path, item.action) for item in plan.items if item.action != NONE)


def test_first_run_merges_without_deleting(dirs):
    left, right, state = dirs
    write(left + '/a.txt', 'A')
    write(left + '/sub/b.txt', 'B')
    write(right + '/c.txt', 'C')
    write(left + '/same.txt', 'S', mtime=1000)
    write(right + '/same.txt', 'S', mtime=1001)  # within the time tolerance
    write(left + '/both.txt', 'left', mtime=1000)
    write(right + '/both.txt', 'right!', mtime=2000)
    plan = sync_once(left, right, state)
    assert actions(plan) == {'a.txt': COPY_LR, 'sub': COPY_LR, 'sub/b.txt': COPY_LR,
                             'c.txt': COPY_RL, 'both.txt': SKIP}
    assert plan.by_path['both.txt'].conflict
    assert read(right + '/sub/b.txt') == 'B'
    assert read(left + '/c.txt') == 'C'
    assert read(right + '/both.txt') == 'right!'
    # modification times are kept
    assert abs(os.stat(right + '/a.txt').st_mtime - os.stat(left + '/a.txt').st_mtime) < 0.01


def test_two_way_propagates_changes_and_deletions(dirs):
    left, right, state = dirs
    write(left + '/keep.txt', 'k')
    write(left + '/edit.txt', 'old')
    write(left + '/gone.txt', 'g')
    write(left + '/folder/inside.txt', 'i')
    write(left + '/other.txt', 'o')
    sync_once(left, right, state)
    assert tree(left) == tree(right)

    later = time.time() + 10
    write(left + '/edit.txt', 'new content', mtime=later)
    os.remove(right + '/gone.txt')
    os.remove(right + '/folder/inside.txt')
    os.rmdir(right + '/folder')
    write(right + '/other.txt', 'changed on the right', mtime=later)
    write(right + '/fresh.txt', 'f')
    plan = engine.compare(sync.SyncJob(left, right), state)
    assert actions(plan) == {'edit.txt': COPY_LR, 'gone.txt': DELETE_L, 'folder': DELETE_L,
                             'folder/inside.txt': DELETE_L, 'other.txt': COPY_RL,
                             'fresh.txt': COPY_RL}
    assert plan.by_path['folder/inside.txt'].covered
    engine.run(plan, state)
    assert tree(left) == tree(right)
    assert read(right + '/edit.txt') == 'new content'
    assert read(left + '/other.txt') == 'changed on the right'
    assert not os.path.exists(left + '/gone.txt')
    # deleted and overwritten files went to the trash
    trash = os.path.join(left, '.ranger-sync', 'trash')
    (session,) = os.listdir(trash)
    assert sorted(os.listdir(os.path.join(trash, session))) == ['folder', 'gone.txt', 'other.txt']
    # and the next comparison has nothing to do
    assert engine.compare(sync.SyncJob(left, right), state).pending() == []


def test_conflict_and_policies(dirs):
    left, right, state = dirs
    write(left + '/f.txt', 'base', mtime=1000)
    sync_once(left, right, state)
    write(left + '/f.txt', 'left edit', mtime=3000)
    write(right + '/f.txt', 'right edit!', mtime=2000)
    plan = engine.compare(sync.SyncJob(left, right), state)
    assert actions(plan) == {'f.txt': SKIP}
    assert plan.unresolved()
    plan = engine.compare(sync.SyncJob(left, right, conflict='newer'), state)
    assert actions(plan) == {'f.txt': COPY_LR}
    plan = engine.compare(sync.SyncJob(left, right, conflict='right'), state)
    assert actions(plan) == {'f.txt': COPY_RL}


def test_deleted_on_one_side_changed_on_other_is_restored(dirs):
    left, right, state = dirs
    write(left + '/f.txt', 'base', mtime=1000)
    sync_once(left, right, state)
    os.remove(left + '/f.txt')
    write(right + '/f.txt', 'edited', mtime=5000)
    plan = sync_once(left, right, state)
    assert actions(plan) == {'f.txt': COPY_RL}
    assert read(left + '/f.txt') == 'edited'


def test_folder_deleted_but_holding_new_file_is_recreated(dirs):
    left, right, state = dirs
    write(left + '/d/old.txt', 'o')
    sync_once(left, right, state)
    os.remove(left + '/d/old.txt')
    os.rmdir(left + '/d')
    write(right + '/d/new.txt', 'n')
    plan = sync_once(left, right, state)
    assert actions(plan) == {'d': COPY_RL, 'd/old.txt': DELETE_R, 'd/new.txt': COPY_RL}
    assert tree(left) == tree(right) == {'d': None, 'd/new.txt': 'n'}


def test_mirror_and_update(dirs):
    left, right, state = dirs
    write(left + '/a.txt', 'a', mtime=1000)
    write(right + '/extra.txt', 'e')
    write(right + '/a.txt', 'newer on the right', mtime=5000)
    plan = engine.compare(sync.SyncJob(left, right, mode='update'), state)
    assert actions(plan) == {'a.txt': SKIP}
    plan = sync_once(left, right, state, mode='mirror')
    assert actions(plan) == {'a.txt': COPY_LR, 'extra.txt': DELETE_R}
    assert tree(right) == {'a.txt': 'a'}


def test_changed_after_compare_is_left_alone(dirs):
    left, right, state = dirs
    write(left + '/a.txt', 'a', mtime=1000)
    plan = engine.compare(sync.SyncJob(left, right), state)
    write(left + '/a.txt', 'edited meanwhile', mtime=2000)
    engine.run(plan, state)
    assert plan.by_path['a.txt'].status == 'changed'
    assert not os.path.exists(right + '/a.txt')
    # not recorded, so the next comparison sees it again
    assert actions(engine.compare(sync.SyncJob(left, right), state)) == {'a.txt': COPY_LR}


def test_vanished_folder_and_mass_deletion(dirs, tmp_path):
    left, right, state = dirs
    for number in range(10):
        write('%s/f%d' % (left, number))
    sync_once(left, right, state)
    os.rename(right, str(tmp_path / 'unmounted'))
    with pytest.raises(engine.SyncError):
        engine.compare(sync.SyncJob(left, right), state)
    os.makedirs(right)  # an empty mount point
    plan = engine.compare(sync.SyncJob(left, right), state)
    assert plan.deletion_warnings() == ['10 of 10 files on the left would be deleted']


def test_exclude_and_overlap(dirs):
    left, right, state = dirs
    write(left + '/a.txt')
    write(left + '/.git/config')
    write(left + '/build/out.o')
    write(left + '/src/x.pyc')
    plan = sync_once(left, right, state, exclude=('.git', '*.pyc', 'build'))
    assert sorted(actions(plan)) == ['a.txt', 'src']
    with pytest.raises(engine.SyncError):
        engine.compare(sync.SyncJob(left, left + '/src'), state)


def test_user_changes_folder_action(dirs):
    left, right, state = dirs
    write(left + '/d/a.txt')
    write(left + '/d/b.txt')
    plan = engine.compare(sync.SyncJob(left, right), state)
    plan.set_action(plan.by_path['d'], DELETE_L)
    assert actions(plan) == {'d': DELETE_L, 'd/a.txt': DELETE_L, 'd/b.txt': DELETE_L}
    assert plan.by_path['d/a.txt'].covered
    plan.reset_action(plan.by_path['d'])
    assert actions(plan) == {'d': COPY_LR, 'd/a.txt': COPY_LR, 'd/b.txt': COPY_LR}
    plan.set_action(plan.by_path['d/a.txt'], SKIP)
    engine.run(plan, state)
    assert tree(right) == {'d': None, 'd/b.txt': 'x'}


def test_job_registry():
    sync.add_job('photos', '~/Pictures', 'ssh://nas/photos', 'mirror')
    try:
        assert sync.get_job('photos') == ('mirror', '~/Pictures', 'ssh://nas/photos')
        with pytest.raises(ValueError):
            sync.add_job('bad', 'a', 'b', 'sideways')
    finally:
        assert sync.remove_job('photos')
    assert sync.get_job('photos') is None


# -- with a remote side ------------------------------------------------------

@pytest.fixture(name='remote')
def fixture_remote(monkeypatch):
    """ssh://test/... served by the agent running locally (no sshd needed)."""
    backend = agent.AgentBackend([sys.executable, '-c', agent.bootstrap_code()], label='test')
    # pylint: disable=protected-access
    monkeypatch.setitem(vfs._BACKENDS, ('ssh', 'test'), backend)
    yield 'ssh://test'
    backend.close()


def test_sync_with_remote(dirs, remote):
    left, right, state = dirs
    url = remote + right
    write(left + '/a.txt', 'A', mtime=1000)
    write(left + '/sub/b.txt', 'B' * 3000000)  # more than one chunk
    write(right + '/r.txt', 'R')
    plan = engine.compare(sync.SyncJob(left, url), state)
    assert actions(plan) == {'a.txt': COPY_LR, 'sub': COPY_LR, 'sub/b.txt': COPY_LR,
                             'r.txt': COPY_RL}
    engine.run(plan, state)
    assert all(item.status == 'done' for item in plan.pending())
    assert tree(left) == tree(right)
    assert os.stat(right + '/a.txt').st_mtime == 1000  # set through the agent

    os.remove(right + '/a.txt')
    write(left + '/sub/b.txt', 'changed', mtime=time.time() + 10)
    plan = sync_once(left, url, state)
    assert actions(plan) == {'a.txt': DELETE_L, 'sub/b.txt': COPY_LR}
    assert tree(left) == tree(right)
    assert engine.compare(sync.SyncJob(left, url), state).pending() == []
