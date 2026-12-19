---
name: sounds
description: Finding local sounds and online sound effects, hearing and loading them.
---

`fl.sounds` searches FL's stock samples and instrument presets and the CC0 packs by a plain description of how something sounds, such as "punchy dry kick" or "warm pad with a slow attack", best match first.
To find sounds like one you already have, pass it as `like=` (a library sound, or a WAV you rendered or chopped).

For an online effect by name, `hits = fl.search_sfx("door knock")` lists candidates without fetching audio.
For field recordings, `provider="commons"` searches Wikimedia Commons.
The source page can help check attribution and usage terms.
If the first result fits, `path = hits[0].download()` gets its WAV for listening or editing as in `fl.guide("chops")`.
For several effects in one beat, `channel = fl.channels.add(path)` gives each WAV its own sampler.
Writing the hits to `pattern.track(channel.index)` in the same pattern keeps the original instruments' notes intact.

To compare candidates in context, one short `backing = fl.render("bed.wav", bars=2, mute=[channel.index])` leaves space for the old part.
`fl.preview_samples(backing, choices, notes)` tries each sample on the same notes without touching the song.
The preview's index selects the original item in choices.
The default ranking favors parts with less overlap in time and frequency.
Passing a reference hit instead favors a similar balance of frequency bands.
`fl.replace_samples` swaps chosen sounds on existing sampler channels.
`fl.collect_samples` keeps labeled favorites and their sources together, or lists missing samples when collecting a saved song.
A bank lasts as long as its workspace unless its folder is kept and supplied again to `fl.open_bank`.

A sound's name says little about how it sounds, so listening to a few candidates can help:

- Read a sample with `fl.read_wav`.
- Play a preset with `fl.audition`, which renders it alone and puts the song back.
- Each Sound also carries measurements (`decay`, `brightness`, `low`, `high`, `pitch`) to compare without listening.

Load a choice with `fl.channel(c).load` for a sample or `fl.channel(c).load` for an instrument preset.
A Sound's `pitch` is its MIDI note, so on a sampler `60 + wanted - pitch` plays the note you want (`help(fl.channel(0).load)` says why); a loop's `bpm` is its tempo, which `fl.playlist.place` fits to the song for you; to change the sample itself, see `fl.guide("chops")`.

```python
import numpy as np

def brightness(x, sr):
    spectrum = np.abs(np.fft.rfft(x.mean(axis=1)))
    return float((np.fft.rfftfreq(len(x), 1 / sr) * spectrum).sum() / spectrum.sum())

pads = fl.sounds("warm pad with a slow attack", kind="preset", limit=3)
heard = {p.path: brightness(*fl.read_wav(fl.audition(p))) for p in pads}
warmest = min(pads, key=lambda p: heard[p.path])
print(fl.channel("Pad").load(warmest).name)

kicks = fl.sounds("punchy dry kick", kind="sample", limit=3)
shortest = min(kicks, key=lambda k: k.decay if k.decay is not None else float("inf"))  # None: not measured
x, sr = fl.read_wav(shortest)  # a sample needs no audition
print(fl.channel("Kick").load(shortest).name, f"{len(x) / sr:.2f} s")
```
