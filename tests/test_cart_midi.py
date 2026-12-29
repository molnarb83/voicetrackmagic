"""Cart player engine, MIDI learn/control and the integration into the main window + recorder."""
import os
import sys
import time
import wave

import numpy as np
import pytest

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import fake_sd                                                    # noqa: E402
fake_sd.install()

from PyQt5.QtWidgets import QApplication                          # noqa: E402
from modules.cart_engine import CartEngine, resample_sinc         # noqa: E402
from modules.midi_control import MidiController, parse_message, describe   # noqa: E402

_app = QApplication.instance() or QApplication([])


def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        _app.processEvents()
        time.sleep(0.01)


def pump_until(cond, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        _app.processEvents()
        v = cond()
        if v:
            return v
        time.sleep(0.01)
    return None


def write_wav(path, freq, sec, sr, ch=1, amp=0.5):
    t = np.arange(int(sr * sec)) / float(sr)
    x = (amp * np.sin(2 * np.pi * freq * t) * 32767).astype(np.int16)
    if ch == 2:
        x = np.repeat(x[:, None], 2, axis=1)
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(x.tobytes())
    return str(path)


def rel(sig, sr, f):
    sp = np.abs(np.fft.rfft(sig * np.hanning(len(sig))))
    fr = np.fft.rfftfreq(len(sig), 1.0 / sr)
    return sp[np.argmin(abs(fr - f))] / max(sp.max(), 1e-9)


# ─── engine ───────────────────────────────────────────────────────────────────
@pytest.fixture()
def eng():
    e = CartEngine(use_devices=False)
    e.out_rate = 48000
    yield e
    e.close()


def test_resampler_keeps_frequency_and_length():
    x = (0.5 * np.sin(2 * np.pi * 1000 * np.arange(44100) / 44100.0)).astype(np.float32)[:, None]
    y = resample_sinc(x, 44100, 48000)
    assert abs(len(y) - 48000) <= 1
    assert rel(y[:, 0][2000:30000], 48000, 1000) > 0.99
    z = resample_sinc(np.repeat(x, 1, axis=1), 44100, 22050)
    assert abs(len(z) - 22050) <= 1


def test_load_play_countdown_and_end(eng, tmp_path):
    eng.set_record_rate(44100)
    eng.set_pad(0, write_wav(tmp_path / 'a.wav', 440, 2.0, 44100), wait=True)
    assert eng.pads[0].state == 'ready' and abs(eng.pads[0].duration - 2.0) < 0.01
    st = eng.status()[0]
    assert not st['playing'] and abs(st['remaining'] - 2.0) < 0.01
    assert eng.trigger(0)
    eng.render_out(24000)                       # 0.5 s
    st = eng.status()[0]
    assert st['playing'] and abs(st['remaining'] - 1.5) < 0.02
    for _ in range(5):
        eng.render_out(48000)
    assert not eng.any_playing() and not eng.status()[0]['playing']


def test_several_carts_at_once_and_restart_toggle(eng, tmp_path):
    eng.set_pad(0, write_wav(tmp_path / 'a.wav', 440, 3.0, 48000), wait=True)
    eng.set_pad(1, write_wav(tmp_path / 'b.wav', 1000, 3.0, 22050, ch=2), wait=True)
    eng.trigger(0)
    eng.trigger(1)
    x = eng.render_out(48000)[:, 0]
    assert rel(x, 48000, 440) > 0.5 and rel(x, 48000, 1000) > 0.5, 'both carts audible together'
    eng.render_out(48000)
    assert eng.status()[0]['pos'] > 1.9
    eng.trigger(0, restart=True)                  # click on a playing pad: restart
    eng.render_out(480)
    assert eng.status()[0]['pos'] < 0.05
    eng.trigger(0, restart=False)                 # toggle mode: stop
    eng.render_out(4800)
    assert not eng.is_playing(0) and eng.is_playing(1)


def test_stop_is_click_free_fade(eng, tmp_path):
    eng.set_pad(0, write_wav(tmp_path / 'a.wav', 300, 3.0, 48000, amp=0.8), wait=True)
    eng.trigger(0)
    eng.render_out(4800)
    eng.stop(0)
    blk = eng.render_out(960)[:, 0]
    assert abs(blk[0]) < 0.9 and np.abs(blk[500:]).max() == 0.0
    assert np.abs(np.diff(blk[:384])).max() < 0.05          # no step discontinuity


def test_recorder_copy_only_while_recording_and_rate(eng, tmp_path):
    eng.set_record_rate(44100)
    eng.set_pad(0, write_wav(tmp_path / 'a.wav', 440, 4.0, 48000), wait=True)
    eng.trigger(0)
    assert eng.cart_mix(4410, 44100) is None                  # not recording: nothing
    eng.recording_started()
    m = eng.cart_mix(8820, 44100)                             # playing cart continues into the recording
    assert m.shape == (8820, 2) and rel(m[:, 0], 44100, 440) > 0.99
    eng.trigger(0)                                            # retrigger while recording -> both restart
    eng.render_out(100)
    eng.recording_stopped()
    assert eng.cart_mix(100, 44100) is None
    eng.to_recording = False
    eng.recording_started()
    eng.trigger(0)
    assert eng.cart_mix(100, 44100) is None


def test_bad_and_missing_files(eng, tmp_path):
    eng.set_pad(2, str(tmp_path / 'nope.wav'), wait=True)
    assert eng.pads[2].state == 'error'
    bad = tmp_path / 'bad.wav'
    bad.write_bytes(b'not audio at all')
    eng.set_pad(3, str(bad), wait=True)
    assert eng.pads[3].state == 'error'
    assert not eng.trigger(2)


# ─── MIDI ─────────────────────────────────────────────────────────────────────
class FakeMidi:
    def __init__(self, ports=('RODECaster Pro II MIDI 1',)):
        self.ports, self.cb, self.opened = list(ports), None, None

    def list_inputs(self):
        return list(self.ports)

    def open(self, name, cb):
        if name not in self.ports:
            raise IOError('MIDI input not found: %s' % name)
        self.cb, self.opened = cb, name

    def close(self):
        self.cb = self.opened = None

    def send(self, *msg):
        self.cb(bytes(msg))


def test_parse_messages():
    assert parse_message(bytes([0x90, 36, 100]))[0] == 'note:1:36'
    assert parse_message(bytes([0x99, 38, 1]))[0] == 'note:10:38'
    assert parse_message(bytes([0x90, 36, 0])) is None            # note-on vel 0 = release
    assert parse_message(bytes([0x80, 36, 64])) is None
    cc = {}
    assert parse_message(bytes([0xB0, 20, 127]), cc)[0] == 'cc:1:20'
    assert parse_message(bytes([0xB0, 20, 127]), cc) is None      # held / repeated: no retrigger
    assert parse_message(bytes([0xB0, 20, 0]), cc) is None        # release
    assert parse_message(bytes([0xB0, 20, 127]), cc)[0] == 'cc:1:20'
    assert parse_message(bytes([0xC0, 5]))[0] == 'pc:1:5'
    assert parse_message(bytes([0xE0, 0, 64])) is None            # pitch bend ignored
    assert describe('note:2:40') == 'Note 40  (ch 2)'


def test_learn_assign_trigger_and_suspend():
    be = FakeMidi()
    got, seen = [], []
    c = MidiController(be, on_action=got.append, on_message=seen.append)
    assert c.open('RODECaster Pro II MIDI 1')
    learned = []
    c.learn(learned.append)
    be.send(0x90, 36, 100)
    assert learned == ['note:1:36'] and got == [] and seen
    c.assign('cart1', learned[0])
    c.assign('rec', 'cc:1:20')
    c.assign('cart2', 'note:1:36')                                # same trigger -> moved, not duplicated
    assert 'cart1' not in c.mapping and c.mapping['cart2'] == 'note:1:36'
    be.send(0x90, 36, 90)
    be.send(0xB0, 20, 127)
    be.send(0xB0, 20, 0)
    assert got == ['cart2', 'rec']
    c.suspended = True
    be.send(0x90, 36, 90)
    assert got == ['cart2', 'rec']
    c.suspended = False
    assert not c.learning


def test_reopen_by_name_without_index_and_errors():
    be = FakeMidi(['Pad Controller 2'])
    c = MidiController(be)
    assert not c.open('Missing 0') and 'not found' in c.error
    assert c.open('Pad Controller 2') and c.is_open
    c.close()
    assert not c.is_open
    nolib = MidiController.create()
    assert nolib.available or 'not available' in nolib.error


# ─── main window integration ──────────────────────────────────────────────────
@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('APPDATA', str(home / 'appdata'))
    monkeypatch.setenv('LOCALAPPDATA', str(home / 'local'))
    monkeypatch.setenv('USERPROFILE', str(home))
    from PyQt5.QtWidgets import QMessageBox
    for name in ('warning', 'information', 'critical', 'question'):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: QMessageBox.Ok))
    return tmp_path


def make_window(**extra):
    import main as appmain
    from modules.config_manager import ConfigManager
    cfg = ConfigManager()
    s = cfg.load_settings()
    s.update({'device_index': 0, 'output_device_index': 1,
              'coffee_reminder_month': time.strftime('%Y-%m')})
    s.update(extra)
    cfg.save_settings(s)
    win = appmain.VoiceTrackMagic()
    win.midi.backend = FakeMidi()
    win.midi.available = True
    return appmain, win


def read_wav(path):
    with wave.open(path) as w:
        ch, n = w.getnchannels(), w.getnframes()
        return np.frombuffer(w.readframes(n), dtype=np.int16).reshape(-1, ch), w.getframerate()


def test_cart_button_shows_and_hides_window_and_state_persists(env):
    a = write_wav(env / 'jingle.wav', 1000, 2.5, 44100)
    appmain, win = make_window()
    try:
        assert not win.cart_win.isVisible() and not win.cart_btn.isChecked()     # hidden by default
        win.cart_btn.setChecked(True)
        assert win.cart_win.isVisible()
        win.cart_win.load_file(0, a)
        win.cart_engine.pads[0].name = 'Jingle'
        win.cart_engine.pads[0].color = '#112233'
        win.cart_win.changed.emit()
        assert pump_until(lambda: win.cart_engine.pads[0].state == 'ready')
        win.cart_win.refresh()
        assert '0:02.5' in win.cart_win.pads[0].time_lbl.text()
        win.cart_btn.setChecked(False)
        assert not win.cart_win.isVisible()
        saved = win.config.load_settings()['cart_palettes']['Default'][0]
        assert saved == {'name': 'Jingle', 'color': '#112233', 'path': a, 'stops': []}
    finally:
        win.close()
    appmain, win2 = make_window()
    try:
        assert pump_until(lambda: win2.cart_engine.pads[0].state == 'ready')
        assert win2.cart_engine.pads[0].name == 'Jingle' and win2.cart_engine.pads[0].color == '#112233'
    finally:
        win2.close()


def test_drop_several_files_fills_following_empty_pads(env):
    files = [write_wav(env / ('f%d.wav' % i), 400 + i * 100, 1.0, 44100) for i in range(3)]
    appmain, win = make_window()
    try:
        win.cart_win.load_file(1, files[0])               # pad 2 is taken
        pump(0.3)
        win.cart_win._dropped(0, files)
        assert pump_until(lambda: all(win.cart_engine.pads[i].state == 'ready' for i in (0, 1, 2, 3)))
        # pad 2 (index 1) was occupied -> skipped; the files go to pads 1, 3, 4
        assert [os.path.basename(win.cart_engine.pads[i].path) for i in (0, 1, 2, 3)] == \
            ['f0.wav', 'f0.wav', 'f1.wav', 'f2.wav']
    finally:
        win.close()


def test_pad_click_plays_remaining_countdown_and_click_modes(env):
    a = write_wav(env / 'a.wav', 1000, 6.0, 44100)
    appmain, win = make_window()
    try:
        win.cart_btn.setChecked(True)
        win.cart_win.load_file(4, a)
        assert pump_until(lambda: win.cart_engine.pads[4].state == 'ready')
        win.cart_win.pad_clicked(4)
        assert pump_until(lambda: win.cart_engine.status()[4]['playing'] and win.cart_engine.status()[4]['pos'] > 0.3)
        win.cart_win.refresh()
        assert win.cart_win.pads[4].time_lbl.text().startswith('-0:')
        win.cart_win.pad_clicked(4)                               # restart mode (default)
        assert win.cart_engine.is_playing(4)
        win.cart_win.mode_combo.setCurrentIndex(1)                # toggle mode
        win.cart_win.pad_clicked(4)
        assert pump_until(lambda: not win.cart_engine.is_playing(4))
    finally:
        win.close()


def test_recording_contains_voice_and_carts_midi_controlled(env):
    a = write_wav(env / 'cart.wav', 1000, 6.0, 44100, ch=2)
    appmain, win = make_window(midi_enabled=True, midi_input_name='RODECaster Pro II MIDI 1',
                               midi_map={'cart1': 'note:1:36', 'rec': 'note:1:40', 'stop': 'note:1:41',
                                         'delete': 'note:1:43'})
    try:
        win.cart_win.load_file(0, a)
        assert pump_until(lambda: win.cart_engine.pads[0].state == 'ready')
        win._apply_cart_midi_settings()
        assert win.midi.is_open and win.midi.mapping['rec'] == 'note:1:40'
        be = win.midi.backend
        be.send(0x90, 40, 100)                                    # MIDI: record
        assert pump_until(lambda: win.recorder.is_recording()), 'MIDI record did not start'
        pump(0.6)
        be.send(0x90, 36, 100)                                    # MIDI: cart 1
        assert pump_until(lambda: win.cart_engine.is_playing(0))
        pump(1.8)
        be.send(0x90, 41, 100)                                    # MIDI: stop
        assert pump_until(lambda: not win.recorder.is_recording())
        data, sr = read_wav(win.recorder.temp_file)
        seg_before = data[int(sr * 0.1):int(sr * 0.5), 0].astype(np.float32)
        seg_after = data[int(sr * 1.4):int(sr * 2.2), 0].astype(np.float32)
        assert rel(seg_before, sr, 300) > 0.9 and rel(seg_before, sr, 1000) < 0.05, 'voice only before the cart'
        assert rel(seg_after, sr, 300) > 0.1 and rel(seg_after, sr, 1000) > 0.1, 'voice AND cart after'
        be.send(0x90, 43, 100)                                    # MIDI: delete
        assert pump_until(lambda: not win.recorder.has_recording())
    finally:
        win.close()


def test_midi_ignored_while_settings_open_and_cart_not_in_recording_when_off(env):
    a = write_wav(env / 'cart.wav', 1000, 6.0, 44100)
    appmain, win = make_window(midi_enabled=True, midi_input_name='RODECaster Pro II MIDI 1',
                               midi_map={'cart1': 'note:1:36'}, cart_to_recording=False)
    try:
        win.cart_win.load_file(0, a)
        assert pump_until(lambda: win.cart_engine.pads[0].state == 'ready')
        win._apply_cart_midi_settings()
        win.midi.suspended = True
        win.midi.backend.send(0x90, 36, 100)
        pump(0.1)
        assert not win.cart_engine.is_playing(0)
        win.midi.suspended = False
        win._start_recording()
        win.cart_win.trigger(0)
        pump(1.5)
        win._stop_recording()
        data, sr = read_wav(win.recorder.temp_file)
        seg = data[int(sr * 0.6):int(sr * 1.4), 0].astype(np.float32)
        assert rel(seg, sr, 1000) < 0.05, 'to_recording=False: carts must not be in the recording'
    finally:
        win.close()


def test_settings_tab_learn_flow(env):
    appmain, win = make_window(midi_enabled=True, midi_input_name='RODECaster Pro II MIDI 1')
    try:
        dlg = appmain.SettingsDialog(win.recorder, win.config, win)
        tab = dlg.cart_tab
        assert tab.dev_combo.currentData() == 'RODECaster Pro II MIDI 1'
        tab.start_learn('cart3')
        assert win.midi.is_open and win.midi.learning
        win.midi.backend.send(0x90, 38, 100)
        assert pump_until(lambda: tab.working.get('cart3') == 'note:1:38')
        assert 'Note 38' in tab.table.item(2, 1).text()
        tab.start_learn('rec')
        win.midi.backend.send(0xB0, 20, 127)
        assert pump_until(lambda: tab.working.get('rec') == 'cc:1:20')
        tab.start_learn('play')
        win.midi.backend.send(0x90, 38, 100)                      # same pad again: moved to Play
        assert pump_until(lambda: tab.working.get('play') == 'note:1:38')
        assert 'cart3' not in tab.working
        tab.out_combo.setCurrentIndex(tab.out_combo.findData('Test Speakers'))
        dlg._save_accept()
        s = win.config.load_settings()
        assert s['midi_map'] == {'rec': 'cc:1:20', 'play': 'note:1:38'}
        assert s['cart_output_name'] == 'Test Speakers' and s['midi_enabled'] is True
    finally:
        win.close()


def test_palettes_new_switch_save_as_rename_delete_export_import(env, monkeypatch):
    from PyQt5.QtWidgets import QInputDialog
    a = write_wav(env / 'a.wav', 500, 2.0, 44100)
    b = write_wav(env / 'b.wav', 900, 3.0, 44100)
    appmain, win = make_window()
    try:
        cw, eng = win.cart_win, win.cart_engine
        names = []
        monkeypatch.setattr(QInputDialog, 'getText', staticmethod(lambda *a, **k: (names.pop(0), True)))
        monkeypatch.setattr(cw, '_confirm', lambda text: True)
        cw.load_file(0, a)
        cw.engine.pads[0].name = 'Morning'
        assert pump_until(lambda: eng.pads[0].state == 'ready')
        eng.trigger(0)
        names.append('News')
        cw.palette_new()                                   # empty palette; playing carts are stopped
        assert cw.palette == 'News' and eng.pads[0].state == 'empty' and not eng.any_playing()
        cw.load_file(3, b)
        assert pump_until(lambda: eng.pads[3].state == 'ready')
        cw.switch_palette('Default')                       # edits of the previous palette were kept
        assert pump_until(lambda: eng.pads[0].state == 'ready')
        assert eng.pads[0].name == 'Morning' and eng.pads[3].state == 'empty'
        names.append('Morning copy')
        cw.palette_save_as()
        assert list(cw.palettes) == ['Default', 'News', 'Morning copy'] and cw.palette == 'Morning copy'
        names.append('Show A')
        cw.palette_rename()
        assert list(cw.palettes) == ['Default', 'News', 'Show A']
        path = str(env / 'show.cartpalette')
        assert cw.palette_export(path)
        cw.palette_delete()
        assert 'Show A' not in cw.palettes and cw.palette in cw.palettes
        assert cw.palette_import([path]) == 'Show A'
        assert pump_until(lambda: eng.pads[0].state == 'ready') and eng.pads[0].name == 'Morning'
        assert cw.palette_import([str(env / 'a.wav')]) is None      # not a palette file: message, no crash
        # persistence + MIDI palette stepping
        s = win.config.load_settings()
        assert set(s['cart_palettes']) == {'Default', 'News', 'Show A'} and s['cart_palette'] == 'Show A'
        win._on_midi_action('palette_next')
        assert cw.palette == 'Default'
        win._on_midi_action('palette_prev')
        assert cw.palette == 'Show A'
        while len(cw.palettes) > 1:
            cw.palette_delete()
        cw.palette_delete()                                          # last one stays
        assert len(cw.palettes) == 1
    finally:
        win.close()


def test_old_single_set_is_migrated_to_default_palette(env):
    a = write_wav(env / 'a.wav', 500, 2.0, 44100)
    appmain, win = make_window(cart_pads=[{'name': 'Old', 'color': '#445566', 'path': a}])
    try:
        assert win.cart_win.palette == 'Default'
        assert pump_until(lambda: win.cart_engine.pads[0].state == 'ready')
        assert win.cart_engine.pads[0].name == 'Old'
    finally:
        win.close()


def test_diagnostics_report_never_raises():
    from modules.midi_control import diagnostics
    txt = diagnostics()
    assert 'Python' in txt and 'rtmidi' in txt


def test_stop_chain_engine(eng, tmp_path):
    for i, f in enumerate((440, 660, 880)):
        eng.set_pad(i, write_wav(tmp_path / ('p%d.wav' % i), f, 5.0, 48000), wait=True)
    eng.pads[2].stops = [0, 1, 2]                    # own index is ignored
    eng.trigger(0)
    eng.trigger(1)
    eng.render_out(4800)
    assert eng.is_playing(0) and eng.is_playing(1)
    eng.trigger(2)                                   # cart 3 starts -> 1 and 2 stop, 3 plays
    eng.render_out(4800)
    assert not eng.is_playing(0) and not eng.is_playing(1) and eng.is_playing(2)
    eng.trigger(0)                                   # no chain on cart 1: behaves as before
    eng.render_out(480)
    assert eng.is_playing(0) and eng.is_playing(2)
    eng.trigger(2, restart=False)                    # toggle-stop of cart 3 does not touch others
    eng.render_out(4800)
    assert eng.is_playing(0) and not eng.is_playing(2)


def test_stop_chain_in_recording(eng, tmp_path):
    eng.set_record_rate(44100)
    eng.set_pad(0, write_wav(tmp_path / 'a.wav', 440, 5.0, 44100), wait=True)
    eng.set_pad(1, write_wav(tmp_path / 'b.wav', 1000, 5.0, 44100), wait=True)
    eng.pads[1].stops = [0]
    eng.recording_started()
    eng.trigger(0)
    eng.cart_mix(4410, 44100)
    eng.trigger(1)
    eng.cart_mix(4410, 44100)                        # fade-out block of cart 1
    m = eng.cart_mix(8820, 44100)[:, 0]
    assert rel(m, 44100, 1000) > 0.99 and rel(m, 44100, 440) < 0.02


def test_stop_chain_dialog_persistence_and_palette_roundtrip(env, monkeypatch):
    import modules.cart_ui as cu
    a = write_wav(env / 'a.wav', 500, 3.0, 44100)
    appmain, win = make_window()
    try:
        cw, eng = win.cart_win, win.cart_engine
        for i in (0, 1, 2):
            cw.load_file(i, a)
        assert pump_until(lambda: all(eng.pads[i].state == 'ready' for i in (0, 1, 2)))

        class FakeDlg:
            def __init__(self, *a, **k): pass
            def exec_(self): return True
            def selected(self): return [0, 1]
        monkeypatch.setattr(cu, 'StopsDialog', FakeDlg)
        cw._edit(2, 'stops')
        assert eng.pads[2].stops == [0, 1]
        cw.refresh()
        assert 'stops 1,2' in cw.pads[2].info_lbl.text()
        eng.trigger(0)
        eng.trigger(1)
        cw.trigger(2)
        pump(0.3)
        assert eng.is_playing(2) and not eng.is_playing(0) and not eng.is_playing(1)
        saved = win.config.load_settings()['cart_palettes']['Default'][2]
        assert saved['stops'] == [0, 1]
        path = str(env / 'x.cartpalette')
        assert cw.palette_export(path)
        assert cw.palette_import([path])
        assert pump_until(lambda: eng.pads[2].state == 'ready') and eng.pads[2].stops == [0, 1]
        cw.engine.clear_pad(2)
        assert eng.pads[2].stops == []
    finally:
        win.close()
