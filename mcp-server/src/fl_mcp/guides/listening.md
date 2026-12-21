---
name: listening
description: Check an edit, compare a reference, attach WAV excerpts and inspect spectra.
---

`fl.listen(take, before=original, reference=target)` measures an edit against an earlier recording and a reference.
Either comparison is optional.
Use aligned takes of equal length for an edit.
The same `start` and `seconds` apply to every input.
A Render excludes the capture tail, while its path includes the whole file.

The level gap is in LU.
Band distance is the fraction of total energy that would have to change bands to match the other recording.
Turning up all bands equally leaves this distance unchanged.
The largest changes in band share are in percentage points (pp).
Neither measure determines musical preference.
For aligned versions with the same sample rate and channels, `change_at` locates the strongest quarter second of the level-matched waveform difference.
Timing and phase shifts also contribute to this difference.
The position is in seconds from the beginning of the recording.

For clients that accept MCP audio, `fl.listen(take, before=original, start=0, seconds=3, attach=True)` also sends WAVs to the client.
Each run can send up to three clips of at most 10 seconds and 2 MiB each.
When every excerpt has measurable loudness, the clips are matched by attenuation.
Otherwise each clip keeps its own level up to the peak ceiling.
The report measures the unmodified audio.
The default sends measurements alone.

`fl.analyze` measures a render, a workspace audio file or a library sample:

- Integrated loudness (`pyloudnorm`, BS.1770 LUFS) and 4x-oversampled true peak (dBTP, catching clipping between samples that a raw sample peak misses).
- Crest factor (true peak minus RMS) and stereo correlation, both full-band and below 120 Hz (where negative values show out-of-phase low end that cancels in mono).
- Energy shares across six spectral bands from sub to high, and per-bar loudness for each four-beat bar when the tempo is known (taken automatically from a render).

`fl.compare` measures the difference from one audio source to another (loudness in LU, true peak in dB, and per-band energy change in dB) plus `low_overlap`, how much two parts overlap in time between 20 and 150 Hz.
For aligned stems, `low_overlap_at` locates the strongest joint low end, which can be intentional.
Both that and a report's `peak_at` are seconds into the recording, so an event at time t falls at beat t × tempo / 60 from the render's start.

`fl.level_match` makes copies for comparing takes without the louder one getting an advantage.
A pair of renders from before and inside `fl.draft()` can be compared after the draft has been undone.
For example, a temporary fader move can be auditioned this way, then applied again if chosen.
The draft has the same limits as `fl.undo`, so adding channels or effects inside it can prevent rollback.
For songs with different arrangements, comparable passages or corresponding stems from `fl.separate` give a more specific comparison than two whole songs.
`fl.match_reference` compares the share of energy in each band, so turning the whole reference up leaves the EQ unchanged.
The result's `after_db` measures the remaining differences, including movement in neighboring bands.
The preview is a new file, so the original project and the source parts remain editable.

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
dip = fl.duck(bass, kick, depth_db=4, attack_ms=5, release_ms=120)
print(dip.before, dip.after, fl.compare(kick, dip.stem))

# An earlier mix as the reference for one band of a temporary fader edit
with fl.draft():
    part = fl.channel("Bass")
    part.set_levels(volume=part.volume * 0.8)
    edit = fl.render("edit.wav", bars=4)
print(fl.listen(edit, before=wav))
preview = fl.match_reference(edit, wav, max_db=3, bands=["bass"])
print(fl.listen(preview.after, before=preview.before, reference=preview.reference))

# raw samples for a spectrogram with bar lines
x, sr = fl.read_wav(wav)
plt.figure(); plt.specgram(x.mean(axis=1), Fs=sr, NFFT=4096, cmap="magma")
for t in np.arange(0, wav.span.seconds, 240 / wav.span.tempo_bpm):
    plt.axvline(t, c="w", lw=0.5)
```
