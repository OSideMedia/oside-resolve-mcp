# oside-resolve-mcp

The OSIDE studio → DaVinci Resolve bridge. A small, deterministic MCP server
(Python, stdio, local only) that turns an `oside-davinci/v1` (or, since 0.9.0,
`v1.1`: selected portions and provisional footage) export package into
a Resolve project — and, since 0.7.0, lays a spotted SFX pass onto an
existing timeline. Five modules: `resolve_api.py` (the Resolve surface),
`handoff.py` (the pure half — plan and gate, no Resolve imports), `sfx.py` (the
pure half of `place_sfx` — plan, spans, export diff), `server.py` (the MCP
tools), `pipeline.py` (the whole handoff as one command).

Product detail lives in `README.md`; what changed and why in `CHANGELOG.md`.

## Commands

```bash
.venv/bin/python tests/test_handoff.py      # the self-test — no Resolve, no pytest
.venv/bin/python pipeline.py <manifest.json> --dry-run --name NAME   # touches nothing
```

## What this is NOT

Not general Resolve remote control — **Blackmagic ships its own MCP server**
since Studio 21.1, inside the app bundle at
`DaVinci Resolve.app/Contents/Applications/ResolveMCP`. That is where general
control belongs now: arbitrary `run_script`, plus `search_scripting_api` /
`get_scripting_api` / `get_whats_new`, version-matched to the Resolve actually
running and therefore the OWNING source for call shapes. **A fixed pipeline
gets fixed tools so it runs identically every time.** Twelve tools, two
recipes (see "Decided" for the second). Every proposal to add a tool "while
we're here" is answered by that sentence.

**It does not make this server redundant, and it is not a safe substitute for
it.** Its `run_script` makes every mistake in the ANTI-PATTERNS below available
fresh, and its stubs document NONE of them — a type signature cannot express a
lie, and `AppendToTimeline`'s stub still promises "the list of appended
timelineItems" over a silent drop. It also has no gate: the 2026-09-08 VO-lane
defect was caught by `verify_import` refusing to call the build a success, which
is the part a general tool cannot give you. Use it for API lookup, the changelog
past your training cutoff, and ad-hoc READ-ONLY probing; while a handoff runs,
treat it as read-only — two writers, one Resolve, and `run_script_unsafe` has
filesystem and process access with no contract.

[samuelgursky/davinci-resolve-mcp][sg] (MIT) predates both; its connection
pattern informed `resolve_api.py` and it is credited in the README.

Never deletes. Never overwrites a project or timeline name. Never renders —
renders are user-triggered in Resolve. Nothing listens on a network.

[sg]: https://github.com/samuelgursky/davinci-resolve-mcp

## ANTI-PATTERNS — each of these was paid for

Every line below was bought with a council audit or a live walk against Resolve
Studio 21.0.4.5. They are here because each one looks *wrong* to a reader coming
in fresh, and the obvious-looking "fix" is the bug. **Do not quietly correct any
of them. If one looks wrong, say so and leave it.**

1. **`SetCurrentTimeline` takes a Timeline OBJECT, never a name.** The vendor
   reference is explicit and a string returns `False` (measured). Passing a name
   is a no-op, and the build then appends into whatever timeline was current —
   the templates ship with `YT` and `YT Shorts`, so that is a template timeline.
   Do not "simplify" it back to a string because a name reads better.

2. **Never trust `AppendToTimeline`'s TRUTHINESS.** `bool(r)` and `len(r)` are
   worthless: on an occupied `recordFrame` it returns a one-element list in
   every case, and does one of THREE things (re-measured on Studio 21.1.0.14,
   2026-09-08, three-cell design with a positive and a negative control):
     - occupied by the shot clips' EMBEDDED audio -> places NOTHING, and the
       returned proxy is NULL: `GetName()`, `GetStart()`, `GetDuration()`,
       `GetUniqueId()` all answer `None`.
     - occupied on a plain audio track -> places at the track TAIL, TRUNCATED
       to about `min(recordFrame, clipLength)` frames. Replicated 6x. The proxy
       is live and HONEST here: it reports the real, wrong start and duration.
     - free frame -> correct, proxy reports the asked frame and full length.
   So a drop IS distinguishable from a placement -- by interrogating
   `r[0].GetStart()`, never by testing the list. `append_audio` re-reads the
   track after every append and judges placement by what appeared. **Keep the
   re-read.** It holds on both 21.0.4.5 and 21.1, the proxy behaviour is
   measured on 21.1 only, and swapping a working defence for a newer one buys
   nothing. The truncation mode is why the gate now asserts VO DURATION and not
   just the start frame.

3. **Resolve collisions from ONE read; never retry writes.** `first_free_frame`
   searches a marker set read once. A loop that calls `AddMarker` until one
   "succeeds" is the shape that turns a repeated call into a pile of markers.

4. **`AddMarker`'s return IS reliable** — False on an occupied frame, True on a
   free one, including past the end of the timeline. An earlier comment here
   claimed a measured false-negative; that was a harness bug (a dict
   comprehension calling `apply_look` once per key), not Resolve. Do not
   re-introduce a workaround for a defect that does not exist.

5. **The save is the verification boundary.** Placements from an errored append
   are visible to every in-session read and are discarded by the save. A witness
   read from the same unsaved state as the thing it checks cannot contradict it.
   `pipeline.py` saves between build and verify. Do not move `verify_import`
   before `save_project` to "fail faster".

6. **`SaveProject` on `Untitled Project` blocks FOREVER headless.** The guard on
   the project name is not defensive noise.

7. **Clip frames FLOOR, and a mismatched source rate conforms by DURATION.**
   A 5.041667s/24fps source is 120 frames on 23.976 and 302 on 60 — rounding
   gives 121/303 and drifts a frame per clip. `seconds_to_clip_frames` floors on
   purpose; `seconds_to_frames` still rounds, and that asymmetry is deliberate
   (shaving a frame off every spoken line is the wrong direction for a marker).

8. **A marker on the wrong picture is worse than no marker.** Both cue and
   text-task rows carry a `limit` (the first frame past their own clip) and are
   REPORTED as skipped rather than nudged onto the next shot. The acceptance
   gate scores them against what the build *intended* to place, not against the
   raw CSV row count — a deliberate skip is a correct outcome, not a failure.

9. **There is no `GetCDL`.** `apply_look(verify=True)` reads the grade back out
   of a `Timeline.Export` EDL+CDL. That export carries no clip names — every
   event's reel is `AX` — so events match V1 items BY POSITION. `EXPORT_ALE_CDL`
   does not help: measured, it returns `True` and writes a zero-byte file.
   Check export SIZE, not existence.

10. **Narration is MONO by decision; stereo is for SFX and music.**
    `AddTrack("audio")` defaults to mono *silently*, so the subtype is requested
    explicitly and read back. Do not drop the argument because the default
    already matches — that is the accident, not the intent.

11. **The test fake implements the VENDOR contract, not our code.** It once
    accepted a string for `SetCurrentTimeline` because our code passed one,
    which is precisely why that bug survived every green run. When a fake and
    the vendor reference disagree, the fake is wrong.

## How to change this repo safely

- **Prove it red.** Every fix carries a test that FAILS against the pre-fix
  module — restore the old file, watch it fail, restore the fix. An assertion
  nobody has seen fail is a claim, not a check.
- **A guard is only as good as what it is allowed to see.** Before adding a
  check, ask whether its subject exists in the harness. The 0.5.0 import check
  was written against a fake with no `ImportMedia` at all.
- **Facts about Resolve get a date and a version.** "Measured 2026-08-25 on
  21.0.4.5" is the format. A vendor claim you have not reproduced is not a fact
  — say whose claim it is. A fabricated quirk in a comment outlives the session
  that invented it.
- The authority on the API is on this machine, in
  `/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/`.
  On 21.0.x that was `README.txt` (~1150 lines); **21.1.1 ships `README.md`
  (628 lines, mostly deprecations) plus `DaVinciResolveScript.pyi` (2848 lines,
  the signatures)** and no `README.txt` [checked 2026-10-25]. Older comments
  here still cite `README.txt` line numbers — they quote the 21.0 file. Probe
  the stubs before guessing, and prefer them to any third-party docstring.

## Decided, with the reason — do not reopen without arguing against it

- **A1 carries the shot's own audio, and that is intentional** [decided
  2026-08-25]. `mediaType: 1` on the V1 append would leave A1 empty (measured),
  and we deliberately do not use it. Seedance generates audio and video in one
  pass, and OSIDE *directs* it: `lib/prompter/audio.ts` emits an
  `Audio: / Dialogue: / Voices:` block with per-second lip-sync timing, gated by
  `check-voice-lock`. The audio on A1 is the performance the director specified
  and paid for. Stripping it would discard generated dialogue and its lip-sync
  on every handoff.

  **The trap that nearly caused this to be "fixed":** OSIDE's b-roll intake
  strips audio by default — "b-roll must be silent, the edit owns sound" — and
  that rule looks like it should generalise. It does not. B-roll is stock
  footage carrying BGM nobody asked for; these are the film's own shots. Same
  mechanism, opposite intent. Narration rides its own track because it is
  *separate work*, not because A1 is "taken".

- **`place_sfx` and `snapshot_timeline` are the second recipe, by the owner's
  call** [decided 2026-10-25]. The first SFX pass on a finished explainer was
  laid by hand through Blackmagic's `run_script`, with this repo's defences
  re-typed into each script: one collision read before any write, a re-read
  after every append, an OTIO export before and after to prove no other track
  moved. That is exactly the "mistakes available fresh" case above, so the
  defences became a fixed tool. Scope is deliberately narrow: ONE existing
  audio track of the CURRENT timeline, existing bin, never creates tracks or
  bins, never extends the timeline, never saves, never deletes a stray it laid
  (it reports it). Its one write outside Resolve is the plan's own ledger,
  `<plan>.placed.json`, beside the plan — the memory that keeps a pass the
  editor deleted whole from coming back. Widening any of those reopens this
  decision.

## Open product calls

- **Clip-level markers.** `TimelineItem.AddMarker` is clip-relative and travels
  with the clip through trims; ours sit at absolute timeline frames and go stale
  the moment an editor ripples. Decided 2026-08-24 to keep timeline markers;
  revisit if drift after trimming actually bites.
