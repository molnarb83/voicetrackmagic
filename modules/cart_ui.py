"""CART window: 4x4 pads (name, colour, file, length, countdown), drag & drop, click behaviour."""
import json
import os

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog,
    QLabel, QMenu, QMessageBox, QProgressBar, QPushButton, QSlider, QVBoxLayout, QWidget)

from .cart_engine import EXTS, PAD_COLORS, SLOTS

C_TEXT, C_MUTED, C_BORDER, C_BG = "#1E293B", "#64748B", "#E2E8F0", "#F0F2F5"
C_ON_AIR = "#DC2626"
FILE_FILTER = "Audio (*.wav *.mp3 *.flac);;All files (*.*)"


def fmt_time(sec):
    sec = max(0.0, sec)
    m, s = divmod(sec, 60.0)
    return "%d:%04.1f" % (int(m), s)


def text_on(color):
    c = QColor(color)
    lum = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
    return "#FFFFFF" if lum < 170 else "#0F172A"


class PadWidget(QFrame):
    clicked = pyqtSignal(int)
    stop_clicked = pyqtSignal(int)
    edit_requested = pyqtSignal(int, str)        # index, action
    files_dropped = pyqtSignal(int, list)

    def __init__(self, index, parent=None):
        super().__init__(parent)
        self.index = index
        self._key = None
        self._elide_src = ""
        self.setAcceptDrops(True)
        self.setMinimumSize(132, 104)
        self.setCursor(Qt.PointingHandCursor)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.num_lbl = QLabel(str(index + 1))
        self.name_lbl = QLabel("")
        self.name_lbl.setMinimumWidth(40)
        top.addWidget(self.num_lbl)
        top.addWidget(self.name_lbl, 1)
        self.menu_btn = QPushButton("⋯")
        self.menu_btn.setFixedSize(24, 20)
        self.menu_btn.setCursor(Qt.ArrowCursor)
        self.menu_btn.setToolTip("Rename, colour, file…")
        self.menu_btn.clicked.connect(lambda: self.show_menu(self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomLeft())))
        top.addWidget(self.menu_btn)
        lay.addLayout(top)
        self.time_lbl = QLabel("")
        self.time_lbl.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.time_lbl, 1)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setMaximum(1000)
        lay.addWidget(self.bar)
        bot = QHBoxLayout()
        bot.setSpacing(4)
        self.info_lbl = QLabel("")
        bot.addWidget(self.info_lbl, 1)
        self.stop_btn = QPushButton("■")
        self.stop_btn.setFixedSize(26, 20)
        self.stop_btn.setCursor(Qt.ArrowCursor)
        self.stop_btn.setToolTip("Stop this cart")
        self.stop_btn.clicked.connect(lambda: self.stop_clicked.emit(self.index))
        bot.addWidget(self.stop_btn)
        lay.addLayout(bot)
        self._pad_ref = None

    # ── interaction ───────────────────────────────────────────────────────────
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.index)
        elif e.button() == Qt.RightButton:
            self.show_menu(e.globalPos())

    def show_menu(self, pos):
        m = QMenu(self)
        pad = self._pad_ref
        has = bool(pad and pad.path)
        m.addAction("Choose file…").setData("file")
        a = m.addAction("Rename…")
        a.setData("rename")
        c = m.addAction("Colour…")
        c.setData("color")
        m.addSeparator()
        s = m.addAction("Stop")
        s.setData("stop")
        s.setEnabled(has)
        k = m.addAction("Stops other carts…" + ("  (%s)" % ", ".join(str(j + 1) for j in pad.stops) if pad and pad.stops else ""))
        k.setData("stops")
        x = m.addAction("Clear pad")
        x.setData("clear")
        x.setEnabled(has or bool(pad and pad.name))
        act = m.exec_(pos)
        if act:
            self.edit_requested.emit(self.index, act.data())

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls() and any(self._ok(u.toLocalFile()) for u in e.mimeData().urls()):
            e.acceptProposedAction()

    @staticmethod
    def _ok(path):
        return bool(path) and os.path.splitext(path)[1].lower() in EXTS

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if self._ok(u.toLocalFile())]
        if files:
            self.files_dropped.emit(self.index, files)
            e.acceptProposedAction()

    # ── drawing ───────────────────────────────────────────────────────────────
    def set_pad(self, pad):
        self._pad_ref = pad

    def refresh(self, st, pad, blink):
        """st: engine.status() row; pad: engine Pad."""
        state = st['state']
        playing = st['playing']
        low = playing and st['remaining'] <= 5.0
        key = (state, playing, low and blink, pad.color, pad.name, pad.path)
        if state == 'empty':
            self.time_lbl.setText("＋  drop file / click")
            self.info_lbl.setText("")
        elif state == 'loading':
            self.time_lbl.setText("loading…")
            self.info_lbl.setText("")
        elif state == 'error':
            self.time_lbl.setText("⚠ file problem")
            self.info_lbl.setText(st['error'][:28])
        elif playing:
            self.time_lbl.setText("-" + fmt_time(st['remaining']))
            self.info_lbl.setText("ON AIR  /  " + fmt_time(st['duration']))
        else:
            self.time_lbl.setText(fmt_time(st['duration']))
            self.info_lbl.setText("ready" + ("  ·  stops " + ",".join(str(j + 1) for j in pad.stops) if pad.stops else ""))
        self.bar.setVisible(state != 'empty')
        self.stop_btn.setVisible(state != 'empty')
        dur = st['duration'] or 1.0
        self.bar.setValue(int(1000 * st['pos'] / dur) if playing else 0)
        name = pad.name or (os.path.splitext(os.path.basename(pad.path))[0] if pad.path else "")
        if name != self._elide_src or key != self._key:
            self._elide_src = name
            fm = self.name_lbl.fontMetrics()
            self.name_lbl.setText(fm.elidedText(name, Qt.ElideRight, max(40, self.name_lbl.width() or 80)))
            self.name_lbl.setToolTip(pad.path or name)
        if key == self._key:
            return
        self._key = key
        col = pad.color
        if state == 'empty':
            css = ("PadWidget{background:#F8FAFC;border:2px dashed #CBD5E1;border-radius:10px;}"
                   "QLabel{color:#94A3B8;font-size:12px;background:transparent;}")
            btn_fg, btn_bg = "#94A3B8", "#E2E8F0"
        else:
            fg = text_on(col)
            if playing:
                border = "#FEF08A" if (low and blink) else "#FFFFFF"
                css = ("PadWidget{background:%s;border:4px solid %s;border-radius:10px;}" % (C_ON_AIR if not (low and blink) else "#7F1D1D", border))
                fg = "#FFFFFF"
            elif state == 'error':
                css = "PadWidget{background:#FEE2E2;border:2px solid #FCA5A5;border-radius:10px;}"
                fg = "#7F1D1D"
            else:
                css = "PadWidget{background:%s;border:2px solid %s;border-radius:10px;}" % (col, col)
            css += "QLabel{color:%s;background:transparent;}" % fg
            btn_fg, btn_bg = fg, "rgba(0,0,0,0.25)" if fg == "#FFFFFF" else "rgba(255,255,255,0.45)"
        self.setStyleSheet(
            css + "QPushButton{background:%s;color:%s;border:none;border-radius:4px;font-weight:700;}"
            "QProgressBar{background:rgba(0,0,0,0.25);border:none;border-radius:3px;}"
            "QProgressBar::chunk{background:#FFFFFF;border-radius:3px;}" % (btn_bg, btn_fg))
        self.num_lbl.setStyleSheet("font-weight:800;font-size:13px;")
        self.name_lbl.setStyleSheet("font-weight:700;font-size:13px;")
        self.time_lbl.setStyleSheet("font-weight:800;font-size:%dpx;" % (11 if state in ('empty', 'loading', 'error') else 24))
        self.info_lbl.setStyleSheet("font-size:10px;")


class StopsDialog(QDialog):
    """Pick the carts that are stopped when cart `index` starts (stop-chain)."""

    def __init__(self, index, current, pads, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cart %d stops…" % (index + 1))
        lay = QVBoxLayout(self)
        info = QLabel("When cart %d starts, these carts are stopped automatically:" % (index + 1))
        info.setWordWrap(True)
        lay.addWidget(info)
        grid = QGridLayout()
        self.boxes = {}
        for j in range(SLOTS):
            name = pads[j].name or (os.path.splitext(os.path.basename(pads[j].path))[0] if pads[j].path else "")
            cb = QCheckBox("%d  %s" % (j + 1, name[:18]))
            cb.setChecked(j in current)
            cb.setEnabled(j != index)
            grid.addWidget(cb, j // 4, j % 4)
            self.boxes[j] = cb
        lay.addLayout(grid)
        row = QHBoxLayout()
        none = QPushButton("None")
        none.clicked.connect(lambda: [b.setChecked(False) for b in self.boxes.values()])
        row.addWidget(none)
        row.addStretch()
        ok, cancel = QPushButton("OK"), QPushButton("Cancel")
        ok.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        row.addWidget(ok)
        row.addWidget(cancel)
        lay.addLayout(row)

    def selected(self):
        return [j for j, b in self.boxes.items() if b.isChecked() and b.isEnabled()]


class CartWindow(QDialog):
    """Non-modal tool window. The owner connects `changed` to persist settings."""
    changed = pyqtSignal()

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.setWindowTitle("CART player")
        self.setWindowFlags(Qt.Window | Qt.WindowCloseButtonHint | Qt.WindowMinimizeButtonHint)
        self.setStyleSheet("QDialog{background:%s;}" % C_BG)
        self.click_mode = "restart"
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        t = QLabel("CART")
        t.setStyleSheet("font-size:16px;font-weight:800;color:#2563EB;")
        head.addWidget(t)
        head.addStretch()
        lab = QLabel("Click on a playing cart:")
        lab.setStyleSheet("color:%s;font-size:11px;" % C_MUTED)
        head.addWidget(lab)
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Restart", "restart")
        self.mode_combo.addItem("Stop (toggle)", "toggle")
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        head.addWidget(self.mode_combo)
        vl = QLabel("Volume")
        vl.setStyleSheet("color:%s;font-size:11px;" % C_MUTED)
        head.addWidget(vl)
        self.vol = QSlider(Qt.Horizontal)
        self.vol.setRange(0, 150)
        self.vol.setValue(100)
        self.vol.setFixedWidth(110)
        self.vol.setToolTip("Cart level for speakers AND recording")
        self.vol.valueChanged.connect(self._vol_changed)
        head.addWidget(self.vol)
        self.vol_lbl = QLabel("100%")
        self.vol_lbl.setFixedWidth(38)
        head.addWidget(self.vol_lbl)
        stop_all = QPushButton("■ Stop all")
        stop_all.setStyleSheet("QPushButton{background:#475569;color:white;font-weight:700;border:none;"
                               "border-radius:6px;padding:5px 12px;}QPushButton:hover{background:#334155;}")
        stop_all.clicked.connect(self.stop_all)
        head.addWidget(stop_all)
        root.addLayout(head)

        # palette bar: named sets of 16 carts
        self.palettes = {'Default': []}
        self.palette = 'Default'
        pb = QHBoxLayout()
        pb.setSpacing(6)
        pl = QLabel("Palette:")
        pl.setStyleSheet("color:%s;font-size:11px;font-weight:700;" % C_MUTED)
        pb.addWidget(pl)
        self.pal_combo = QComboBox()
        self.pal_combo.setMinimumWidth(120)
        self.pal_combo.activated.connect(self._palette_picked)
        pb.addWidget(self.pal_combo, 1)
        for text, tip, fn in (("＋ New", "New empty palette", self.palette_new),
                              ("Save as…", "Copy the current palette under a new name", self.palette_save_as),
                              ("Rename…", "Rename this palette", self.palette_rename),
                              ("Delete", "Delete this palette", self.palette_delete),
                              ("Import…", "Load a palette file", self.palette_import),
                              ("Export…", "Save this palette to a file (to share or back up)", self.palette_export)):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setStyleSheet("QPushButton{background:#E2E8F0;color:#1E293B;font-weight:600;border:none;"
                            "border-radius:6px;padding:3px 8px;font-size:11px;min-height:18px;}QPushButton:hover{background:#CBD5E1;}")
            b.setSizePolicy(b.sizePolicy().horizontalPolicy(), b.sizePolicy().verticalPolicy())
            b.setMinimumWidth(b.fontMetrics().horizontalAdvance(text) + 22)
            b.clicked.connect(lambda _=False, f=fn: f())
            pb.addWidget(b)
        root.addLayout(pb)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.pads = []
        for i in range(SLOTS):
            w = PadWidget(i)
            w.set_pad(engine.pads[i])
            w.clicked.connect(self.pad_clicked)
            w.stop_clicked.connect(self.stop_pad)
            w.edit_requested.connect(self._edit)
            w.files_dropped.connect(self._dropped)
            grid.addWidget(w, i // 4, i % 4)
            self.pads.append(w)
        root.addLayout(grid, 1)

        self.hint = QLabel("Click an empty pad or drop wav / mp3 / flac files on it.  Right-click or ⋯ = rename, colour, file.")
        self.hint.setStyleSheet("color:%s;font-size:11px;" % C_MUTED)
        root.addWidget(self.hint)

        self._blink = False
        self._tick_n = 0
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.refresh)
        self.resize(720, 560)
        self.setMinimumSize(680, 500)

    # ── show / hide ───────────────────────────────────────────────────────────
    def showEvent(self, e):
        super().showEvent(e)
        self._timer.start()
        self.refresh()

    def hideEvent(self, e):
        super().hideEvent(e)
        self._timer.stop()

    def refresh(self):
        self._tick_n += 1
        if self._tick_n % 4 == 0:
            self._blink = not self._blink
        rows = self.engine.status()
        for w, st, pad in zip(self.pads, rows, self.engine.pads):
            w.refresh(st, pad, self._blink)

    # ── actions ───────────────────────────────────────────────────────────────
    def pad_clicked(self, i):
        pad = self.engine.pads[i]
        if pad.state == 'empty':
            self.choose_file(i)
        elif pad.state == 'error':
            self.choose_file(i)
        else:
            self.trigger(i)

    def trigger(self, i):
        """Used by clicks and by MIDI: applies the click-mode setting."""
        pad = self.engine.pads[i]
        if pad.state != 'ready':
            return False
        return self.engine.trigger(i, restart=(self.click_mode == "restart"))

    def stop_pad(self, i):
        self.engine.stop(i)

    def stop_all(self):
        self.engine.stop_all()

    def choose_file(self, i):
        start = os.path.dirname(self.engine.pads[i].path) if self.engine.pads[i].path else ""
        path, _ = QFileDialog.getOpenFileName(self, "Cart %d – choose audio file" % (i + 1), start, FILE_FILTER)
        if path:
            self.load_file(i, path)

    def load_file(self, i, path):
        pad = self.engine.pads[i]
        auto = os.path.splitext(os.path.basename(pad.path))[0] if pad.path else ""
        # keep a name the user typed; follow the file name while it is the automatic one
        name = pad.name if (pad.name and pad.name != auto) else os.path.splitext(os.path.basename(path))[0]
        self.engine.set_pad(i, path, name=name)
        self.changed.emit()

    def _dropped(self, i, files):
        """Several files: fill this pad, then the following empty pads."""
        target = i
        for n, f in enumerate(files):
            if n:
                target += 1
                while target < SLOTS and self.engine.pads[target].state != 'empty':
                    target += 1
            if target >= SLOTS:
                break
            self.load_file(target, f)

    def _edit(self, i, action):
        pad = self.engine.pads[i]
        if action == "file":
            self.choose_file(i)
        elif action == "rename":
            text, ok = QInputDialog.getText(self, "Rename cart %d" % (i + 1), "Name:", text=pad.name)
            if ok:
                pad.name = text.strip()
                self.changed.emit()
        elif action == "color":
            col = QColorDialog.getColor(QColor(pad.color), self, "Cart %d colour" % (i + 1))
            if col.isValid():
                pad.color = col.name()
                self.changed.emit()
        elif action == "stops":
            dlg = StopsDialog(i, pad.stops, self.engine.pads, self)
            if dlg.exec_():
                pad.stops = dlg.selected()
                self.changed.emit()
        elif action == "stop":
            self.engine.stop(i)
        elif action == "clear":
            self.engine.clear_pad(i)
            self.changed.emit()

    def _mode_changed(self):
        self.click_mode = self.mode_combo.currentData()
        self.changed.emit()

    def _vol_changed(self, v):
        self.engine.set_volume(v / 100.0)
        self.vol_lbl.setText("%d%%" % v)
        self.changed.emit()

    # ── palettes ──────────────────────────────────────────────────────────────
    def _current_pads(self):
        return [{'name': p.name, 'color': p.color, 'path': p.path, 'stops': list(p.stops)} for p in self.engine.pads]

    def _store_current(self):
        self.palettes[self.palette] = self._current_pads()

    def _apply_pads(self, entries):
        """Load a palette into the 16 pads (stops everything that is playing)."""
        self.engine.stop_all(immediate=True)
        for i in range(SLOTS):
            e = entries[i] if i < len(entries) else {}
            pad = self.engine.pads[i]
            stops = [int(j) for j in (e.get('stops') or []) if isinstance(j, int) and 0 <= j < SLOTS and j != i]
            if e.get('path'):
                self.engine.set_pad(i, e['path'], name=e.get('name', '') or '',
                                    color=e.get('color') or PAD_COLORS[i % len(PAD_COLORS)])
            else:
                self.engine.clear_pad(i)
                pad.name = e.get('name', '') or ''
                pad.color = e.get('color') or PAD_COLORS[i % len(PAD_COLORS)]
            pad.stops = stops

    def _fill_pal_combo(self):
        self.pal_combo.blockSignals(True)
        self.pal_combo.clear()
        for n in self.palettes:
            self.pal_combo.addItem(n, n)
        self.pal_combo.setCurrentIndex(max(0, self.pal_combo.findData(self.palette)))
        self.pal_combo.blockSignals(False)

    def switch_palette(self, name, emit=True):
        if name not in self.palettes:
            return False
        if name != self.palette:
            self._store_current()
            self.palette = name
            self._apply_pads(self.palettes[name])
        self._fill_pal_combo()
        if emit:
            self.changed.emit()
        return True

    def _palette_picked(self, idx):
        self.switch_palette(self.pal_combo.itemData(idx))

    def step_palette(self, delta):
        """Next / previous palette (MIDI)."""
        names = list(self.palettes)
        if len(names) > 1:
            self.switch_palette(names[(names.index(self.palette) + delta) % len(names)])

    def _unique(self, name):
        name = name.strip() or "Palette"
        base, n = name, 2
        while name in self.palettes:
            name = "%s (%d)" % (base, n)
            n += 1
        return name

    def _ask_name(self, title, default=""):
        text, ok = QInputDialog.getText(self, title, "Palette name:", text=default)
        return text.strip() if ok and text.strip() else None

    def _confirm(self, text):
        return QMessageBox.question(self, "CART", text, QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes

    def palette_new(self):
        name = self._ask_name("New palette")
        if not name:
            return
        self._store_current()
        name = self._unique(name)
        self.palettes[name] = []
        self.palette = name
        self._apply_pads([])
        self._fill_pal_combo()
        self.changed.emit()

    def palette_save_as(self):
        name = self._ask_name("Save palette as", self.palette + " copy")
        if not name:
            return
        self._store_current()
        name = self._unique(name)
        self.palettes[name] = [dict(e) for e in self.palettes[self.palette]]
        self.palette = name                    # same pads stay loaded, now belonging to the copy
        self._fill_pal_combo()
        self.changed.emit()

    def palette_rename(self):
        name = self._ask_name("Rename palette", self.palette)
        if not name or name == self.palette:
            return
        self._store_current()
        name = self._unique(name)
        self.palettes = {(name if k == self.palette else k): v for k, v in self.palettes.items()}
        self.palette = name
        self._fill_pal_combo()
        self.changed.emit()

    def palette_delete(self):
        if len(self.palettes) < 2:
            QMessageBox.information(self, "CART", "The last palette cannot be deleted.")
            return
        if not self._confirm("Delete palette '%s'?" % self.palette):
            return
        names = list(self.palettes)
        i = names.index(self.palette)
        del self.palettes[self.palette]
        names.remove(self.palette)
        self.palette = names[min(i, len(names) - 1)]
        self._apply_pads(self.palettes[self.palette])
        self._fill_pal_combo()
        self.changed.emit()

    def palette_export(self, path=None):
        if not path:
            path, _ = QFileDialog.getSaveFileName(self, "Export palette", self.palette + ".cartpalette",
                                                  "Cart palette (*.cartpalette *.json)")
        if not path:
            return False
        self._store_current()
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump({'format': 'voicetrack-cart-palette', 'name': self.palette,
                           'pads': self.palettes[self.palette]}, f, indent=1, ensure_ascii=False)
        except Exception as e:
            QMessageBox.warning(self, "CART", "Cannot save the file:\n%s" % e)
            return False
        return True

    def palette_import(self, paths=None):
        if not paths:
            paths, _ = QFileDialog.getOpenFileNames(self, "Import palette", "",
                                                    "Cart palette (*.cartpalette *.json)")
        last = None
        for path in paths or []:
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                pads = d['pads']
                if not isinstance(pads, list):
                    raise ValueError("no pad list")
                name = self._unique(str(d.get('name') or os.path.splitext(os.path.basename(path))[0]))
                self.palettes[name] = [{'name': str(p.get('name', '')), 'color': p.get('color') or '',
                                        'path': str(p.get('path', '')),
                                        'stops': [j for j in (p.get('stops') or []) if isinstance(j, int)]}
                                       for p in pads[:SLOTS] if isinstance(p, dict)]
                last = name
            except Exception as e:
                QMessageBox.warning(self, "CART", "Not a valid palette file:\n%s\n(%s)" % (path, e))
        if last:
            self.switch_palette(last)
        return last

    # ── persistence ───────────────────────────────────────────────────────────
    def load_state(self, s):
        for blocker in (self.mode_combo, self.vol):
            blocker.blockSignals(True)
        mode = s.get('cart_click_mode', 'restart')
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(mode)))
        self.click_mode = self.mode_combo.currentData()
        vol = int(s.get('cart_volume', 100))
        self.vol.setValue(vol)
        self.vol_lbl.setText("%d%%" % vol)
        self.engine.set_volume(vol / 100.0)
        for blocker in (self.mode_combo, self.vol):
            blocker.blockSignals(False)
        pals = s.get('cart_palettes') or {}
        if not pals:                                   # older version: a single set of pads
            pals = {'Default': s.get('cart_pads') or []}
        self.palettes = {str(k): list(v) for k, v in pals.items()}
        self.palette = s.get('cart_palette') if s.get('cart_palette') in self.palettes else next(iter(self.palettes))
        self._apply_pads(self.palettes[self.palette])
        self._fill_pal_combo()
        self.refresh()

    def collect(self, s):
        self._store_current()
        s['cart_palettes'] = {k: list(v) for k, v in self.palettes.items()}
        s['cart_palette'] = self.palette
        s['cart_click_mode'] = self.click_mode
        s['cart_volume'] = self.vol.value()
