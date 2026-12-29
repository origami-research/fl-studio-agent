# Adding the Bridge to an open song

Question: can the Bridge be added to the song a producer already has open, without a manual step, a dialog or losing unsaved work?

Answer: yes. FL adds an effect when its own executable (Windows) or application (macOS) is asked to open that effect's `.fst` preset. The request goes to the running FL.

## Method

`FL MCP Bridge.fst` was saved by FL itself and is 117 bytes. A hand-made preset with other bytes was ignored, so `session/attach.py` keeps FL's exact bytes.

| FL Studio | Result |
|---|---|
| Trial 26.1.6.5639, Windows | Added to the first free Master slot in 1 to 2 s, same process, no dialog, unsaved work kept |
| Trial 26.2.3.5893, Windows | Same |
| Producer Edition 26.1.5.5384, macOS | Same, 1.2 s, FL did not come to the front |

## Limits

- FL ignores the request while it loads a song. The engine waits for the controller to answer, sends it once and reads the mixer back. Nothing shows that FL has ignored one, so it is never sent again.
- Every request adds another Bridge. The engine therefore reads the mixer first and holds one lock shared by all its processes.
- With all 10 Master slots in use, 26.1.6 showed an error dialog and 26.2.3 put the effect elsewhere. The engine reads the slots first and refuses.
- The Bridge goes into the first free slot. Master effects after it, such as a limiter in slot 9, are not heard in what the engine records.
- Not tested: FL Studio versions other than these three.
