---
name: chops
description: Sampling, chopping a kit, matching groove and transcribing a melody to MIDI.
---

`take = fl.sample(path)` opens a recording once.
The same methods work on a voice memo, a library sample or the WAV from an online search in `fl.guide("sounds")`.
For a mix, `fl.separate` gives a WAV each for vocals, drums, bass and other sounds.

- `take.profile()` estimates tempo and key and locates attacks in seconds.
  For a known tempo, passing it aligns the bar measurements to the start of the recording.
  Changes in the energy of different bands and the number of hits can help locate transitions.
  `fl.guide("listening")` covers comparing two mixes.
- `take.notes(fl.tempo)` returns notes for a single melody.
  They fit `pattern.track(channel).write` directly.
  A sample plays its original pitch on C4, so for a sample pitched at MIDI 57, `theory.transpose(notes, 60 - 57)` puts the performance in the recorded register.
- `drums.groove(source_bpm)` gives the detected hits in beats, including leading rests.
  Passing existing notes as the second argument moves their timing toward the source groove.
  A repeating cycle starts on the recording's first frame.
- `take.edit(trim=True)` removes silence at the edges of a hit.
  For a loop, leaving that space preserves its downbeat.
  A pitched slice can sustain with loop, attack and release.
  Custom edits can use NumPy on a copy of `take.data` and soundfile to write at `take.rate`.
- `take.chop()` gives a list of paths.
  Each chosen slice can play from its own `fl.channels.add(path)` sampler.
  `fl.playlist.place` puts a WAV on the playlist directly.

```python
vocal = fl.sounds("vocal chop", kind="sample", limit=1)[0]
take = fl.sample(vocal)
pads = take.chop(count=4)
piece = fl.sample(pads[0]).edit(reverse=True, release=0.01)
bank = fl.collect_samples({"forward": pads[0], "backward": piece})
print(bank.files, bank.missing)
```
