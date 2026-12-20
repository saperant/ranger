# This file is part of ranger, the console file manager.
# License: GNU GPL version 3, see the file "AUTHORS" for details.

"""The sync view: review and change a sync plan, then run it.

It lists what a sync is going to do, one line per file or folder, with the
action in front.  The keys of the "syncview" context (see rc.conf, smap)
change the action of the item under the cursor; for a folder, the items
inside it follow.
"""

from __future__ import (absolute_import, division, print_function)

from ranger.ext.accumulator import Accumulator
from ranger.ext.widestring import WideString
from ranger.sync import engine

from . import Widget

ACTION_LABELS = {
    engine.NONE: '  =  ',
    engine.COPY_LR: ' --> ',
    engine.COPY_RL: ' <-- ',
    engine.DELETE_L: 'x    ',
    engine.DELETE_R: '    x',
    engine.SKIP: ' skip',
}

CHANGE_LABELS = {
    engine.NEW: 'new',
    engine.MODIFIED: 'changed',
    engine.DELETED: 'deleted',
    engine.UNCHANGED: '',
    engine.ABSENT: '',
    engine.UNKNOWN: '',
}

HELP = ('l/> copy right  h/< copy left  dh/dl delete  s skip  u undo  '
        'n/N conflict  a all  <CR> sync  r compare  q close')


class SyncView(Widget, Accumulator):  # pylint: disable=too-many-instance-attributes
    """Shows a ranger.sync.engine.Plan."""

    def __init__(self, win):
        Widget.__init__(self, win)
        Accumulator.__init__(self)
        self.plan = None
        self.show_all = False
        self.scroll_begin = 0
        self.comparing = False
        self._list = []
        self._list_key = None

    # -- data ------------------------------------------------------------

    def set_plan(self, plan):
        self.plan = plan
        self.comparing = False
        self.pointer = 0
        self.pointed_obj = None
        self.scroll_begin = 0
        self._list_key = None
        self.need_redraw = True

    def get_list(self):
        if self.plan is None:
            return []
        key = (id(self.plan), self.show_all)
        if key != self._list_key:
            self._list_key = key
            items = self.plan.items if self.show_all else self.plan.changed_items()
            self._list = list(items)
        return self._list

    def move(self, narg=None, **keywords):
        result = Accumulator.move(self, narg=narg, **keywords)
        self.need_redraw = True
        return result

    def get_height(self):  # pylint: disable=arguments-differ
        return max(1, self.hei - self._header_height() - 1)

    def current(self):
        lst = self.get_list()
        if not lst:
            return None
        self.pointer = max(0, min(self.pointer, len(lst) - 1))
        return lst[self.pointer]

    # -- commands (bound in rc.conf) ---------------------------------------

    def _editable(self):
        if self.plan is None:
            return False
        if self.plan.running or self.plan.done:
            self.fm.notify('The sync has run. Press r to compare again', bad=True)
            return False
        return True

    def set_action(self, action):
        item = self.current()
        if item is None or not self._editable():
            return
        action = {'right': engine.COPY_LR, 'left': engine.COPY_RL,
                  'delete-left': engine.DELETE_L, 'delete-right': engine.DELETE_R,
                  'skip': engine.SKIP}.get(action, action)
        if not self.plan.set_action(item, action):
            self.fm.notify('Not possible for %s' % item.path, bad=True)
            return
        self.need_redraw = True
        self.move(down=1)

    def reset_action(self):
        item = self.current()
        if item is None or not self._editable():
            return
        self.plan.reset_action(item)
        self.need_redraw = True
        self.move(down=1)

    def next_conflict(self, step=1):
        lst = self.get_list()
        if not lst:
            return
        for offset in range(1, len(lst) + 1):
            index = (self.pointer + step * offset) % len(lst)
            item = lst[index]
            if (item.conflict and item.action == engine.SKIP) or item.status == 'failed':
                self.pointer = index
                self.pointed_obj = item
                self.need_redraw = True
                return
        self.fm.notify('No conflicts left')

    def toggle_all(self):
        current = self.current()
        self.show_all = not self.show_all
        self._list_key = None
        if current is not None:
            self.move_to_obj(current)
        self.need_redraw = True

    def run(self):
        if self.plan is None:
            return
        from ranger.sync.loaders import start_run  # pylint: disable=import-outside-toplevel
        start_run(self.fm, self.plan)

    def refresh(self):
        if self.plan is None or self.plan.running:
            return
        from ranger.sync.loaders import start_compare  # pylint: disable=import-outside-toplevel
        self.comparing = True
        self.need_redraw = True
        start_compare(self.fm, self.plan.job, view=self)

    # -- drawing ---------------------------------------------------------

    def _status_line(self):
        plan = self.plan
        if self.comparing:
            return 'Comparing...', 'good'
        if plan.running:
            done, total = plan.progress
            items = plan.pending()
            finished = sum(1 for item in items if item.status)
            text = 'Syncing: %d/%d items' % (finished, len(items))
            if total:
                text += ', %s of %s' % (engine.format_size(done), engine.format_size(total))
            return text, 'good'
        if plan.done:
            counts = engine.results(plan)
            text = ', '.join('%d %s' % (count, status)
                             for status, count in sorted(counts.items()))
            return ('Stopped: ' if plan.cancelled else 'Finished: ') + (text or 'nothing to do'), \
                ('bad' if any(status != 'done' for status in counts) else 'good')
        return 'Plan: ' + plan.summary(), 'bad' if plan.unresolved() else None

    def _header_lines(self):
        plan = self.plan
        lines = [('Sync %s   [%s]' % (plan.job.title, plan.job.mode), 'title')]
        lines.append(self._status_line())
        warnings = [] if plan.done else plan.deletion_warnings() + plan.warnings
        for warning in warnings[:3]:
            lines.append(('! ' + warning, 'bad'))
        return lines

    def _header_height(self):
        if self.plan is None:
            return 1
        return len(self._header_lines())

    def draw(self):
        if not self.need_redraw and not (self.plan and self.plan.running):
            return
        self.win.erase()
        if self.hei <= 0:
            return
        base = ['in_taskview', 'in_syncview']
        if self.plan is None:
            self.addstr(0, 0, 'Sync View')
            self.color_at(0, 0, self.wid, tuple(base), 'title')
            self.color_reset()
            return
        header = self._header_lines()
        for y, (text, extra) in enumerate(header):
            if y >= self.hei:
                break
            self.addstr(y, 0, self._fit(text, self.wid))
            self.color_at(y, 0, self.wid, tuple(base + ([extra] if extra else [])))

        lst = self.get_list()
        top = len(header)
        rows = self.hei - top - 1
        self.pointer = max(0, min(self.pointer, len(lst) - 1)) if lst else 0
        if self.pointer < self.scroll_begin:
            self.scroll_begin = self.pointer
        elif rows > 0 and self.pointer >= self.scroll_begin + rows:
            self.scroll_begin = self.pointer - rows + 1
        if not lst and rows > 0:
            self.addstr(top, 0, 'Nothing to do: both sides are the same.'
                        if not self.show_all else 'Both folders are empty.')
            self.color_at(top, 0, self.wid, tuple(base + ['good']))
        for row in range(max(0, rows)):
            index = self.scroll_begin + row
            if index >= len(lst):
                break
            item = lst[index]
            self._draw_item(top + row, item, base, index == self.pointer)
        if self.hei > top:
            self.addstr(self.hei - 1, 0, self._fit(HELP, self.wid))
            self.color_at(self.hei - 1, 0, self.wid, tuple(base + ['text']))
        self.color_reset()
        self.need_redraw = bool(self.plan.running)

    @staticmethod
    def _fit(text, width):
        wide = WideString(text)
        if len(wide) > width:
            return str(wide[:max(0, width - 1)]) + '~'
        return text

    def _draw_item(self, y, item, base, selected):  # pylint: disable=too-many-locals
        label = ACTION_LABELS.get(item.action, item.action)
        if item.covered:
            label = ACTION_LABELS[item.action]
        flag = '!' if item.conflict else ' '
        name = item.path + ('/' if item.is_dir else '')
        if item.covered:
            name = '  ' + name
        details = []
        for side, entry, chg in (('L', item.left, item.lchange), ('R', item.right, item.rchange)):
            text = CHANGE_LABELS.get(chg, '')
            if entry is not None and entry.kind == engine.FILE:
                size = engine.format_size(entry.size)
                text = ('%s %s' % (text, size)).strip()
            elif entry is None and chg != engine.DELETED:
                text = 'missing'
            if text:
                details.append('%s: %s' % (side, text))
        info = '  '.join(details)
        if item.status:
            info = item.status + (': ' + item.error if item.error else '')
        elif item.reason:
            info = item.reason + '   ' + info
        left_part = '%s%s %s' % (flag, label, name)
        width = self.wid
        info = self._fit(info, max(0, width // 2))
        space = width - len(WideString(info)) - 1
        left_part = self._fit(left_part, max(1, space - 1))
        line = left_part + ' ' * max(1, space - len(WideString(left_part))) + info
        self.addstr(y, 0, self._fit(line, width))

        clr = list(base)
        if selected:
            clr.append('selected')
        self.color_at(y, 0, width, tuple(clr))
        tags = []
        if item.status in ('failed', 'changed'):
            tags.append('bad')
        elif item.status == 'done':
            tags.append('good')
        elif item.conflict and item.action == engine.SKIP:
            tags.append('vcsconflict')
        elif item.action in (engine.DELETE_L, engine.DELETE_R):
            tags.append('bad')
        elif item.action in (engine.COPY_LR, engine.COPY_RL):
            tags.append('good')
        if tags:
            self.color_at(y, 0, min(width, len(WideString(left_part))), tuple(clr + tags))

    def finalize(self):
        if self.plan is None:
            return
        y = self.y + self._header_height() + self.pointer - self.scroll_begin
        self.fm.ui.win.move(max(self.y, min(y, self.y + self.hei - 1)), self.x)

    def press(self, key):
        self.fm.ui.keymaps.use_keymap('syncview')
        self.fm.ui.press(key)
