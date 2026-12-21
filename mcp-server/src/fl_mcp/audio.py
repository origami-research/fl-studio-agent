"""Reading and measuring audio: samples for the SDK's read_wav (renders, workspace files,
and FL's stock samples), streamed loudness for the render silence gate, and the physical
measurements behind fl.analyze and fl.compare.

integrated_lufs streams the file in fixed-size blocks, so its memory is O(block) however
long the render: a 90 s song measured whole took >3 GB and paged FL out on an 8 GB
worker. A render shorter than one block measures exactly as a whole-file pass.
"""

from __future__ import annotations

import io
import math
import warnings
import wave
from pathlib import Path

import numpy as np

from fl_mcp.schemas import AudioComparison, AudioReport

# THE definition of a silent recording, used by every render: a whole-mix render is refused
# as silent, and a solo, range or stem says Render.silent, by this one number. A recording
# with nothing above BS.1770's absolute gate is silence: integrated_lufs reads
# no block louder than -70 LUFS there (and answers -120). A quiet but audible solo hat
# measured -63.7 LUFS (showcase run, 2026-11-15); a note outside a sampled instrument's
# keys records digital zero.
SILENCE_LUFS = -70.0
# Frames decoded per read.
_BLOCK = 1 << 15
_LOUDNESS_RATE = 48000
# What read_wav and decode_audio read, as an error names it: libsndfile's formats and the
# rest FFmpeg decodes, phone and browser recordings among them.
FORMATS = "WAV, FLAC, AIFF, MP3, Ogg, Opus, M4A or WebM"


def integrated_lufs(path: Path) -> float:
    """BS.1770 integrated loudness of a PCM WAV, streamed block by block."""
    with path.open("rb") as file, wave.open(file, "rb") as wav:
        channels, width, sample_rate, count = _header(wav)
        loudness = _Loudness(sample_rate, channels, count)
        decoded = 0
        for block in _blocks(wav, channels, width):
            decoded += len(block)
            loudness.add(block)
    # The header is written last from the writer's own counter, so it can claim frames a failed
    # write never put on disk; the decoded count is the truth, and a short file is not a take.
    if decoded != count:
        raise ValueError(f"WAV header claims {count} frames but only {decoded} are present")
    # Tenths of a dB: finer is below what anyone hears.
    return round(loudness.integrated(), 1)


def wav_format(path: Path) -> tuple[int, int]:
    """(frames, sample rate) from the WAV header, without decoding any audio."""
    with path.open("rb") as file, wave.open(file, "rb") as wav:
        _, _, sample_rate, count = _header(wav)
    return count, sample_rate


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    """The whole file as float frames (channels last) and its sample rate: the SDK's read_wav.

    PCM WAV, as renders are; FL's stock samples, which are Ogg Vorbis inside a WAV
    (format tag 0x674F and its siblings, the data chunk an Ogg stream: box run
    2026-11-03, where the stdlib, scipy and libsndfile all refused them as WAVs) or
    WavPack (.wv, 1,954 of FL 2026's stock samples and most of the kits' drums, which
    libsndfile cannot read either); and FLAC, AIFF, Ogg, Opus, MP3, M4A or WebM (the CC0
    packs, files the model wrote, a user's recordings)."""
    try:
        with path.open("rb") as file, wave.open(file, "rb") as wav:
            channels, width, sample_rate, _ = _header(wav)
            return _decode(wav.readframes(wav.getnframes()), channels, width), sample_rate
    except wave.Error:
        import soundfile

        stream = _ogg_in_wav(path.read_bytes())
        try:
            samples, sample_rate = soundfile.read(
                io.BytesIO(stream) if stream is not None else path, dtype="float64", always_2d=True
            )
        except RuntimeError:
            decoded = _decode_ffmpeg(str(path), np.float64)
            if decoded is None:
                raise ValueError(f"{path.name} is not an audio file this engine reads ({FORMATS})") from None
            samples, sample_rate = decoded
        if not len(samples):
            raise ValueError(f"{path.name} has no audio frames")
        return samples, sample_rate


def decode_audio(blob: bytes) -> tuple[np.ndarray, int]:
    """An audio file's bytes as float frames (channels last) and its sample rate.

    Whatever libsndfile reads (WAV of any sample format, FLAC, Ogg, AIFF, MP3) and FL's
    Ogg-in-WAV stock samples; anything else FFmpeg decodes, such as the M4A, WebM and
    Opus a phone or browser records, goes through the same decoder as read_wav, so every
    file read_wav reads also loads. Raises ValueError for anything else or for no frames."""
    import soundfile

    stream = _ogg_in_wav(blob) or blob
    try:
        samples, sample_rate = soundfile.read(io.BytesIO(stream), dtype="float32", always_2d=True)
    except (RuntimeError, TypeError):  # libsndfile's errors are RuntimeErrors
        decoded = _decode_ffmpeg(io.BytesIO(blob), np.float32)
        if decoded is None:
            raise ValueError(f"not an audio file this engine reads ({FORMATS})") from None
        samples, sample_rate = decoded
    if not len(samples):
        raise ValueError("the audio file has no frames")
    return samples, sample_rate


def _decode_ffmpeg(source: str | io.BytesIO, dtype: type) -> tuple[np.ndarray, int] | None:
    """Any audio FFmpeg decodes (PyAV bundles it), as float frames and the sample rate;
    None for a file that is not audio."""
    import av

    try:
        with av.open(source) as container:
            stream = container.streams.audio[0]
            # Planar float keeps every codec's layout alike: (channels, frames) per chunk.
            resampler = av.AudioResampler(format="fltp")
            chunks = [
                out.to_ndarray() for frame in container.decode(stream) for out in resampler.resample(frame)
            ]
            rate = stream.rate
    except (av.FFmpegError, IndexError):
        return None
    if not chunks:
        return np.zeros((0, 1), dtype), rate
    return np.concatenate(chunks, axis=1).T.astype(dtype), rate


def _ogg_in_wav(blob: bytes) -> bytes | None:
    """The data chunk of a RIFF WAV when it holds an Ogg stream, else None."""
    if blob[:4] != b"RIFF" or blob[8:12] != b"WAVE":
        return None
    offset = 12
    while offset + 8 <= len(blob):
        chunk, size = blob[offset : offset + 4], int.from_bytes(blob[offset + 4 : offset + 8], "little")
        if chunk == b"data":
            data = blob[offset + 8 : offset + 8 + size]
            return data if data[:4] == b"OggS" else None
        offset += 8 + size + (size & 1)
    return None


def _header(wav: wave.Wave_read) -> tuple[int, int, int, int]:
    channels, width, sample_rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
    if channels <= 0:
        raise ValueError(f"WAV has invalid channel count: {channels}")
    if sample_rate <= 0:
        raise ValueError(f"WAV has invalid sample rate: {sample_rate}")
    if width not in {1, 2, 3, 4}:
        raise ValueError(f"unsupported WAV sample width: {width} bytes")
    if wav.getnframes() <= 0:
        raise ValueError("WAV has no complete audio frames")
    return channels, width, sample_rate, wav.getnframes()


def _blocks(wav: wave.Wave_read, channels: int, width: int):
    while raw := wav.readframes(_BLOCK):
        yield _decode(raw, channels, width)


def _decode(raw: bytes, channels: int, width: int) -> np.ndarray:
    if len(raw) % (width * channels):
        raise ValueError("WAV has incomplete audio frames")
    if width == 1:
        values = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128) / 128
    elif width == 2:
        values = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768
    elif width == 3:
        data = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        values = (data[:, 0].astype(np.int32) | (data[:, 1].astype(np.int32) << 8) | (data[:, 2].astype(np.int32) << 16))
        values = ((values ^ (1 << 23)) - (1 << 23)).astype(np.float64) / (1 << 23)
    else:
        values = np.frombuffer(raw, dtype="<i4").astype(np.float64) / (1 << 31)
    if values.size == 0:
        raise ValueError("WAV has no complete audio frames")
    return values.reshape(-1, channels)


def _biquad(
    samples: np.ndarray, b: tuple[float, float, float], a: tuple[float, float], state: list[float]
) -> np.ndarray:
    """Direct form I; `state` ([x1, x2, y1, y2]) carries the filter across blocks."""
    out = np.empty_like(samples)
    x1, x2, y1, y2 = state
    b0, b1, b2 = b
    a1, a2 = a
    for index, x0 in enumerate(samples):
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        out[index] = y0
        x2, x1, y2, y1 = x1, x0, y1, y0
    state[:] = [x1, x2, y1, y2]
    return out


# ITU-R BS.1770 K-weighting at the standard 48 kHz render rate. Other rates are linearly
# resampled to 48 kHz first: the filter stays calibrated where it was specified.
_SHELF = (1.53512485958697, -2.69169618940638, 1.19839281085285), (-1.69065929318241, 0.73248077421585)
_HIGHPASS = (1.0, -2.0, 1.0), (-1.99004745483398, 0.99007225036621)


class _Loudness:
    """BS.1770 integrated loudness: 400 ms gating blocks every 100 ms, absolute and relative gates."""

    def __init__(self, sample_rate: int, channels: int, count: int) -> None:
        self._rate = sample_rate
        self._count = count
        # Target sample j sits at source frame j * step; `count` frames become `length`.
        self._length = max(1, round(count * _LOUDNESS_RATE / sample_rate))
        self._step = (count - 1) / (self._length - 1) if self._length > 1 else 0.0
        self._emitted = 0
        self._carry: np.ndarray | None = None  # last source frame, for interpolating across a seam
        self._consumed = 0  # source frames seen
        self._states = [([0.0] * 4, [0.0] * 4) for _ in range(channels)]
        self._hop = round(0.1 * _LOUDNESS_RATE)
        self._hops: list[float] = []  # channel-summed energy of each complete 100 ms hop
        self._partial = np.empty(0)
        self._total = 0.0
        self._weighted = 0

    def add(self, frames: np.ndarray) -> None:
        start = self._consumed
        self._consumed += len(frames)
        if self._rate != _LOUDNESS_RATE:
            frames, start = self._resample(frames, start)
        if not len(frames):
            return
        weighted = np.stack(
            [
                _biquad(_biquad(frames[:, c], _SHELF[0], _SHELF[1], shelf), _HIGHPASS[0], _HIGHPASS[1], highpass)
                for c, (shelf, highpass) in enumerate(self._states)
            ],
            axis=1,
        )
        energy = np.sum(weighted**2, axis=1)
        self._total += float(energy.sum())
        self._weighted += len(energy)
        energy = np.concatenate([self._partial, energy])
        whole = len(energy) // self._hop * self._hop
        self._hops.extend(energy[:whole].reshape(-1, self._hop).sum(axis=1).tolist())
        self._partial = energy[whole:]

    def _resample(self, frames: np.ndarray, start: int) -> tuple[np.ndarray, int]:
        if self._carry is not None:
            frames, start = np.concatenate([self._carry, frames]), start - 1
        self._carry = frames[-1:]
        last = start + len(frames) - 1
        if self._consumed == self._count:  # the last block owns every remaining target
            stop = self._length
        else:
            stop = min(self._length, int(np.floor(last / self._step)) + 1)
        targets = np.arange(self._emitted, stop) * self._step
        self._emitted += len(targets)
        source = np.arange(start, start + len(frames), dtype=np.float64)
        return np.stack([np.interp(targets, source, frames[:, c]) for c in range(frames.shape[1])], axis=1), start

    def integrated(self) -> float:
        hops = np.array(self._hops)
        if self._weighted < 4 * self._hop:
            energies = np.array([self._total / self._weighted])
        else:
            blocks = (self._weighted - 4 * self._hop) // self._hop + 1
            energies = (hops[:blocks] + hops[1 : blocks + 1] + hops[2 : blocks + 2] + hops[3 : blocks + 3]) / (4 * self._hop)
        levels = -0.691 + 10 * np.log10(np.maximum(energies, 1e-12))
        gated = energies[levels > -70]
        if not len(gated):
            return -120.0
        relative = -0.691 + 10 * np.log10(gated.mean()) - 10
        gated = gated[levels[levels > -70] > relative]
        return float(-0.691 + 10 * np.log10(max(gated.mean(), 1e-12)))


_SILENCE_PEAK = 1e-4
_BAND_FLOOR = 1e-12
_ENVELOPE_SECONDS = 0.020
AUDIO_BANDS: tuple[tuple[str, float, float | None], ...] = (
    ("sub", 0.0, 60.0),
    ("bass", 60.0, 150.0),
    ("low_mid", 150.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("high_mid", 2000.0, 6000.0),
    ("high", 6000.0, None),
)


def analyze_samples(
    samples: np.ndarray,
    sample_rate: int,
    *,
    tempo: float | None = None,
    beats: float | None = None,
) -> AudioReport:
    """Physical measurements of decoded audio frames (channels last) for fl.analyze."""
    import scipy.signal

    x = np.asarray(samples, dtype=np.float64)
    if x.ndim == 1:
        x = x[:, None]
    frames = int(x.shape[0])
    channels = int(x.shape[1]) if x.ndim == 2 and x.shape[1] > 0 else 1
    seconds = frames / sample_rate if frames else 0.0
    bars = _bar_levels(x, sample_rate, tempo, beats) if tempo is not None else None

    if frames == 0:
        return AudioReport(
            seconds=0.0,
            sample_rate=sample_rate,
            channels=channels,
            silent=True,
            clipped_samples=0,
            bands={},
            bars=bars,
        )

    abs_x = np.abs(x)
    raw_peak = float(np.max(abs_x))
    raw_clipped = int(np.count_nonzero(np.any(abs_x >= 1.0, axis=1)))
    if raw_peak < _SILENCE_PEAK:
        return AudioReport(
            seconds=seconds,
            sample_rate=sample_rate,
            channels=channels,
            silent=True,
            clipped_samples=raw_clipped,
            bands={},
            bars=bars,
        )

    rms = float(np.sqrt(np.mean(x**2)))
    lufs, too_short = _gated_lufs(x, sample_rate)
    silent = (rms <= 0.0 or 20.0 * math.log10(rms) <= SILENCE_LUFS) if too_short else (lufs is None)
    if silent:
        return AudioReport(
            seconds=seconds,
            sample_rate=sample_rate,
            channels=channels,
            silent=True,
            clipped_samples=raw_clipped,
            bands={},
            bars=bars,
        )

    over_abs = scipy.signal.resample_poly(x, 4, 1, axis=0)
    np.abs(over_abs, out=over_abs)
    over_clipped = int(np.count_nonzero(np.any(over_abs >= 1.0, axis=1)))
    clipped_samples = max(raw_clipped, over_clipped)
    peak_index = int(over_abs.argmax())
    true_peak = float(over_abs.flat[peak_index])
    peak_at = (peak_index // channels) / (4 * sample_rate)
    if raw_peak > true_peak:
        true_peak = raw_peak
        peak_at = (int(abs_x.argmax()) // channels) / sample_rate
    del over_abs, abs_x
    true_peak_dbtp = 20.0 * math.log10(true_peak)
    crest_db = true_peak_dbtp - 20.0 * math.log10(rms)

    stereo_corr: float | None = None
    low_corr: float | None = None
    if channels >= 2:
        stereo_corr = _pearson(x[:, 0], x[:, 1])
        if sample_rate > 240:
            sos = scipy.signal.butter(2, 120.0, btype="lowpass", fs=sample_rate, output="sos")
            low = scipy.signal.sosfilt(sos, x[:, :2], axis=0)
            low_corr = _pearson(low[:, 0], low[:, 1])
        else:
            low_corr = stereo_corr

    powers = _band_powers(x, sample_rate)
    total_power = sum(powers.values())
    bands = {name: power / total_power for name, power in powers.items()} if total_power > 0.0 else {}

    return AudioReport(
        seconds=seconds,
        sample_rate=sample_rate,
        channels=channels,
        silent=False,
        integrated_lufs=lufs,
        true_peak_dbtp=true_peak_dbtp,
        peak_at=peak_at,
        clipped_samples=clipped_samples,
        crest_db=crest_db,
        stereo_correlation=stereo_corr,
        low_mono_correlation=low_corr,
        bands=bands,
        bars=bars,
    )


def band_distance(a: AudioReport, b: AudioReport) -> float:
    """Fraction of energy that must change bands to match the reference."""
    if not a.bands or a.bands.keys() != b.bands.keys():
        raise ValueError("Expected two audible reports with the same band definitions")
    return math.fsum(abs(a.bands[k] - b.bands[k]) for k in a.bands) / 2


def compare_samples(
    a_samples: np.ndarray,
    a_rate: int,
    b_samples: np.ndarray,
    b_rate: int,
) -> AudioComparison:
    """Physical differences (b minus a) and low-end envelope overlap for fl.compare."""
    xa = np.asarray(a_samples, dtype=np.float64)
    xb = np.asarray(b_samples, dtype=np.float64)
    if xa.ndim == 1:
        xa = xa[:, None]
    if xb.ndim == 1:
        xb = xb[:, None]

    rep_a = analyze_samples(xa, a_rate)
    rep_b = analyze_samples(xb, b_rate)
    if rep_a.silent or rep_b.silent:
        return AudioComparison()

    lufs_delta = (
        rep_b.integrated_lufs - rep_a.integrated_lufs
        if rep_a.integrated_lufs is not None and rep_b.integrated_lufs is not None
        else None
    )
    true_peak_delta = (
        rep_b.true_peak_dbtp - rep_a.true_peak_dbtp
        if rep_a.true_peak_dbtp is not None and rep_b.true_peak_dbtp is not None
        else None
    )
    powers_a = _band_powers(xa, a_rate)
    powers_b = _band_powers(xb, b_rate)
    band_deltas_db = {
        name: 10.0 * math.log10(max(powers_b[name], _BAND_FLOOR) / max(powers_a[name], _BAND_FLOOR))
        for name, _, _ in AUDIO_BANDS
    }
    overlap, overlap_at = _low_overlap(xa, a_rate, xb, b_rate)
    return AudioComparison(
        lufs_delta=lufs_delta,
        true_peak_delta=true_peak_delta,
        band_deltas_db=band_deltas_db,
        low_overlap=overlap,
        low_overlap_at=overlap_at,
    )


def _gated_lufs(x: np.ndarray, sample_rate: int) -> tuple[float | None, bool]:
    """(BS.1770 integrated LUFS or None, too_short_for_gating)."""
    import pyloudnorm

    data = x if x.shape[1] <= 5 else x.mean(axis=1, keepdims=True)
    meter = pyloudnorm.Meter(sample_rate)
    if len(data) < meter.block_size * sample_rate:
        return None, True
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            lufs = float(meter.integrated_loudness(data))
        except ValueError:
            return None, True
    if not math.isfinite(lufs) or lufs <= SILENCE_LUFS:
        return None, False
    return lufs, False


def _k_weighted(x: np.ndarray, sample_rate: int) -> tuple[np.ndarray, tuple[float, ...]]:
    """K-weighted channels and BS.1770 channel gains."""
    import pyloudnorm

    data = x.copy() if x.shape[1] <= 5 else x.mean(axis=1, keepdims=True)
    meter = pyloudnorm.Meter(sample_rate)
    for stage in meter._filters.values():
        for ch in range(data.shape[1]):
            data[:, ch] = stage.apply_filter(data[:, ch])
    gains = (1.0, 1.0, 1.0, 1.41, 1.41)[: data.shape[1]]
    return data, gains


def _bar_levels(
    x: np.ndarray,
    sample_rate: int,
    tempo: float,
    beats: float | None,
) -> list[float | None]:
    """Per-bar K-weighted loudness in LUFS (None when silent) for each 4-beat bar."""
    frames = len(x)
    if frames == 0:
        return []
    bar_frames = 240.0 / tempo * sample_rate
    if beats is not None:
        n_bars = max(1, math.ceil(beats / 4.0 - 1e-9))
        limit = min(frames, round(beats * 60.0 / tempo * sample_rate))
    else:
        n_bars = max(1, math.ceil(frames / bar_frames - 1e-9))
        limit = frames
    if limit <= 0:
        return [None] * n_bars

    weighted, gains = _k_weighted(x[:limit], sample_rate)
    out: list[float | None] = []
    for index in range(n_bars):
        start = round(index * bar_frames)
        end = min(limit, round((index + 1) * bar_frames))
        if end <= start:
            if beats is not None:
                out.append(None)
            continue
        x_bar = x[start:end]
        if float(np.max(np.abs(x_bar))) < _SILENCE_PEAK:
            out.append(None)
            continue
        w_bar = weighted[start:end]
        energy = sum(gain * float(np.mean(w_bar[:, ch] ** 2)) for ch, gain in enumerate(gains))
        level = -0.691 + 10.0 * math.log10(energy) if energy > 0.0 else -120.0
        out.append(None if level <= SILENCE_LUFS else float(level))
    return out


def _pearson(left: np.ndarray, right: np.ndarray) -> float:
    l0 = left - float(np.mean(left))
    r0 = right - float(np.mean(right))
    denom = math.sqrt(float(np.sum(l0 * l0)) * float(np.sum(r0 * r0)))
    if denom <= 1e-24:
        return 0.0
    return float(np.clip(float(np.sum(l0 * r0)) / denom, -1.0, 1.0))


def _band_powers(x: np.ndarray, sample_rate: int) -> dict[str, float]:
    """Mean-square energy in each of AUDIO_BANDS (by Parseval's theorem, sums to mean(x**2))."""
    frames, channels = x.shape
    spectrum = np.sum(np.abs(np.fft.rfft(x, axis=0)) ** 2, axis=1) / (
        float(frames) * float(frames) * float(channels)
    )
    if frames > 2:
        stop = -1 if frames % 2 == 0 else None
        spectrum[1:stop] *= 2.0
    hz = np.fft.rfftfreq(frames, 1.0 / sample_rate)
    powers: dict[str, float] = {}
    for name, lo, hi in AUDIO_BANDS:
        mask = (hz >= lo) if hi is None else ((hz >= lo) & (hz < hi))
        powers[name] = float(spectrum[mask].sum())
    return powers


def _low_overlap(
    xa: np.ndarray,
    a_rate: int,
    xb: np.ndarray,
    b_rate: int,
) -> tuple[float | None, float | None]:
    """Cosine similarity and start of the window contributing most to the dot product."""
    import scipy.signal

    shared = min(len(xa) / a_rate, len(xb) / b_rate)
    n_windows = int(shared / _ENVELOPE_SECONDS)
    if n_windows < 1 or a_rate <= 300 or b_rate <= 300:
        return None, None
    envelopes: list[np.ndarray] = []
    for arr, rate in ((xa, a_rate), (xb, b_rate)):
        end = min(len(arr), round(n_windows * _ENVELOPE_SECONDS * rate))
        if end < n_windows:
            return None, None
        sos = scipy.signal.butter(4, [20.0, 150.0], btype="bandpass", fs=rate, output="sos")
        low = scipy.signal.sosfilt(sos, arr[:end], axis=0)
        ms = np.mean(low**2, axis=1)
        low_rms = math.sqrt(float(np.mean(ms)))
        if low_rms <= 0.0 or 20.0 * math.log10(low_rms) <= SILENCE_LUFS:
            return 0.0, None
        edges = np.round(np.linspace(0, len(ms), n_windows + 1)).astype(int)
        envelopes.append(np.sqrt(np.add.reduceat(ms, edges[:-1]) / np.maximum(np.diff(edges), 1)))
    env_a, env_b = envelopes
    denom = float(np.linalg.norm(env_a) * np.linalg.norm(env_b))
    product = env_a * env_b
    if denom <= 0.0 or not product.any():
        return 0.0, None
    return min(1.0, float(product.sum() / denom)), int(product.argmax()) * _ENVELOPE_SECONDS
