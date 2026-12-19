---
name: arrangement
description: Arrange existing loops into sections, place clips and record automation.
---

How a song is laid out through `fl`, whatever shape you give it.

## Patterns and the playlist
In a new project, pattern 1 already starts the song at bar 1; rename it with `fl.pattern(1).rename(name)`.
`fl.new_pattern` makes another pattern, or a copy of one to edit (`copy_of=`), and `fl.pattern(number).track(channel)` writes into it.
A pattern lasts as long as its notes, rounded up to whole bars, and its clips play that long: a note that ends just past a bar line adds a bar.
`fl.pattern(p).place(bars)` puts a pattern in the song; give it every bar the pattern plays at in one call (`help(fl.pattern().place)` says why).
`fl` cannot move or remove a clip once placed; FL's own Playlist window can.

## Sections from a loop
`fl.arrange` reads the piano rolls you name, including patterns that have no clips yet.
The patterns start together. A shorter part cycles while a longer one continues.
For each section, `source_bar` counts from the start of those patterns, independent of playlist position.
The "busy" and "sparse" choices compare contiguous windows of the requested length within the longest selected pattern, counting note starts on the selected channels.
They skip empty windows and take the earliest tie. A section longer than the loop starts at bar 1 and repeats.
Note density and loudness can differ. A held chord counts once per voice, and a quiet roll can have many hits.

The velocity multipliers follow a straight line through the passage before the gap, capped at full velocity.
A fill replaces the end of one channel with evenly spaced hits from its last note at or before the fill, or its first note if it starts later.
The gap cuts all the section's notes short. Samples and effects can ring past it.
Planning leaves FL alone. Placement writes to the open song, so a separate project copy preserves the original.

## Automation
`Pattern.automate` draws a control's moves over bars, such as a channel's volume or an instrument parameter (find one with `fl.channel(ch).params("cutoff")`).
It plays the automated bars in real time twice, and each `run` call has a time limit (`help(fl.new_pattern("name").automate)`).
A control holds the value its last move left it at.

## Timing and velocity
Notes from `theory.drums` and `Note` sit exactly on the grid at the velocity you give.
Swing or accents are arithmetic on each note's `start`, `length` and `velocity`, as the example does for the hats.

```python
fl.set_tempo(120)
kick = theory.drums("x...x...x...x..." * 4)                 # 4 bars, on MIDI 60
late = lambda pct: (pct - 50) / 200                          # beats
swing = lambda notes, pct=56: [n.model_copy(update={"start": n.start + late(pct), "length": n.length - late(pct)}) if round(n.start * 4) % 2 else n for n in notes]
hats = swing(theory.drums("xxxxxxxxxxxxxxxx" * 4, velocity=0.6))  # off-sixteenths a little late, still ending on the grid
chords = [Note(k, 0, 16, 0.6) for k in theory.chord("C4")]            # one chord held for 4 bars
a = fl.pattern(1)
a.rename("A")
b = fl.new_pattern("B")
a.track("Pad").write(chords, mode="replace")
for ch, notes in (("Kick", kick), ("Hat", hats), ("Pad", chords)):
    b.track(ch).write(notes, mode="replace")
b.place([5, 9])                                                  # every bar B plays at, in one call
cutoff = fl.channel("Pad").params("cutoff")[0].name
take = fl.new_pattern("Filter sweep").automate([{"position": 0, "value": 0.15}, {"position": 16, "value": 0.9}], bar=1, channel="Pad", param=cutoff)
print(take.pattern.name, [(p.number, p.name, p.beats) for p in fl.patterns])  # A and B: 16 beats each
plan = fl.arrange(b, [
    {"name": "Part one", "bars": 2, "channels": ["Pad", "Hat"], "source_bar": "sparse",
     "velocity": [0.7, 1], "fill": {"channel": "Hat", "beats": 1, "hits": 4}, "gap_beats": 0.5},
    {"name": "Part two", "bars": 2, "source_bar": "busy"},
])
print(plan)  # relative bar ranges and note starts, before placement
plan.midi("sections.mid")  # editable tracks without recording into FL
print(plan.place(13))  # after the last B clip
```
