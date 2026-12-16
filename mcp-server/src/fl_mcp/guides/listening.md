---
name: listening
description: Measuring renders and audio files in code, and reading spectrograms.
---

Rendering to a WAV lets code measure levels, balance, stereo phase and bar-by-bar energy directly, or compute anything else from the samples.

`fl.analyze` measures a render, a workspace audio file or a library sample:

- Integrated loudness (`pyloudnorm`, BS.1770 LUFS) and 4x-oversampled true peak (dBTP, catching clipping between samples that a raw sample peak misses).
- Crest factor (true peak minus RMS) and stereo correlation, both full-band and below 120 Hz (where negative values show out-of-phase low end that cancels in mono).
- Energy shares across six spectral bands from sub to high, and per-bar loudness for each four-beat bar when the tempo is known (taken automatically from a render).

`fl.compare` measures the difference from one audio source to another (loudness in LU, true peak in dB, and per-band energy change in dB) plus `low_overlap`, how much two parts overlap in time between 20 and 150 Hz.

A render plays in real time, so a few bars or one channel alone (`solo=`) costs less than the whole song; `fl.meters` takes seconds and says which channels sound.
To check what one part adds or how an edit changed the mix, render the same bars before and after (or with `mute=` or `stems=`) and pass both to `fl.compare`.
`fl.read_wav` returns the raw float samples and sample rate of a render, workspace file or library sample for custom calculations and plots.
Numbers are cheap to read; a picture costs tokens, but a spectrogram shows time and frequency together.

Reading a spectrogram: time runs left to right, pitch bottom to top, brightness is energy.
A kick shows as short vertical stripes low down, hats as specks high up, held notes as horizontal bands.
Silence where a part should be playing means it is muted, has no notes there, or never loaded.

```python
import numpy as np, matplotlib.pyplot as plt

# a few bars to measure; in a session, the song you wrote
fl.pattern().track("Kick").write(theory.drums("x...x...x...x..." * 4), mode="replace")
fl.pattern().track("Bass").write([Note(45, b * 4, 3.5, 0.8) for b in range(4)], mode="replace")
wav = fl.render("mix.wav", bars=4)
report = fl.analyze(wav)
print(report)

# two stems over the same bars, compared for balance and low-end time overlap
kick, bass = fl.render("stems.wav", bars=2, stems=["Kick", "Bass"])
print(fl.compare(kick, bass))

# raw samples for a spectrogram with bar lines
x, sr = fl.read_wav(wav)
plt.figure(); plt.specgram(x.mean(axis=1), Fs=sr, NFFT=4096, cmap="magma")
for t in np.arange(0, wav.span.seconds, 240 / wav.span.tempo_bpm):
    plt.axvline(t, c="w", lw=0.5)
```
