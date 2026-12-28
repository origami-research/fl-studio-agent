# Master plan

This is the current executable plan. Older dated plan docs were collapsed into this page plus the living [coverage map](24-coverage-map.md) and the durable [capability acquisition model](33-capability-acquisition-model.md).

## Current state

The generic foundation has landed: flag-free routing, session package split, capability profile, RTTI scraper, bridge bulkhead, UDP/spool transport, and provenance tags. The remaining work is no longer "find the architecture"; it is to finish the highest-care capabilities through the reusable engines.

Confirmed shape:

- Bridge writes notes live at FL's current pattern and selected channel. The server selects and confirms the target pattern, then the channel, before each write. The Bridge never names the pattern, because FL would then select the channel stored with that pattern.
- Note-content reads stay file-based; host calls do not provide a note readback getter.
- FL push callbacks cover transport, position, focus/selection, context, and routing. Score edits require poll-and-diff.
- Automation is written live as pattern automation by `Pattern.automate`; the file-lane edit of an existing automation clip was removed on 2026-11-09. Creating a new automation clip with a target link still needs an FL-authored minimal pair.
- Mixer routing, effect chains, instruments, presets, and samples remain Tier 2/3 gaps tracked in docs/24.

## Invariants

- Classify every new capability through docs/33 before choosing work.
- Ship one canonical path and delete the superseded one in the same PR.
- Decide what FL can do by capability evidence, never by feature flags.
- Verify boundaries by readback: live FL when possible, then byte invariants, then oracle.
- Keep version-specific facts in the profile or derived from data. Hardcoded fallback values must be warned fallbacks.
- Keep each capability readable through the [reading guide](READING_GUIDE.md): one feature file plus one pipeline.

## Work queue

| Priority | Work | Engine | Gate |
|---|---|---|---|
| P0 | Bridge pre-warm and V3 live promotion | Transport + bridge | first write uses the Bridge or is refused; fatal ids stay quarantined |
| P1 | Refuse to replace notes the user changed since they were read | Session + codec | a user edit nobody has read is never replaced |
| P1 | Capability provenance coverage | Provenance | every public capability has a current tag; stale tags fail the gate |
| P2 | One-command discovery and profile auto-update | Discovery | static scrape -> live passes -> profile/report/diff, crash-resumable |
| P2 | Automation new-clip creation | Codec + RE harness | FL-authored one-action pair, writer, save/reparse equality |
| P2 | Mixer routing and effect-chain evidence | Codec or discovery, chosen by docs/33 | checked-in baseline/changed pair or safe host-call verdict |
| P3 | Instruments, presets, samples, lifecycle operations | Codec or discovery, chosen by docs/33 | no public writer until evidence reaches the docs/23 ladder |

The merge bar is CI plus the relevant live gates ([gate.md](gate.md), [RUNBOOK_E2E](../RUNBOOK_E2E.md)).

## Canonical doc set

The doc map, with each page's status, is [docs/README](README.md).
