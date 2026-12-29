"""MIDI control with a learn function.

Any button/pad that sends a Note-On, a Control Change (button style, value >= 64) or a Program Change can be
assigned to a function: Cart 1-16, Record, Stop, Play, Save, Delete, Stop all carts. Nothing about the
controller (RODECaster Pro II, pad controller, foot switch, ...) has to be known in advance: pick a function,
press "Learn", press the button on the device.

The core is Qt-free. python-rtmidi (MIT) is the real backend; tests use a fake one.
Callbacks arrive on the MIDI driver thread - the GUI glue must marshal them to the GUI thread.
"""
import re
import threading
import time

ACTIONS = ([('cart%d' % i, 'Cart %d – play' % i) for i in range(1, 17)] + [
    ('cart_stop_all', 'Stop all carts'),
    ('palette_next', 'Next cart palette'),
    ('palette_prev', 'Previous cart palette'),
    ('rec', 'Record'),
    ('stop', 'Stop (recording / playback)'),
    ('play', 'Play / stop playback'),
    ('save', 'Save'),
    ('delete', 'Delete'),
])
ACTION_IDS = [a for a, _ in ACTIONS]
ACTION_LABELS = dict(ACTIONS)

LEARN_TIMEOUT = 20.0


def parse_message(msg, cc_state=None):
    """Raw MIDI bytes -> (trigger_key, human_text) for a *press*, or None.

    Keys: 'note:<ch>:<n>', 'cc:<ch>:<n>', 'pc:<ch>:<n>' with ch 1..16.
    Note-Off, Note-On velocity 0, CC values < 64 (button release) and everything else are ignored.
    A CC only triggers when it crosses from < 64 to >= 64 (so a fader does not retrigger)."""
    if not msg:
        return None
    st = msg[0]
    kind, ch = st & 0xF0, (st & 0x0F) + 1
    if kind == 0x90 and len(msg) >= 3 and msg[2] > 0:
        return 'note:%d:%d' % (ch, msg[1]), describe('note:%d:%d' % (ch, msg[1]))
    if kind == 0xB0 and len(msg) >= 3:
        key = 'cc:%d:%d' % (ch, msg[1])
        prev = 0 if cc_state is None else cc_state.get(key, 0)
        if cc_state is not None:
            cc_state[key] = msg[2]
        if msg[2] >= 64 and prev < 64:
            return key, describe(key)
        return None
    if kind == 0xC0 and len(msg) >= 2:
        key = 'pc:%d:%d' % (ch, msg[1])
        return key, describe(key)
    return None


def describe(key):
    if not key:
        return ''
    kind, ch, n = key.split(':')
    name = {'note': 'Note', 'cc': 'CC', 'pc': 'Program'}.get(kind, kind)
    return '%s %s  (ch %s)' % (name, n, ch)


def _base_name(name):
    """Windows MIDI port names carry a changing index suffix ('Device 1'); compare without it."""
    return re.sub(r'\s+\d+$', '', name or '').strip().lower()


class RtMidiBackend:
    """python-rtmidi input."""

    def __init__(self):
        import rtmidi            # raises ImportError when missing
        self._rtmidi = rtmidi
        self._in = None

    def list_inputs(self):
        m = self._rtmidi.MidiIn()
        try:
            return list(m.get_ports())
        finally:
            del m

    def open(self, name, callback):
        ports = self.list_inputs()
        idx = None
        for i, p in enumerate(ports):
            if p == name:
                idx = i
                break
        if idx is None:
            for i, p in enumerate(ports):
                if _base_name(p) == _base_name(name):
                    idx = i
                    break
        if idx is None:
            raise IOError('MIDI input not found: %s' % name)
        mi = self._rtmidi.MidiIn()
        mi.open_port(idx)
        mi.ignore_types(sysex=True, timing=True, active_sense=True)
        mi.set_callback(lambda event, data=None: callback(bytes(event[0])))
        self._in = mi

    def close(self):
        mi, self._in = self._in, None
        if mi is not None:
            try:
                mi.cancel_callback()
                mi.close_port()
            except Exception:
                pass


class MidiController:
    def __init__(self, backend=None, on_action=None, on_message=None, log=None):
        """on_action(action_id) and on_message(text) are called from the MIDI thread."""
        self.backend = backend
        self.available = backend is not None
        self.on_action = on_action or (lambda a: None)
        self.on_message = on_message or (lambda t: None)
        self.log = log or (lambda *a: None)
        self.mapping = {}                # action id -> trigger key
        self.suspended = False
        self.port_name = ''
        self.error = ''
        self._cc = {}
        self._learn = None               # (callback, deadline)
        self._lock = threading.Lock()

    @classmethod
    def create(cls, **kw):
        try:
            return cls(RtMidiBackend(), **kw)
        except Exception as e:
            c = cls(None, **kw)
            c.error = 'MIDI library not available (%s)' % e
            return c

    # ── device ────────────────────────────────────────────────────────────────
    def list_inputs(self):
        if not self.backend:
            return []
        try:
            return self.backend.list_inputs()
        except Exception as e:
            self.error = str(e)
            return []

    def open(self, name):
        self.close()
        if not self.backend or not name:
            return False
        try:
            self.backend.open(name, self._on_raw)
        except Exception as e:
            self.error = str(e)
            self.log('MIDI open failed: %s' % e)
            return False
        self.port_name = name
        self.error = ''
        self._cc = {}
        return True

    def close(self):
        self.cancel_learn()
        if self.backend and self.port_name:
            try:
                self.backend.close()
            except Exception:
                pass
        self.port_name = ''

    @property
    def is_open(self):
        return bool(self.port_name)

    # ── mapping / learn ───────────────────────────────────────────────────────
    def set_mapping(self, mapping):
        self.mapping = {a: k for a, k in (mapping or {}).items() if a in ACTION_LABELS and k}

    def assign(self, action, key):
        """One trigger = one function: a key already used elsewhere is moved."""
        for a in [a for a, k in self.mapping.items() if k == key and a != action]:
            del self.mapping[a]
        self.mapping[action] = key

    def learn(self, callback):
        """The next valid MIDI press is passed to callback(key) instead of triggering a function."""
        with self._lock:
            self._learn = (callback, time.monotonic() + LEARN_TIMEOUT)

    def cancel_learn(self):
        with self._lock:
            self._learn = None

    @property
    def learning(self):
        with self._lock:
            return self._learn is not None and time.monotonic() < self._learn[1]

    # ── input ─────────────────────────────────────────────────────────────────
    def _on_raw(self, msg):
        try:
            self.handle(msg)
        except Exception as e:                       # never let an exception kill the driver thread
            self.log('MIDI handler error: %r' % (e,))

    def handle(self, msg):
        parsed = parse_message(msg, self._cc)
        if not parsed:
            return
        key, text = parsed
        self.on_message(text)
        with self._lock:
            ln, self._learn = self._learn, None
        if ln is not None:
            cb, deadline = ln
            if time.monotonic() < deadline:
                cb(key)
                return
        if self.suspended:
            return
        for action, k in list(self.mapping.items()):
            if k == key:
                self.on_action(action)


def diagnostics():
    """Plain-text report for troubleshooting: what python-rtmidi and (on Windows) the WinMM API itself report."""
    import platform
    import sys
    out = ["Python %s on %s" % (sys.version.split()[0], platform.platform())]
    try:
        import rtmidi
        out.append("python-rtmidi %s" % getattr(rtmidi, '__version__', '?'))
        apis = rtmidi.get_compiled_api()
        out.append("compiled APIs: %s" % [rtmidi.get_api_display_name(a) for a in apis])
        for api in apis:
            name = rtmidi.get_api_display_name(api)
            try:
                out.append("  [%s] inputs : %r" % (name, rtmidi.MidiIn(api).get_ports()))
                out.append("  [%s] outputs: %r" % (name, rtmidi.MidiOut(api).get_ports()))
            except Exception as e:
                out.append("  [%s] error: %r" % (name, e))
    except Exception as e:
        out.append("python-rtmidi not usable: %r" % (e,))
    if sys.platform.startswith('win'):
        try:
            import ctypes
            from ctypes import wintypes

            class CAPS(ctypes.Structure):
                _fields_ = [('wMid', wintypes.WORD), ('wPid', wintypes.WORD), ('vDriverVersion', wintypes.UINT),
                            ('szPname', ctypes.c_wchar * 32), ('dwSupport', wintypes.DWORD)]
            winmm = ctypes.windll.winmm
            for label, count_fn, caps_fn in (("in ", winmm.midiInGetNumDevs, winmm.midiInGetDevCapsW),
                                             ("out", winmm.midiOutGetNumDevs, winmm.midiOutGetDevCapsW)):
                n = count_fn()
                names = []
                for i in range(n):
                    c = CAPS()
                    caps_fn(i, ctypes.byref(c), ctypes.sizeof(c))
                    names.append(c.szPname)
                out.append("Windows WinMM MIDI %s devices (%d): %r" % (label, n, names))
        except Exception as e:
            out.append("WinMM query failed: %r" % (e,))
    return "\n".join(out)
