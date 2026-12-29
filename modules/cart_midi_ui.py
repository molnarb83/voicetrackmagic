"""Settings tab for the cart player output and MIDI control (device + learn table)."""
from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication, QMessageBox, QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .midi_control import ACTIONS, describe, diagnostics

C_MUTED, C_ACCENT = "#64748B", "#2563EB"
LABEL_CSS = "font-size: 12px; font-weight: 600; color: %s;" % C_MUTED


class MidiSignals(QObject):
    """Marshals MIDI-thread callbacks to the GUI thread."""
    action = pyqtSignal(str)
    message = pyqtSignal(str)
    learned = pyqtSignal(str)


class CartMidiTab(QWidget):
    def __init__(self, recorder, midi, signals, parent=None):
        super().__init__(parent)
        self.recorder, self.midi, self.signals = recorder, midi, signals
        self.working = dict(midi.mapping)
        self._learn_action = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)

        cg = QGroupBox("Cart player")
        cf = QFormLayout(cg)
        cf.setSpacing(8)
        self.out_combo = QComboBox()
        self.out_combo.addItem("Same as the Output device setting", "")
        try:
            for d in recorder.get_output_devices():
                self.out_combo.addItem(d['name'], d['name'])
        except Exception as exc:
            print("cart settings: cannot list devices: %r" % (exc,))
        self.out_combo.setToolTip("Where YOU hear the carts. The recording gets them digitally, not from this output.")
        l = QLabel("Cart output:")
        l.setStyleSheet(LABEL_CSS)
        cf.addRow(l, self.out_combo)
        self.rec_cb = QCheckBox("Mix the carts into the recording")
        self.rec_cb.setChecked(True)
        cf.addRow("", self.rec_cb)
        hint = QLabel("Turn this off if the carts already reach the recording input another way "
                      "(for example a mixer that returns the cart output into the input you record).")
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size:11px;color:%s;" % C_MUTED)
        cf.addRow("", hint)
        lay.addWidget(cg)

        mg = QGroupBox("MIDI control")
        ml = QVBoxLayout(mg)
        ml.setSpacing(8)
        self.enable_cb = QCheckBox("Enable MIDI control")
        ml.addWidget(self.enable_cb)
        row = QHBoxLayout()
        lab = QLabel("MIDI input:")
        lab.setStyleSheet(LABEL_CSS)
        row.addWidget(lab)
        self.dev_combo = QComboBox()
        self.dev_combo.setMinimumWidth(240)
        self.dev_combo.currentIndexChanged.connect(self._device_changed)
        row.addWidget(self.dev_combo, 1)
        self.refresh_btn = QPushButton("⟳")
        self.refresh_btn.setFixedWidth(32)
        self.refresh_btn.setToolTip("Rescan MIDI devices")
        self.refresh_btn.clicked.connect(self.refresh_devices)
        row.addWidget(self.refresh_btn)
        self.diag_btn = QPushButton("Diagnose…")
        self.diag_btn.setToolTip("Show what Windows and the MIDI library report (copied to the clipboard)")
        self.diag_btn.clicked.connect(self.show_diagnostics)
        row.addWidget(self.diag_btn)
        ml.addLayout(row)
        self.status_lbl = QLabel("")
        self.status_lbl.setWordWrap(True)
        ml.addWidget(self.status_lbl)
        self.last_lbl = QLabel("Last MIDI message:  –")
        self.last_lbl.setStyleSheet("font-size:12px;color:%s;" % C_MUTED)
        ml.addWidget(self.last_lbl)

        self.table = QTableWidget(len(ACTIONS), 4)
        self.table.setHorizontalHeaderLabels(["Function", "Assigned MIDI message", "", ""])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.Fixed)
        hh.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(2, 150)
        self.table.setColumnWidth(3, 62)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setFixedHeight(self.table.horizontalHeader().height() + 34 * len(ACTIONS) + 8)
        self.learn_btns, self.clear_btns = {}, {}
        for r, (aid, label) in enumerate(ACTIONS):
            self.table.setItem(r, 0, QTableWidgetItem(label))
            self.table.setItem(r, 1, QTableWidgetItem(""))
            lb = QPushButton("Learn")
            lb.clicked.connect(lambda _=False, a=aid: self.start_learn(a))
            cb = QPushButton("Clear")
            cb.clicked.connect(lambda _=False, a=aid: self.clear(a))
            self.table.setCellWidget(r, 2, lb)
            self.table.setCellWidget(r, 3, cb)
            self.learn_btns[aid], self.clear_btns[aid] = lb, cb
        ml.addWidget(self.table)
        foot = QHBoxLayout()
        clr = QPushButton("Clear all")
        clr.clicked.connect(self.clear_all)
        foot.addWidget(clr)
        foot.addStretch()
        ml.addLayout(foot)
        tip = QLabel("How to teach it: press <b>Learn</b> on a function, then press the button / pad on your "
                     "device. One MIDI message triggers one function. While this window is open nothing is "
                     "triggered. The device must send MIDI (RODECaster Pro II / Duo: it is listed as <b>MIDI Function</b>; set the SMART pad "
                     "to a MIDI pad / custom MIDI message) and no other program (RØDE Central, OBS, a DAW) may hold the port.")
        tip.setWordWrap(True)
        tip.setStyleSheet("font-size:11px;color:%s;" % C_MUTED)
        ml.addWidget(tip)
        lay.addWidget(mg)
        lay.addStretch()

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._learn_timeout)
        signals.learned.connect(self._on_learned)
        signals.message.connect(self._on_message)
        self.refresh_devices()
        self._refresh_table()

    # ── devices ───────────────────────────────────────────────────────────────
    def refresh_devices(self):
        cur = self.dev_combo.currentData()
        self.dev_combo.blockSignals(True)
        self.dev_combo.clear()
        names = self.midi.list_inputs()
        if not names:
            self.dev_combo.addItem("(no MIDI input found)", "")
        for n in names:
            self.dev_combo.addItem(n, n)
        i = self.dev_combo.findData(cur) if cur else -1
        if i >= 0:
            self.dev_combo.setCurrentIndex(i)
        self.dev_combo.blockSignals(False)
        self._update_status()

    def _device_changed(self):
        self.midi.close()
        self._update_status()

    def _ensure_open(self):
        name = self.dev_combo.currentData()
        if not name:
            return False
        if self.midi.is_open and self.midi.port_name == name:
            return True
        return self.midi.open(name)

    def _update_status(self):
        if not self.midi.available:
            self.status_lbl.setText("⚠ %s" % (self.midi.error or "MIDI is not available"))
            self.status_lbl.setStyleSheet("font-size:12px;color:#DC2626;")
        elif not self.midi.list_inputs():
            self.status_lbl.setText("⚠ Windows reports no MIDI input at all. Check the USB cable / that the device is on, "
                                    "then press ⟳. (RODECaster Pro II / Duo appear as \"MIDI Function\", not by their name.)")
            self.status_lbl.setStyleSheet("font-size:12px;color:#DC2626;")
        elif self.midi.is_open:
            self.status_lbl.setText("● Listening on: %s" % self.midi.port_name)
            self.status_lbl.setStyleSheet("font-size:12px;color:#16A34A;")
        elif self.midi.error:
            self.status_lbl.setText("⚠ %s" % self.midi.error)
            self.status_lbl.setStyleSheet("font-size:12px;color:#DC2626;")
        else:
            self.status_lbl.setText("Not connected yet - it connects when you press Learn or save the settings.")
            self.status_lbl.setStyleSheet("font-size:12px;color:%s;" % C_MUTED)

    def show_diagnostics(self):
        text = diagnostics()
        QApplication.clipboard().setText(text)
        box = QMessageBox(self)
        box.setWindowTitle("MIDI diagnostics")
        box.setText("This report was copied to the clipboard - paste it into the chat.")
        box.setDetailedText(text)
        box.setInformativeText(text[:1500])
        box.exec_()

    # ── learn ─────────────────────────────────────────────────────────────────
    def start_learn(self, action):
        self.cancel_learn()
        if not self._ensure_open():
            self._update_status()
            return
        self._update_status()
        self._learn_action = action
        b = self.learn_btns[action]
        b.setText("Press a button…")
        b.setStyleSheet("background:#FDE68A;font-weight:700;")
        self.midi.learn(self.signals.learned.emit)
        self._timer.start(20000)

    def cancel_learn(self):
        self._timer.stop()
        self.midi.cancel_learn()
        if self._learn_action:
            b = self.learn_btns[self._learn_action]
            b.setText("Learn")
            b.setStyleSheet("")
            self._learn_action = None

    def _learn_timeout(self):
        self.cancel_learn()

    def _on_learned(self, key):
        action = self._learn_action
        if not action:
            return
        self.cancel_learn()
        for a in [a for a, k in self.working.items() if k == key and a != action]:
            del self.working[a]
        self.working[action] = key
        self._refresh_table()

    def _on_message(self, text):
        self.last_lbl.setText("Last MIDI message:  %s" % text)

    def clear(self, action):
        self.working.pop(action, None)
        self._refresh_table()

    def clear_all(self):
        self.cancel_learn()
        self.working.clear()
        self._refresh_table()

    def _refresh_table(self):
        for r, (aid, _) in enumerate(ACTIONS):
            k = self.working.get(aid)
            self.table.item(r, 1).setText(describe(k) if k else "–")
            self.clear_btns[aid].setEnabled(bool(k))

    # ── persistence ───────────────────────────────────────────────────────────
    @staticmethod
    def _select(combo, data):
        i = combo.findData(data)
        combo.setCurrentIndex(i if i >= 0 else 0)

    def load(self, s):
        self._select(self.out_combo, s.get('cart_output_name', ''))
        self.rec_cb.setChecked(bool(s.get('cart_to_recording', True)))
        self.enable_cb.setChecked(bool(s.get('midi_enabled', False)))
        name = s.get('midi_input_name', '')
        i = self.dev_combo.findData(name) if name else -1
        if i < 0 and name:                       # saved port not listed (index suffix changed / unplugged)
            from .midi_control import _base_name
            for j in range(self.dev_combo.count()):
                if _base_name(self.dev_combo.itemData(j)) == _base_name(name):
                    i = j
                    break
        self.dev_combo.blockSignals(True)
        if i >= 0:
            self.dev_combo.setCurrentIndex(i)
        self.dev_combo.blockSignals(False)
        self.working = dict(s.get('midi_map') or {})
        self._refresh_table()
        self._update_status()

    def collect(self, s):
        self.cancel_learn()
        s['cart_output_name'] = self.out_combo.currentData() or ''
        s['cart_to_recording'] = self.rec_cb.isChecked()
        s['midi_enabled'] = self.enable_cb.isChecked()
        s['midi_input_name'] = self.dev_combo.currentData() or ''
        s['midi_map'] = dict(self.working)
