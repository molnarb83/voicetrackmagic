"""Cart player engine: 16 pads, several can play at once, audio goes to an output device AND (while
recording) straight into the recording.

Threading
  * GUI thread:   set_pad / trigger / stop / status ...
  * audio thread: _out_cb (sound card output) and the recorder's input callback (cart_mix)
  * loader thread: decodes + resamples a file in the background
Everything shared is protected by self._lock; the audio callbacks only copy small blocks.

Two clocks, no FIFO: the output stream renders what you hear, and the recorder pulls its own copy of the
same voices at the recording sample rate (cart_mix). Both start from the same trigger, so they stay in
step; the recording is bit-exact digital (no microphone pick-up of the speakers).
"""
import os
import threading

import numpy as np

SLOTS = 16
MAX_SECONDS = 8 * 60          # refuse longer files (memory)
FADE_MS = 8                   # click-free stop
EXTS = ('.wav', '.mp3', '.flac')

PAD_COLORS = ['#2563EB', '#16A34A', '#DC2626', '#D97706', '#7C3AED', '#0891B2', '#DB2777', '#475569']


# ─── file decoding / resampling ───────────────────────────────────────────────
def decode_file(path):
    """-> (float32 array (n, 2), sample_rate). wav/flac/mp3 via libsndfile, pydub/ffmpeg as fallback."""
    try:
        import soundfile as sf
        data, sr = sf.read(path, dtype='float32', always_2d=True)
    except Exception:
        from pydub import AudioSegment
        seg = AudioSegment.from_file(path)
        arr = np.array(seg.get_array_of_samples(), dtype=np.float32) / float(2 ** (8 * seg.sample_width - 1))
        data = arr.reshape(-1, seg.channels)
        sr = seg.frame_rate
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    return np.ascontiguousarray(data), int(sr)


def resample_sinc(x, in_rate, out_rate, half=8, phases=512, block=65536):
    """Windowed-sinc resampler for (n, ch) float32. Band-limits when going down."""
    if in_rate == out_rate or len(x) == 0:
        return x
    ratio = in_rate / float(out_rate)                 # input samples per output sample
    cutoff = min(1.0, out_rate / float(in_rate))
    hw = int(np.ceil(half / cutoff))
    ks = np.arange(-hw + 1, hw + 1)
    frac = np.arange(phases) / float(phases)
    d = ks[None, :] - frac[:, None]
    beta = 8.6
    win = np.i0(beta * np.sqrt(np.clip(1.0 - (d / hw) ** 2, 0.0, 1.0))) / np.i0(beta)
    h = cutoff * np.sinc(cutoff * d) * win
    h /= h.sum(axis=1, keepdims=True)
    h = h.astype(np.float32)
    n_out = int(len(x) * out_rate / float(in_rate))
    xp = np.concatenate([np.zeros((hw, x.shape[1]), np.float32), x, np.zeros((hw + 2, x.shape[1]), np.float32)])
    out = np.empty((n_out, x.shape[1]), np.float32)
    for s in range(0, n_out, block):
        e = min(s + block, n_out)
        t = np.arange(s, e) * ratio
        i0 = np.floor(t).astype(np.int64)
        ph = ((t - i0) * phases).astype(np.int64)
        idx = (i0[:, None] + ks[None, :]) + hw
        taps = xp[idx]                                # (m, 2hw, ch)
        out[s:e] = np.einsum('mk,mkc->mc', h[ph], taps)
    return out


def to_int16(x):
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16)


# ─── model ────────────────────────────────────────────────────────────────────
class Pad:
    def __init__(self, index):
        self.index = index
        self.name = ''
        self.color = PAD_COLORS[index % len(PAD_COLORS)]
        self.path = ''
        self.state = 'empty'          # empty | loading | ready | error
        self.error = ''
        self.duration = 0.0           # seconds
        self.src = None               # float32 (n,2) at src_rate (kept until all rates are built)
        self.src_rate = 0
        self.data = {}                # rate -> int16 (n,2)
        self.token = 0                # bumped on every set_pad/clear to drop stale loader results
        self.stops = []               # pad indexes (0-15) that are stopped when this pad starts


class Voice:
    __slots__ = ('pad', 'pos', 'fade', 'fade_total')

    def __init__(self, pad, pos=0):
        self.pad, self.pos, self.fade, self.fade_total = pad, pos, 0, 0


class CartEngine:
    def __init__(self, out_device=None, use_devices=True, is_recording=None, log=None):
        self.out_device = out_device
        self.use_devices = use_devices
        self.is_recording = is_recording or (lambda: False)
        self.log = log or (lambda *a: None)
        self.pads = [Pad(i) for i in range(SLOTS)]
        self.volume = 1.0
        self.to_recording = True       # carts are mixed into the recording
        self.out_rate = 48000
        self.rec_rate = 0
        self._lock = threading.RLock()
        self._out_voices = []
        self._rec_voices = []
        self._rec_on = False
        self._stream = None
        self._query_rate()

    # ── devices / rates ───────────────────────────────────────────────────────
    def _query_rate(self):
        if not self.use_devices:
            return
        try:
            import sounddevice as sd
            dev = self.out_device if self.out_device is not None else sd.default.device[1]
            self.out_rate = int(sd.query_devices(dev)['default_samplerate'])
        except Exception as e:
            self.log('cart: cannot query output device: %r' % (e,))

    def set_output_device(self, device):
        """Change the output device; running voices are stopped."""
        self.stop_all(immediate=True)
        self._close_stream()
        self.out_device = device
        old = self.out_rate
        self._query_rate()
        if self.out_rate != old:
            self._rebuild_all()

    def set_record_rate(self, sr):
        """The recorder's input sample rate - pads get a copy at that rate so the recording is exact."""
        sr = int(sr or 0)
        if sr and sr != self.rec_rate:
            self.rec_rate = sr
            self._rebuild_all()

    def set_volume(self, v):
        self.volume = float(max(0.0, min(1.5, v)))

    # ── pads ──────────────────────────────────────────────────────────────────
    def set_pad(self, index, path, name=None, color=None, wait=False):
        """Load a file into a pad (background thread unless wait=True)."""
        pad = self.pads[index]
        with self._lock:
            self._drop_voices(index)
            pad.token += 1
            tok = pad.token
            pad.path = path
            pad.state = 'loading'
            pad.error = ''
            pad.duration = 0.0
            pad.data = {}
            pad.src = None
            if name is not None:
                pad.name = name
            if color:
                pad.color = color
        th = threading.Thread(target=self._load, args=(pad, tok, path), daemon=True)
        th.start()
        if wait:
            th.join()

    def clear_pad(self, index, keep_style=False):
        pad = self.pads[index]
        with self._lock:
            self._drop_voices(index)
            pad.token += 1
            pad.path, pad.state, pad.error, pad.duration = '', 'empty', '', 0.0
            pad.stops = []
            pad.data, pad.src = {}, None
            if not keep_style:
                pad.name = ''

    def _load(self, pad, tok, path):
        try:
            if not os.path.isfile(path):
                raise IOError('file not found')
            data, sr = decode_file(path)
            dur = len(data) / float(sr)
            if dur > MAX_SECONDS:
                raise ValueError('longer than %d minutes' % (MAX_SECONDS // 60))
            built = {}
            for rate in {self.out_rate, self.rec_rate} - {0}:
                built[rate] = to_int16(resample_sinc(data, sr, rate))
        except Exception as e:
            with self._lock:
                if pad.token == tok:
                    pad.state, pad.error = 'error', str(e)
            return
        with self._lock:
            if pad.token != tok:
                return
            pad.src, pad.src_rate = data, sr
            pad.data = built
            pad.duration = dur
            pad.state = 'ready'

    def _rebuild_all(self):
        """Out/record rate changed: rebuild the per-rate copies of every loaded pad (background)."""
        def work():
            for pad in self.pads:
                with self._lock:
                    src, sr, tok = pad.src, pad.src_rate, pad.token
                if src is None:
                    continue
                built = {}
                for rate in {self.out_rate, self.rec_rate} - {0}:
                    built[rate] = to_int16(resample_sinc(src, sr, rate))
                with self._lock:
                    if pad.token == tok:
                        pad.data = built
        threading.Thread(target=work, daemon=True).start()

    # ── transport ─────────────────────────────────────────────────────────────
    def is_playing(self, index):
        with self._lock:
            return any(v.pad is self.pads[index] and v.fade_total == 0 for v in self._out_voices)

    def trigger(self, index, restart=True):
        """Start the pad. If it is already playing: restart=True restarts it, False stops it."""
        pad = self.pads[index]
        with self._lock:
            if pad.state != 'ready':
                return False
            if self.is_playing(index) and not restart:
                self.stop(index)
                return True
            for j in pad.stops:                      # stop-chain: starting this pad stops the linked ones
                if 0 <= j < SLOTS and j != index:
                    self.stop(j)
            self._drop_voices(index)
            self._out_voices.append(Voice(pad))
            if self._rec_on:
                self._rec_voices.append(Voice(pad))
        self._ensure_stream()
        return True

    def stop(self, index, immediate=False):
        pad = self.pads[index]
        with self._lock:
            if immediate:
                self._drop_voices(index)
                return
            for lst, rate in ((self._out_voices, self.out_rate), (self._rec_voices, self.rec_rate)):
                for v in lst:
                    if v.pad is pad and v.fade_total == 0:
                        v.fade_total = v.fade = max(1, int(rate * FADE_MS / 1000.0))

    def stop_all(self, immediate=False):
        for i in range(SLOTS):
            self.stop(i, immediate)

    def _drop_voices(self, index):
        pad = self.pads[index]
        self._out_voices = [v for v in self._out_voices if v.pad is not pad]
        self._rec_voices = [v for v in self._rec_voices if v.pad is not pad]

    def status(self):
        """Snapshot for the GUI: per pad dict(state, duration, pos, remaining, playing)."""
        with self._lock:
            playing = {}
            for v in self._out_voices:
                if v.fade_total == 0:
                    d = v.pad.data.get(self.out_rate)
                    if d is not None:
                        playing[v.pad.index] = v.pos / float(self.out_rate)
            rows = []
            for p in self.pads:
                pos = playing.get(p.index)
                rows.append({'state': p.state, 'error': p.error, 'duration': p.duration,
                             'playing': pos is not None, 'pos': pos or 0.0,
                             'remaining': max(0.0, p.duration - pos) if pos is not None else p.duration})
            return rows

    def any_playing(self):
        with self._lock:
            return any(v.fade_total == 0 for v in self._out_voices)

    # ── rendering ─────────────────────────────────────────────────────────────
    def _render(self, voices, n, rate):
        """Mix n frames of the given voices at `rate` -> float32 (n, 2); finished voices are removed."""
        out = np.zeros((n, 2), np.float32)
        keep = []
        for v in voices:
            d = v.pad.data.get(rate)
            if d is None:
                keep.append(v)           # rate copy not ready yet: stay silent, try again next block
                continue
            chunk = d[v.pos:v.pos + n]
            m = len(chunk)
            done = False
            if m:
                g = chunk.astype(np.float32) * (1.0 / 32768.0)
                if v.fade_total:         # being stopped: short fade-out, then gone
                    k = min(m, v.fade)
                    g[:k] *= ((v.fade - np.arange(k)) / float(v.fade_total)).astype(np.float32)[:, None]
                    g[k:] = 0
                    v.fade -= k
                    done = v.fade <= 0
                out[:m] += g
                v.pos += m
            if v.pos >= len(d):
                done = True
            if not done:
                keep.append(v)
        voices[:] = keep
        return out * self.volume

    def render_out(self, n):
        with self._lock:
            return self._render(self._out_voices, n, self.out_rate)

    def _out_cb(self, outdata, frames, t, status):
        blk = self.render_out(frames)
        outdata[:] = blk[:frames] if outdata.dtype != np.int16 else to_int16(blk)

    # ── recorder hooks ────────────────────────────────────────────────────────
    def recording_started(self, sr=None):
        """Call right before the recorder starts. Carts already playing continue into the recording."""
        if sr:
            self.set_record_rate(sr)
        with self._lock:
            self._rec_voices = []
            for v in (self._out_voices if self.to_recording else []):
                if v.fade_total == 0 and self.rec_rate:
                    nv = Voice(v.pad, int(v.pos * self.rec_rate / float(self.out_rate)))
                    self._rec_voices.append(nv)
            self._rec_on = bool(self.to_recording)

    def recording_stopped(self):
        with self._lock:
            self._rec_on = False
            self._rec_voices = []

    def cart_mix(self, n, sr):
        """Recorder input callback: float32 (n, 2) of the carts at rate sr, or None when silent."""
        with self._lock:
            if not self._rec_on or not self._rec_voices or sr != self.rec_rate:
                return None
            return self._render(self._rec_voices, n, sr)

    # ── output stream ─────────────────────────────────────────────────────────
    def _ensure_stream(self):
        if not self.use_devices or self._stream is not None:
            return
        try:
            import sounddevice as sd
            self._stream = sd.OutputStream(device=self.out_device, samplerate=self.out_rate, channels=2,
                                           dtype='float32', callback=self._out_cb)
            self._stream.start()
        except Exception as e:
            self.log('cart: cannot open output: %r' % (e,))
            self._stream = None

    def _close_stream(self):
        s, self._stream = self._stream, None
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception:
                pass

    def close(self):
        self.stop_all(immediate=True)
        self._close_stream()
