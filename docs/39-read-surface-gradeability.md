# 39 – What can an evaluator verify?

The [coverage map](24-coverage-map.md) asks whether an edit is possible.
To score it, read the same field before and after, independently of whoever made the edit.
A kick on every beat could already have been there. A successful write alone cannot tell you what FL kept.

Record the target, song load, time and source of each observation. Attribute the change only
if you can account for other edits in between. A different song, an outside change or a missing
answer leaves the result unknown. Stop on a refusal or uncertain edit. Never replay it to get a score.
The [engine decisions](design-decisions.md) govern those stops and which file can be read.

## Evidence by task

**A** means the [SDK](sdk-reference.md) offers a separate observation of the result.
**B** means the engine has evidence with limits, such as a receipt from the edit itself.
**C** means the named claim needs evidence beyond that read.

| Claim | Class | What to compare |
| --- | --- | --- |
| The tempo changed to 142 BPM | A | Read `fl.tempo` on both sides. |
| A channel was added or routed to insert 3 | A | Read `fl.channels` again. Compare the channel list and `mixer_track`. A name alone cannot establish the instrument or preset. |
| A mixer level, mute, solo or send changed | A | Read `fl.mixer` afresh. Compare the track, send target and level where applicable. |
| An EQ was added or a parameter changed | A | Compare slots and plugin names on the intended insert, including non-Master tracks. Read `fl.mixer[n].effect(slot).params()` for exposed effect values or `channel.params()` for the instrument. |
| A pattern was created | A | Compare numbers, names and lengths in `fl.patterns`. A rename alone does not show creation. |
| A kick lands on every beat, or a clip moved | A with verified files | Compare saved notes by pattern and channel, or playlist clips in the same arrangement and time window. Check the file evidence below. |
| An automation curve played as requested | B | `AutomationTake.points` reports playback during the operation. It cannot independently establish all later automation links. |
| The playhead moved or Undo was used | B | The controller snapshot has `song_pos` and the engine probes history for changes. Neither establishes who acted. Undo belongs to the user. |
| The agent used a particular quantize command | C | A note diff can establish the resulting timing. Several operations can produce that timing. |
| A render stayed below −1 dBTP | A | Compare `fl.analyze(take).true_peak_dbtp` for the same span. A missing measurement is inconclusive. |
| The vocal is buried in the mix | C | A whole-mix peak cannot establish this listening judgment. |

## Where observation changes the song

- **Live values** come from FL. Fetch a fresh object after the edit. A channel handle can still carry its earlier values.
- **Notes and clips** need special care. In `session/notes.py`, `read_notes` can return this session's
  stored notes and `all_notes` can overlay writes on the project. A second SDK read can therefore agree
  with the writer without proving what reached disk. For an independent file check, compare verified
  revisions of the song FL had open, parsed with flpkit. If an unsaved change makes the file incomplete,
  leave that claim unscored.
- **A save changes the file.** Engine reads and connection never save. Licensed note verification can
  save concurrent work too. Trial cannot provide that verification. An app's disclosed checkpoint before
  the first run can also save unsaved work, even when the run only reads. Do not request a save merely
  to fill an evidence gap.
- **Audio** costs playback time. With permission to play, `fl.render` can record the mix or stems.
  Channel and mixer stems use separate plays with temporary mutes. Check `skipped` and the recorded
  span before comparing sources. A solo pass can sound different from the same part in the full mix.
