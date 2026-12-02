# ============================================================================
# resolve_api.py — thin wrapper over the DaVinci Resolve scripting API.
#
# Connection bootstrapping follows the standard macOS layout (the same pattern
# samuelgursky/davinci-resolve-mcp uses — MIT, credited in README). Resolve
# Studio must be RUNNING with Preferences → System → General →
# "External scripting using" = Local.
#
# Guardrails (OSIDE-PLAN-2 Phase 4): this module only CREATES projects and
# ADDS media/timelines. It never deletes, never overwrites an existing
# project, and never touches template projects beyond exporting a .drp copy.
# ============================================================================

import os
import shutil
import sys
import tempfile
import time
import subprocess

RESOLVE_MODULES = (
    "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
)
RESOLVE_APP = "/Applications/DaVinci Resolve/DaVinci Resolve.app"

# Marker vocabulary. Shot markers stay Blue points (the 2026-07 contract);
# dialogue cues are RANGE markers in any other Resolve colour, one colour per
# speaker. Both carry a customData tag so verify_import can tell them apart
# without leaning on colour.
SHOT_MARKER_COLOR = "Blue"
SHOT_TAG = "oside:shot"
# A1 CARRIES THE SHOT'S OWN AUDIO, BY DESIGN — and narration therefore lives on
# ITS OWN track. Both halves of that sentence are decisions, not accidents.
#
# The shot audio is COMMISSIONED. Seedance generates audio and video in one pass,
# and OSIDE directs it: `lib/prompter/audio.ts` is an audio-direction layer that
# emits a `Audio: / Dialogue: / Voices:` block with per-second lip-sync timing,
# gated in production by `check-voice-lock`. So the audio arriving on A1 is the
# performance the director specified and paid for — dialogue, SFX, ambience —
# not junk riding along with the picture.
#
# We append the shot clips as a bare item list, which is what lays that audio on
# A1. `AppendToTimeline` also accepts `mediaType: 1` (video only), which would
# leave A1 empty — measured 2026-08-25. We deliberately do NOT use it here.
# Stripping A1 would discard generated dialogue and its lip-sync on every
# handoff. (The `--keep-audio` inversion in OSIDE's b-roll intake is the OPPOSITE
# case and does not transfer: b-roll is stock footage with BGM nobody asked for,
# where "the edit owns sound" is right. These are the film's own shots.)
#
# Narration is separate work and gets its own track. That separation is what the
# VO lane is for — not a workaround for A1 being "taken". Resolve's
# AppendToTimeline answers a truthy list for an audio clip aimed at an occupied
# A1 frame while placing NOTHING [live walk 2026-08-16], which is why placement
# is judged by re-reading the track.
VO_TRACK_NAME = "VO"
# Pinned takes ride their OWN lane. The spine (a board-wide narration, often as
# long as the whole piece) owns VO and would otherwise swallow every pinned
# frame — the two doors the OSIDE exporter documents genuinely overlap in time
# and cannot share one mono track. Overflow checkerboards: VO PINS, VO PINS 2…
VO_PINS_TRACK_NAME = "VO PINS"
# ponytail: 8 pin lanes, allocated on collision. If a board ever needs more,
# allocate by SPEAKER (the cue colour map already groups them) instead.
MAX_PIN_TRACKS = 8
# Narration is MONO by decision [Peter, 2026-08-25]; stereo is reserved for sound
# effects and music, which this bridge does not lay today. AddTrack("audio")
# defaults to mono silently, so the value below is the difference between an
# intent and an accident.
VO_TRACK_SUBTYPE = "mono"
# THE LOOK LIVES IN ITS OWN COLOUR VERSION [decided 2026-08-25]. SetCDL writes
# node 1 of whatever version is ACTIVE, so writing the bare active version put
# our starting balance in the same slot a colourist grades in. The version is
# left ACTIVE after apply_look, so the film still opens showing the balance
# exactly as it did before — the colourist simply now has a clean Version 1
# underneath, and a name that says which grade is the tool's.
LOOK_VERSION_NAME = "OSIDE base"
CUE_TAG = "oside:cue"
CUE_MARKER_COLORS = (
    "Cyan", "Green", "Yellow", "Red", "Pink", "Purple", "Fuchsia", "Rose",
    "Lavender", "Sky", "Mint", "Lemon", "Sand", "Cocoa", "Cream",
)
# FILM STOCK INTENT — one marker at the head, a note for the colourist and
# nothing else: no node, no LUT, no Film Look Creator. Resolve's palette is
# fully spoken for (Blue = shots, the rest = cue speakers), so the COLOUR is
# not a unique signal here and the customData TAG is what tells them apart —
# the same contract the shot/cue markers already work under.
STOCK_TAG = "oside:stock"
STOCK_MARKER_COLOR = "Cocoa"
# IN-FRAME TEXT — the lettering a shot asked for and the generation deliberately
# did NOT render (2026-08-17, OSIDE v0.160.0). Video models re-spell text between
# takes, so a sign that changes across two shots of one scene is a continuity
# break no re-roll reliably fixes; the studio's answer is to describe the surface,
# leave the words out, and lay the real text as a title over the clip HERE. These
# markers are that worklist, on the timeline where the editor works, one per run
# of text. Same contract as the others: the customData TAG is the signal, not the
# colour (the palette is spoken for).
TEXT_TASK_TAG = "oside:text"
TEXT_TASK_MARKER_COLOR = "Cream"


class ResolveError(RuntimeError):
    pass


def marker_frames(timeline) -> set:
    """Every frame currently carrying a marker, as ints."""
    try:
        return {int(float(k)) for k in (timeline.GetMarkers() or {})}
    except (AttributeError, TypeError, ValueError):
        return set()


def first_free_frame(occupied: set, start, window: int, limit=None):
    """The first frame at or after `start` that no marker holds, searched in a
    SET READ ONCE — never by trying writes until one sticks. None when the
    window (or the clip boundary `limit`) runs out first."""
    for bump in range(window):
        at = int(start) + bump
        if limit is not None and at >= int(limit):
            return None
        if at not in occupied:
            return at
    return None


def add_marker_once(timeline, occupied: set, frame, color, name, note, duration, tag) -> bool:
    """ONE AddMarker attempt at a frame already known to be free, then record it
    as taken in `occupied` so the caller never re-reads to find its next slot.

    Collisions are resolved UP FRONT from a single marker read
    (`first_free_frame`) instead of by trying writes until one sticks. Resolve
    will not resolve a collision for you, so the search belongs in our own
    bookkeeping; and a loop over writes is the shape that turns one surprising
    write into a pile of markers, which is exactly what a stray repeated call
    produced during the 2026-08-24 walk.

    Honest scope note: AddMarker's return value was measured on Resolve 21.0.4.5
    and is RELIABLE — it answers False on an occupied frame and True on a free
    one, including for markers placed past the end of the timeline. An earlier
    version of this docstring claimed a measured false-negative; that was my own
    test harness calling apply_look eight times (a dict comprehension evaluating
    its call once per key), not a Resolve defect. Recorded here because a
    fabricated vendor quirk in a comment outlives the session that invented it.
    """
    at = int(frame)
    try:
        timeline.AddMarker(at, color, name, note, duration, tag)
    except (AttributeError, TypeError, ValueError):
        return False
    occupied.add(at)
    return True


def connect():
    """Return the Resolve app object, or raise ResolveError with a fix hint.
    OSIDE_RESOLVE_OFFLINE=1 in the environment makes this raise without
    looking — the self-test's way of keeping its offline cases offline while a
    real Resolve is running on the same machine."""
    if os.environ.get("OSIDE_RESOLVE_OFFLINE"):
        raise ResolveError("Resolve connection disabled (OSIDE_RESOLVE_OFFLINE is set).")
    if RESOLVE_MODULES not in sys.path:
        sys.path.append(RESOLVE_MODULES)
    os.environ.setdefault("RESOLVE_SCRIPT_API", os.path.dirname(RESOLVE_MODULES))
    os.environ.setdefault(
        "RESOLVE_SCRIPT_LIB", f"{RESOLVE_APP}/Contents/Libraries/Fusion/fusionscript.so"
    )
    try:
        import DaVinciResolveScript as dvr  # noqa: N813
    except ImportError as e:
        raise ResolveError(f"DaVinciResolveScript module not found: {e}") from e
    resolve = dvr.scriptapp("Resolve")
    if resolve is None:
        raise ResolveError(
            "Cannot reach DaVinci Resolve. Is it running, and is Preferences → "
            "System → General → 'External scripting using' set to Local?"
        )
    return resolve


def launch_and_connect(timeout_s: int = 60):
    """Open Resolve if needed, then poll until scripting answers."""
    try:
        return connect()
    except ResolveError:
        pass
    subprocess.run(["open", "-a", RESOLVE_APP], check=True)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        try:
            return connect()
        except ResolveError:
            continue
    raise ResolveError(f"Resolve did not answer scripting within {timeout_s}s of launch.")


def project_manager(resolve):
    pm = resolve.GetProjectManager()
    if pm is None:
        raise ResolveError("GetProjectManager returned nothing — Resolve may still be starting.")
    return pm


def project_names(pm) -> list[str]:
    return list(pm.GetProjectListInCurrentFolder() or [])


def export_project(pm, name: str, drp_path: str) -> None:
    """Export an existing project to a .drp (the template snapshot)."""
    if name not in project_names(pm):
        raise ResolveError(f"No project named {name!r} in the current project library folder.")
    if not pm.ExportProject(name, drp_path):
        raise ResolveError(f"ExportProject failed for {name!r} → {drp_path}")


def create_from_template(pm, drp_path: str, new_name: str):
    """Import a .drp under a NEW name and open it. Refuses to shadow a project."""
    if not os.path.isfile(drp_path):
        raise ResolveError(f"Template file missing: {drp_path}")
    if new_name in project_names(pm):
        raise ResolveError(f"A project named {new_name!r} already exists — pick another name.")
    if not pm.ImportProject(drp_path, new_name):
        raise ResolveError(f"ImportProject failed ({drp_path} as {new_name!r}).")
    project = pm.LoadProject(new_name)
    if project is None:
        raise ResolveError(f"Imported but could not open {new_name!r}.")
    return project


def find_bin(media_pool, name: str):
    """Depth-first search of the media pool for a bin by (case-insensitive) name."""
    root = media_pool.GetRootFolder()
    stack = [root]
    while stack:
        folder = stack.pop()
        if folder.GetName().strip().lower() == name.strip().lower():
            return folder
        stack.extend(folder.GetSubFolderList() or [])
    return None


def ensure_bin(media_pool, name: str):
    """The named bin, created under the root when the template lacks it."""
    found = find_bin(media_pool, name)
    if found is not None:
        return found
    created = media_pool.AddSubFolder(media_pool.GetRootFolder(), name)
    if created is None:
        raise ResolveError(f"Could not create bin {name!r}.")
    return created


def import_into_bin(media_pool, folder, paths: list[str]):
    """Import files into a specific bin; returns the created media pool items."""
    if not media_pool.SetCurrentFolder(folder):
        raise ResolveError(f"Could not enter bin {folder.GetName()!r}.")
    items = media_pool.ImportMedia(paths)
    return items or []


def clips_by_filename(folder) -> dict:
    """filename → MediaPoolItem for every clip in a bin."""
    out = {}
    for clip in folder.GetClipList() or []:
        out[clip.GetName()] = clip
    return out


def clip_file_path(item) -> str | None:
    """A media-pool item's `File Path`, None when it will not say."""
    try:
        path = item.GetClipProperty("File Path")
    except (AttributeError, TypeError):
        return None
    return path if isinstance(path, str) and path else None


def clip_for_path(folder, abs_path: str):
    """The bin's item whose File Path IS this file (both sides resolved), or
    None. A portion's clip is chosen this way, never by name: two files can
    share a basename, and by name the last one listed wins (round 2, Codex
    2026-12-01). An item that will not report its path is never chosen."""
    if folder is None:
        return None
    want = os.path.realpath(abs_path)
    for clip in folder.GetClipList() or []:
        path = clip_file_path(clip)
        if path and os.path.realpath(path) == want:
            return clip
    return None


def build_timeline(project, media_pool, name: str, video_items: list, markers: list[dict]):
    """New timeline named `name`; clips appended in order; one marker per clip.

    markers: [{"name": str, "note": str}] aligned with video_items.
    Returns the timeline. Never touches existing timelines.

    video_items: MediaPoolItems, or (0.9.0) for a shot carrying a portion a
    clip-info dict {"mediaPoolItem", "startFrame", "endFrame"} in the item's
    own frames, endFrame exclusive. A list with no dict is appended exactly as
    before 0.9.0, in ONE bare call — a package without portions builds as it
    always did.
    """
    existing = [
        project.GetTimelineByIndex(i + 1).GetName() for i in range(project.GetTimelineCount())
    ]
    if name in existing:
        raise ResolveError(f"A timeline named {name!r} already exists — pick another name.")
    # a timeline is created in the CURRENT bin — after imports that's VO, so
    # file it where it belongs: the template's TIMELINES bin (root fallback)
    home = find_bin(media_pool, "TIMELINES") or media_pool.GetRootFolder()
    media_pool.SetCurrentFolder(home)
    timeline = media_pool.CreateEmptyTimeline(name)
    if timeline is None:
        raise ResolveError(f"CreateEmptyTimeline failed for {name!r}.")
    # SetCurrentTimeline takes a TIMELINE OBJECT, not a name — Blackmagic's own
    # reference is explicit (Developer/Scripting/README.txt: "SetCurrentTimeline
    # (timeline) --> Bool"). This used to pass `name`, and the call is a no-op on
    # a string: the build then appended into WHATEVER TIMELINE WAS CURRENT, which
    # on a fresh template copy is one of the four timelines the .drp ships with —
    # i.e. it could silently edit a template timeline, the one thing the
    # create-only guardrail exists to forbid. It went unseen because the test
    # fake was written to accept a string [audit 2026-08-24].
    # We already hold the object CreateEmptyTimeline returned; use it, and only
    # fall back to reading current if Resolve refuses the switch.
    if not project.SetCurrentTimeline(timeline):
        current = project.GetCurrentTimeline()
        if current is None or current.GetName() != name:
            raise ResolveError(
                f"Could not make {name!r} the current timeline — refusing to build "
                "into whichever timeline is open instead."
            )
        timeline = current
    if video_items:
        if not any(isinstance(it, dict) for it in video_items):
            if not media_pool.AppendToTimeline(video_items):
                raise ResolveError("AppendToTimeline failed for the video clips.")
        else:
            append_in_order(media_pool, video_items)
    # markers ride the timeline start of each appended clip. Tagged through
    # customData so verify_import can tell a shot marker from a cue marker by
    # something firmer than its colour.
    start = timeline.GetStartFrame()
    track_items = timeline.GetItemListInTrack("video", 1) or []
    # Reconcile before marking: zip() truncates silently, so a Resolve that laid
    # fewer clips than it was handed (an unreadable/offline source) would get
    # markers stamped onto the WRONG pictures and a report claiming success.
    if len(track_items) != len(markers):
        raise ResolveError(
            f"Resolve laid {len(track_items)} clip(s) on V1 but {len(markers)} were sent — "
            f"timeline {name!r} is incomplete; nothing further was written to it."
        )
    occupied = marker_frames(timeline)
    for item, marker in zip(track_items, markers):
        frame = int(item.GetStart()) - int(start)
        if frame in occupied:
            raise ResolveError(
                f"Frame {frame} already carries a marker — refusing to build "
                f"{name!r} over an existing marker set."
            )
        add_marker_once(timeline, occupied, frame, SHOT_MARKER_COLOR, marker["name"],
                        marker.get("note", ""), 1, SHOT_TAG)
    return timeline


def append_in_order(media_pool, video_items: list) -> None:
    """Shot order with portions (0.9.0): each run of whole clips goes as ONE
    bare list, as before, and each portion shot as its own clip-info append.

    The clip-info carries the trim and NOTHING ELSE. No `mediaType`: 1 would
    leave A1 empty (measured 2026-08-25) and the clip's own sound must be
    trimmed WITH its picture (the owner's ruling 6; the decided A1 contract).
    No `recordFrame` / `trackIndex`: the vendor stubs make both optional and
    AppendToTimeline appends at the end, which is where shot order wants it —
    and a recordFrame aimed at a frame the clip's own audio holds is the
    place-nothing mode of anti-pattern 2. UNMEASURED on a live Resolve as of
    0.9.0: that the trimmed clip lands at the V1 tail and its sound is trimmed
    with it. The gate reads both back (`V1 clips follow each other`, `A1 trim`).

    The clip-info append's answer is NOT trusted (anti-pattern 2); the caller
    reconciles the clip count off the track before any marker is written."""
    run: list = []
    for it in list(video_items) + [None]:
        if it is not None and not isinstance(it, dict):
            run.append(it)
            continue
        if run:
            if not media_pool.AppendToTimeline(run):
                raise ResolveError("AppendToTimeline failed for the video clips.")
            run = []
        if it is not None:
            media_pool.AppendToTimeline([it])  # return value NOT trusted


def clip_fps(item) -> float | None:
    """A media-pool item's own rate, None when Resolve will not say."""
    fps = _item_fps(item, 0.0)
    return fps if fps > 0 else None


def clip_has_audio(item) -> bool | None:
    """Does the clip carry its own sound? From the pool's `Type` ("Video +
    Audio", "Video", "Audio"); None when it will not say."""
    try:
        kind = item.GetClipProperty("Type")
    except (AttributeError, TypeError):
        return None
    if not isinstance(kind, str) or not kind:
        return None
    return "audio" in kind.lower()


def add_range_markers(timeline, rows: list[dict]) -> dict:
    """Range markers for dialogue cues — one per scripted line, under its shot.

    rows: [{"frame": int, "duration": int, "color": str, "name": str, "note": str,
            "limit": int | None}]
      frame is TIMELINE-RELATIVE (0 = the timeline's first frame), the same
      reference the shot markers use. `limit` is the first frame PAST this cue's
      own shot — the nudge never crosses it.

    Resolve keys markers by frame — one marker per frame, and AddMarker simply
    answers False when the slot is taken. A cue whose computed frame is already
    occupied (a colliding cue) is nudged forward a few frames before it is
    given up on; a skipped cue is REPORTED, never silently dropped.

    THE NUDGE STOPS AT THE CLIP BOUNDARY. Without `limit` this loop would walk a
    cue onto the NEXT shot and report it `placed` — defeating the boundary guard
    the planner applies, because the guard lives in handoff.py and the transform
    lives here [audit 2026-08-24]. A marker on the wrong picture tells the editor
    the wrong line belongs to this shot, which is worse than no marker.
    """
    # ponytail: 4-frame search window; widen only if cue-dense boards need it
    occupied = marker_frames(timeline)
    placed, skipped = 0, []
    for r in rows:
        frame = r.get("frame")
        if frame is None:
            skipped.append({"name": r["name"],
                            "reason": r.get("reason") or "no frame (shot has no clip on V1)"})
            continue
        at = first_free_frame(occupied, frame, 4, r.get("limit"))
        if at is None:
            skipped.append({"name": r["name"], "frame": frame,
                            "reason": "no free frame inside this shot"})
            continue
        add_marker_once(timeline, occupied, at, r["color"], r["name"], r.get("note", ""),
                        max(1, int(r.get("duration") or 1)), CUE_TAG)
        placed += 1
    return {"placed": placed, "skipped": skipped}


def add_stock_marker(timeline, text: str) -> dict:
    """The film-stock intent, as ONE marker at the head of the timeline.

    A film stock in Resolve is a CREATIVE GRADE, and `apply_look`'s whole
    promise is a starting balance — so the stock never becomes a node, a LUT or
    a Film Look Creator preset. It travels as a note the colourist can read and
    act on, or ignore.

    Frame 0 normally already holds shot 1's Blue marker (Resolve keeps one
    marker per frame and AddMarker just answers False when the slot is taken),
    so this nudges forward a few frames the way the dialogue cues do, and
    REPORTS the frame it landed on. A marker it could not place is reported as
    skipped — never silently dropped.
    """
    # IDEMPOTENT. apply_look is documented as re-runnable ("absolute values, a
    # re-run resets node 1 to the same CDL") and the CDL half is — but the stock
    # marker was not: every run added ANOTHER one, so re-applying a look to a
    # timeline three times left three "Stock intent" markers a few frames apart.
    # Found on the 2026-08-24 walk, when a harness bug called apply_look eight
    # times and six markers piled up at the head of the timeline. The harness bug
    # was mine; the accumulation it exposed is real, and a colourist re-running
    # the look would have hit it [audit 2026-08-24].
    existing = None
    for k, m in (timeline.GetMarkers() or {}).items():
        if (m.get("customData") or "") == STOCK_TAG:
            existing = int(float(k))
            break
    if existing is not None:
        return {"placed": True, "frame": existing, "note": text, "alreadyPresent": True}
    # ponytail: 8-frame search window, same shape as the cue search
    occupied = marker_frames(timeline)
    at = first_free_frame(occupied, 0, 8)
    if at is None:
        return {"placed": False, "reason": "no free frame in 0-7 (all occupied)", "note": text}
    add_marker_once(timeline, occupied, at, STOCK_MARKER_COLOR, "Stock intent", text, 1, STOCK_TAG)
    return {"placed": True, "frame": at, "note": text}


def add_text_task_markers(timeline, rows: list[dict]) -> dict:
    """The in-frame-text worklist — one POINT marker per run of lettering, on
    the shot that asked for it.

    rows: [{"frame": int|None, "name": str, "note": str, "limit": int | None}]
      frame is TIMELINE-RELATIVE, the same reference the shot and cue markers
      use. `limit` is the first frame PAST this task's own clip. A point marker,
      not a range: a title has no duration until the editor gives it one, and
      inventing a length here would be a claim about the cut.

    Nudge-and-report, the same shape as the cue and stock markers, because the
    frames near a shot's head are the contested ones — shot 1's Blue marker sits
    on frame 0 and the dialogue cues cascade from frame 1. A marker that cannot
    find a free slot is REPORTED, never silently dropped.

    THE NUDGE STOPS AT THE CLIP BOUNDARY. text_task_rows refuses to plan a task
    past its own clip; without `limit` this loop walked straight past that
    decision and landed the marker on the next shot anyway, reporting `placed`
    [audit 2026-08-24].
    """
    # ponytail: 12-frame search window — wider than the cues' 4 because text
    # tasks are placed AFTER them and therefore start further into a busy shot.
    occupied = marker_frames(timeline)
    placed, skipped = 0, []
    for r in rows:
        frame = r.get("frame")
        if frame is None:
            skipped.append({"name": r["name"],
                            "reason": r.get("reason") or "no frame (shot has no clip on V1)"})
            continue
        at = first_free_frame(occupied, frame, 12, r.get("limit"))
        if at is None:
            skipped.append({"name": r["name"], "frame": frame,
                            "reason": "no free frame inside this shot"})
            continue
        add_marker_once(timeline, occupied, at, TEXT_TASK_MARKER_COLOR, r["name"],
                        r.get("note", ""), 1, TEXT_TASK_TAG)
        placed += 1
    return {"placed": placed, "skipped": skipped}


def export_timeline_cdl(resolve, timeline) -> str | None:
    """Export the timeline as an EDL carrying ASC CDL and return its TEXT.

    This is the only read-back Resolve offers for a grade: there is no `GetCDL`,
    but `Timeline.Export(path, EXPORT_EDL, EXPORT_CDL)` writes the applied
    values (proven on the 2026-08-24 walk — the file came back with exactly the
    numbers just set). The enum constants must come off the LIVE resolve handle;
    passing the strings is silently rejected.

    Writes into a temp dir and removes it: the read-back is evidence for one
    call, not an artefact to leave beside the package.
    """
    tmp = tempfile.mkdtemp(prefix="oside-cdl-")
    path = os.path.join(tmp, "readback.edl")
    try:
        ok = timeline.Export(path, resolve.EXPORT_EDL, resolve.EXPORT_CDL)
        # SIZE, not just existence. MEASURED 2026-08-25 on 21.0.4.5: exporting a
        # populated timeline as EXPORT_ALE_CDL returns True and writes a
        # ZERO-BYTE file. `Timeline.Export` therefore lies in a second way — the
        # documented trap is that a string enum is silently rejected with no file
        # written, but a live enum can also answer True over an empty one. An
        # existence check passes a 0-byte file, and the read-back then reports
        # "no CDL for this clip" for EVERY clip, which blames the grade for a
        # failure of the export.
        if not ok or not os.path.isfile(path) or os.path.getsize(path) == 0:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except (AttributeError, TypeError, OSError):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def look_version(item, name: str = LOOK_VERSION_NAME) -> dict:
    """Make `name` the item's active colour VERSION, creating it when absent.

    WHY A VERSION AT ALL. `SetCDL` writes node 1 of whatever version is active,
    so before this the tool wrote into the same slot a colourist grades in — the
    one place in this repo that overwrote a human's work, against the create-only
    guardrail everything else obeys. A named version gives the colourist a
    labelled, recoverable reference and an unambiguous answer to "which grade is
    the tool's".

    Scope, honestly: this does NOT stop a re-run from overwriting the version it
    owns — that is intended, the version carries our name. It stops a re-run from
    overwriting THEIRS, provided they grade in their own version, which is
    standard practice and which the named version now makes obvious.

    MEASURED 2026-08-25 on 21.0.4.5, and every step of the sequence matters:
      - `AddVersion(name, 0)` works and is NOT Studio-gated;
      - it CREATES AND SWITCHES — `GetCurrentVersion` reports the new one at once,
        so a SetCDL straight after lands in ours with no extra call;
      - `SetCDL` writes to the ACTIVE version (Version 1 kept its own values);
      - `Timeline.Export` EDL+CDL reads back the ACTIVE version — so the
        read-back only tells the truth about OUR grade while ours is active.
        Verifying without this would have quietly confirmed the colourist's
        grade instead and reported success.

    Never raises: a Resolve that will not give us a version is a reason to fall
    back to today's behaviour (write the active version) and SAY SO, not to fail
    a build over colour bookkeeping.
    """
    was = None
    try:
        cur = item.GetCurrentVersion() or {}
        was = cur.get("versionName") if isinstance(cur, dict) else None
    except (AttributeError, TypeError):
        was = None
    try:
        existing = list(item.GetVersionNameList(0) or [])
    except (AttributeError, TypeError):
        return {"version": None, "active": False, "was": was,
                "why": "this Resolve does not expose colour versions — wrote the active version"}
    if name in existing:
        try:
            ok = bool(item.LoadVersionByName(name, 0))
        except (AttributeError, TypeError):
            ok = False
        return {"version": name if ok else None, "active": ok, "was": was, "created": False,
                "why": None if ok else f"could not switch to {name!r} — wrote the active version"}
    try:
        made = bool(item.AddVersion(name, 0))
    except (AttributeError, TypeError):
        made = False
    if not made:
        return {"version": None, "active": False, "was": was, "created": False,
                "why": f"could not create {name!r} — wrote the active version"}
    # AddVersion switches on its own (measured); confirm rather than assume
    try:
        cur = item.GetCurrentVersion() or {}
        active = (cur.get("versionName") if isinstance(cur, dict) else None) == name
    except (AttributeError, TypeError):
        active = False
    if not active:
        try:
            active = bool(item.LoadVersionByName(name, 0))
        except (AttributeError, TypeError):
            active = False
    return {"version": name if active else None, "active": active, "was": was, "created": True,
            "why": None if active else f"created {name!r} but could not make it active"}


def timeline_by_name(project, name: str | None):
    """The named timeline (or the current one when name is None) WITHOUT
    switching the current timeline — verify_import must not move the editor."""
    if name is None:
        return project.GetCurrentTimeline()
    for i in range(project.GetTimelineCount()):
        tl = project.GetTimelineByIndex(i + 1)
        if tl is not None and tl.GetName() == name:
            return tl
    return None


def track_items(timeline, track_type: str, index: int, start: int | None = None,
                left_offset: bool = False) -> list[dict]:
    """The items on one track as plain data, timeline-relative frames.

    `left_offset` (0.9.0) adds each item's `leftOffset` — timeline frames of
    source before its in point, what proves a portion's TRIM landed and not
    just its clip — and its `mediaId`, the media-pool item it plays, so the
    gate matches a clip's sound to its picture by WHAT they are, not by a
    name two files can share (round 1), and (round 4) its `sourceStartFrame`
    and exclusive `sourceEndFrame` — the source frames Resolve says it plays,
    which a trim is judged on. Unreadable is None, and None never passes a
    trim row."""
    if start is None:
        start = int(timeline.GetStartFrame())
    out = []
    for it in timeline.GetItemListInTrack(track_type, index) or []:
        try:
            row = {
                "name": it.GetName(),
                "start": int(it.GetStart()) - start,
                "duration": int(it.GetDuration()),
            }
        except (AttributeError, TypeError, ValueError):
            continue
        if left_offset:
            try:
                row["leftOffset"] = int(round(float(it.GetLeftOffset())))
            except (AttributeError, TypeError, ValueError):
                row["leftOffset"] = None
            # round 4: the SOURCE frames it plays, [start, end) — what a trim
            # is judged on, never a conversion of the timeline offset. 21.2
            # answered whole frames (FLOWTEST 2026-12-01); a fractional answer
            # would round like the left offset above.
            for key, getter in (("sourceStartFrame", "GetSourceStartFrame"),
                                ("sourceEndFrame", "GetSourceEndFrame")):
                try:
                    row[key] = int(round(float(getattr(it, getter)())))
                except (AttributeError, TypeError, ValueError):
                    row[key] = None
            try:
                row["mediaId"] = media_id(it.GetMediaPoolItem())
            except (AttributeError, TypeError):
                row["mediaId"] = None
        out.append(row)
    return out


def media_id(item) -> str | None:
    """A media-pool item's unique id (MediaPoolItem.GetUniqueId, vendor stub
    on 21.x), None when there is no item or it will not say."""
    if item is None:
        return None
    try:
        uid = item.GetUniqueId()
    except (AttributeError, TypeError):
        return None
    return uid if isinstance(uid, str) and uid else None


def track_name(timeline, track_type: str, index: int) -> str:
    try:
        return str(timeline.GetTrackName(track_type, index) or "")
    except (AttributeError, TypeError):
        return ""


def audio_track_count(timeline) -> int:
    try:
        return int(timeline.GetTrackCount("audio") or 0)
    except (AttributeError, TypeError, ValueError):
        return 1


def observe_timeline(timeline) -> dict:
    """Read a timeline into plain data (timeline-relative frames) so the verify
    checks are pure functions of the manifest + this dict, testable without
    Resolve. `audioTracks` lists EVERY audio track (index, name, items) — the
    VO check reads them all and reports which track each take sits on; `a1`
    stays for older callers."""
    start = int(timeline.GetStartFrame())
    audio_tracks = []
    for idx in range(1, audio_track_count(timeline) + 1):
        audio_tracks.append({
            "index": idx,
            "name": track_name(timeline, "audio", idx) or f"A{idx}",
            "items": track_items(timeline, "audio", idx, start, left_offset=True),
        })
    if not audio_tracks:
        audio_tracks = [{"index": 1, "name": "A1",
                         "items": track_items(timeline, "audio", 1, start, left_offset=True)}]

    markers = {}
    for frame, m in (timeline.GetMarkers() or {}).items():
        markers[int(frame)] = {
            "color": m.get("color"),
            "name": m.get("name"),
            "note": m.get("note"),
            "duration": m.get("duration"),
            "customData": m.get("customData") or "",
        }
    return {
        "name": timeline.GetName(),
        "v1": track_items(timeline, "video", 1, start, left_offset=True),
        "a1": audio_tracks[0]["items"],
        "audioTracks": audio_tracks,
        "markers": markers,
    }


def timecode_to_frames(tc: str, fps) -> int | None:
    """'00:00:05:01' at 23.976 → 121. Timecode counts whole frames at the
    rounded rate (23.976 → 24, 29.97 → 30); drop-frame separators (';') are
    read the same way — VO clips are seconds long, the drift is nil."""
    if not tc or not isinstance(tc, str):
        return None
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        return None
    try:
        h, m, s_, f = (int(x) for x in parts)
        base = int(round(float(fps))) if fps else 24
    except (TypeError, ValueError):
        return None
    return ((h * 60 + m) * 60 + s_) * base + f


def clip_duration_frames(item, timeline_fps: float | None = None) -> int | None:
    """A media-pool item's length in frames, or None when Resolve won't say.

    Video items answer `Frames`; AUDIO items answer '' there and only carry
    `Duration` as timecode at the item's `FPS` [live walk 2026-08-16] — read
    that, and fall back to ffprobe on the file when even that is blank.

    `Frames` is the count in the CLIP'S OWN rate. Pass `timeline_fps` to get the
    number of TIMELINE frames the clip will occupy — they are not the same
    number whenever the source rate differs from the timeline's. Every OSIDE
    render lands at exactly 24 fps (measured across the live-fire library
    2026-08-24) while the explainer template runs at 60, so a 5.04 s clip
    reporting 121 source frames actually occupies 303 frames on an explainer
    timeline. Without the conversion the connected dry run was wrong by 182
    frames per clip on every explainer board, and every cue frame computed from
    those starts was wrong with it. Cinematic escapes only by luck: 24 on 23.976
    conforms frame-for-frame."""
    def _conform(frames: int, src_fps) -> int:
        try:
            src = float(src_fps or 0)
        except (TypeError, ValueError):
            return frames
        if not timeline_fps or not src or abs(src - float(timeline_fps)) < 0.05:
            return frames
        return max(1, int(round(frames / src * float(timeline_fps))))

    try:
        frames = item.GetClipProperty("Frames")
        if frames not in (None, ""):
            return _conform(int(frames), item.GetClipProperty("FPS"))
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        fps = item.GetClipProperty("FPS")
        n = timecode_to_frames(item.GetClipProperty("Duration"), fps)
        if n:
            return _conform(n, fps)
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        path = item.GetClipProperty("File Path")
        fps = float(item.GetClipProperty("FPS") or 0) or None
    except (AttributeError, TypeError, ValueError):
        return None
    if path and fps:
        # local import: handoff owns the ffprobe helper and imports this module
        from handoff import probe_duration_seconds, seconds_to_frames
        return seconds_to_frames(probe_duration_seconds(path), fps)
    return None


def clip_video_frames(item) -> int | None:
    """A VIDEO item's own frame count, the unit a portion is trimmed in:
    Resolve's `Frames`, else the file's video stream's own frame count
    (ffprobe `nb_frames`), else None. Never the container duration, never
    duration × rate (round 3) and never a timecode estimate — sound that outlasts the picture would count
    frames the clip does not have (round 2, Codex 2026-12-01). None refuses a
    portion before any append."""
    try:
        frames = item.GetClipProperty("Frames")
        if frames not in (None, ""):
            n = int(frames)
            return n if n > 0 else None
    except (AttributeError, TypeError, ValueError):
        pass
    path = clip_file_path(item)
    if path:
        # local import: handoff owns the ffprobe helpers and imports this module
        from handoff import probe_video_frames
        return probe_video_frames(path)
    return None


# `video_start_frames` lived here until 2026-08-24. It was dead (grep found only
# its own definition) AND it returned ABSOLUTE frames where every sibling in this
# module returns timeline-relative ones — so the next caller to reach for it by
# name would have laid every marker and VO take an hour into the timeline (a
# default project starts at frame 86400). server.build_timeline does the job now,
# from observe_timeline. Deleted rather than left as a trap.


def track_sub_type(timeline, track_type: str, index: int) -> str:
    """An audio track's channel format ('mono', 'stereo', '5.1', …). Blank for
    non-audio tracks and on builds that do not answer."""
    try:
        return str(timeline.GetTrackSubType(track_type, index) or "")
    except (AttributeError, TypeError):
        return ""


def pins_track_name(n: int) -> str:
    """The name of the n-th pinned-take lane (1-based): VO PINS, VO PINS 2, …"""
    return VO_PINS_TRACK_NAME if n <= 1 else f"{VO_PINS_TRACK_NAME} {n}"


def ensure_vo_track(timeline) -> int:
    """The index of the timeline's VO (spine) track. See ensure_named_audio_track."""
    return ensure_named_audio_track(timeline, VO_TRACK_NAME)


def ensure_named_audio_track(timeline, name: str) -> int:
    """The index of the audio track called `name` — an existing one, else a NEW
    MONO audio track carrying that name. Never A1: the video clips' embedded
    audio owns A1.

    NARRATION IS MONO, BY DECISION [Peter, 2026-08-25]. Stereo is reserved for
    sound effects and music, which this bridge does not lay today — when those
    lanes arrive they get their own tracks and their own subtype.

    `AddTrack("audio")` defaults to mono silently, so until now every VO track
    OSIDE built was mono by an undocumented default nobody chose — measured
    2026-08-25 on 21.0.4.5: our track came back `subType='mono'` while the
    template's A1 is `'stereo'`. The default happened to match the intent, which
    is exactly the kind of accident that survives until the default changes. The
    subtype is now REQUESTED and then READ BACK, the same doctrine the rest of
    this module runs on.
    """
    count = audio_track_count(timeline)
    for idx in range(1, count + 1):
        if track_name(timeline, "audio", idx).strip().lower() == name.strip().lower():
            return idx
    added = False
    try:
        added = bool(timeline.AddTrack("audio", VO_TRACK_SUBTYPE))
    except (AttributeError, TypeError):
        # older builds may not accept the subtype argument; a mono default is
        # still what we want, so fall back rather than fail the build
        try:
            added = bool(timeline.AddTrack("audio"))
        except (AttributeError, TypeError):
            added = False
    if not added:
        raise ResolveError(f"AddTrack('audio') failed — could not create the {name!r} track.")
    idx = audio_track_count(timeline)
    if idx <= count:
        raise ResolveError("AddTrack('audio') answered True but the track count did not grow.")
    got = track_sub_type(timeline, "audio", idx)
    if got and got.lower() != VO_TRACK_SUBTYPE:
        raise ResolveError(
            f"The VO track came back {got!r}, not {VO_TRACK_SUBTYPE!r} — narration is mono by "
            "decision (stereo is for SFX and music). Refusing to lay narration onto a track "
            "whose channel format was not the one asked for."
        )
    try:
        timeline.SetTrackName("audio", idx, name)
    except (AttributeError, TypeError):
        pass  # unnamed A<n> is still its own track — the placement is what matters
    return idx


def _find_new_item(before: list[dict], after: list[dict], name: str, frame: int | None):
    """The item that APPEARED between two reads of a track (by name, and at
    `frame` when one is given). Resolve's AppendToTimeline answers a truthy
    list for an audio clip aimed at an occupied frame while placing nothing,
    so its return value is never trusted — the track is re-read instead."""
    if len(after) <= len(before):
        return None
    seen = {(it["name"], it["start"]) for it in before}
    for it in after:
        if it["name"] == name and (it["name"], it["start"]) not in seen:
            if frame is None or it["start"] == frame:
                return it
    return None


def _span_free(items: list[dict], record: int, length: int) -> bool:
    """Is [record, record+length) clear of every item on this track?

    Resolve refuses an append whose recordFrame is occupied — and on 21.1.0.14
    it refuses SILENTLY, either placing nothing (when the frame is held by the
    shot clips' embedded audio; the returned proxy is then null) or laying the
    clip at the track TAIL truncated to ~min(recordFrame, clipLength). Both
    answer a truthy one-element list. So the collision is judged BEFORE the
    append, from a read of the track, and the append is aimed at a lane where
    it can actually land.
    """
    end = record + max(1, length)
    for it in items:
        if it["start"] < end and record < it["start"] + it["duration"]:
            return False
    return True


def append_audio(media_pool, timeline, placements: list, track_index: int | None = None) -> dict:
    """Lay each VO clip on a narration track — UNDER ITS OWN SHOT when the
    package says which shot it belongs to, at the head otherwise.

    placements: [{"item": mediaPoolItem, "recordFrame": int | None, "label": str}]
      recordFrame None  -> the head of the timeline (a board-wide VO, or a pin
                           whose shot has no clip in this package).

    TWO DOORS, TWO LANES. OSIDE's exporter documents VO arriving two ways and
    ships both: takes attached to the whole board (`placements: []`) and takes
    pinned to one shot. They OVERLAP IN TIME — a board-wide narration spine is
    often as long as the finished piece — so one mono track cannot hold them.
    Laid on a single track the spine went down first and swallowed every pinned
    frame, and each pin was then refused and slid to the tail: verify FAILed
    every explainer package that used both doors [measured 2026-09-08].

    So the spine keeps `VO` (unchanged for the many packages that have only
    board-wide takes) and pinned takes ride `VO PINS`. Pins can still collide
    with EACH OTHER — a 5 s take pinned to a 3 s shot spills into the next
    shot's pin — so a pin whose span is occupied opens `VO PINS 2`, and so on:
    a checkerboard, which is what a dialogue editor does by hand and what
    Resolve's own IntelliCut does by speaker. **Never a slide to the tail** —
    that is the behaviour this exists to remove.

    WHY THE TRACK IS STILL RE-READ. On the first live walk (2026-08-16) every
    shot clip carried embedded audio, so appending the video filled A1; asking
    for A1 at an occupied frame got `[<PyRemoteObject>]` back — truthy — while
    Resolve placed NOTHING. Re-measured on 21.1.0.14: still true, plus a second
    mode that places the clip at the tail TRUNCATED. Placement is therefore
    judged by re-reading the track after each append, never by the return.

    Returns a report: placed under its shot, parked at the head, or appended
    loose (still on a narration track, at its tail) — a silent drop is the one
    outcome worse than a misplaced clip.
    """
    start = int(timeline.GetStartFrame())
    report = {"underShot": 0, "atHead": 0, "loose": 0, "looseLabels": [],
              "track": None, "trackName": None, "pinTracks": [], "lays": []}

    spine_idx = track_index
    pins_idx: list[int] = []

    def read(idx):
        return track_items(timeline, "audio", idx, start)

    def spine():
        nonlocal spine_idx
        if spine_idx is None:
            spine_idx = ensure_vo_track(timeline)
        return spine_idx

    def pins(n: int) -> int:
        """The n-th pin lane (1-based), created on demand."""
        while len(pins_idx) < n:
            idx = ensure_named_audio_track(timeline, pins_track_name(len(pins_idx) + 1))
            pins_idx.append(idx)
            report["pinTracks"].append({"index": idx, "name": pins_track_name(len(pins_idx))})
        return pins_idx[n - 1]

    for p in placements:
        item = p["item"]
        name = item.GetName()
        target = p.get("recordFrame")
        at_head = target is None
        end = clip_duration_frames(item)
        record = start if at_head else int(target)

        # CHOOSE THE LANE FIRST. A head take belongs on the spine; a pinned take
        # takes the first pin lane where its whole span is clear.
        if at_head:
            idx = spine()
        else:
            idx = pins(1)
            n = 1
            while not _span_free(read(idx), record - start, end or 1):
                n += 1
                if n > MAX_PIN_TRACKS:
                    break
                idx = pins(n)

        clip_info = {
            "mediaPoolItem": item,
            "trackIndex": idx,
            "mediaType": 2,  # audio-only
            "recordFrame": record,
        }
        if end:
            # endFrame is EXCLUSIVE (measured 2026-08-16: a 47-frame clip with
            # endFrame 47 lands as 47 frames, endFrame 46 as 46)
            clip_info.update({"startFrame": 0, "endFrame": end})

        before = read(idx)
        media_pool.AppendToTimeline([clip_info])  # return value NOT trusted
        after = read(idx)
        lay = {"name": name, "label": p.get("label"), "track": idx,
               "trackName": track_name(timeline, "audio", idx) or f"A{idx}",
               "askedFrame": record - start}
        if _find_new_item(before, after, name, record - start) is not None:
            report["atHead" if at_head else "underShot"] += 1
            lay["placedAt"] = record - start
            lay["mode"] = "atHead" if at_head else "underShot"
            report["lays"].append(lay)
            continue
        # Did it arrive somewhere ELSE? Matching on the exact frame alone meant a
        # placement Resolve honoured at a shifted frame read as "nothing was
        # placed", and the tail retry below then appended a SECOND copy of the
        # take before raising an error saying nothing had been placed at all
        # [audit 2026-08-24]. Look by name first; a take that arrived is `loose`,
        # not a reason to append it twice.
        shifted = _find_new_item(before, after, name, None)
        if shifted is not None:
            report["loose"] += 1
            report["looseLabels"].append(p.get("label") or name)
            lay["mode"] = "loose"
            lay["placedAt"] = shifted.get("start")
            report["lays"].append(lay)
            continue
        # The frame was refused even on a lane the pre-read called clear (or the
        # pin lanes ran out). The clip still has to ARRIVE: lay it at this
        # track's tail and re-read again.
        tail = max((it["start"] + it["duration"] for it in before), default=0)
        clip_info["recordFrame"] = start + tail
        before = read(idx)
        media_pool.AppendToTimeline([clip_info])
        if _find_new_item(before, read(idx), name, tail) is None:
            raise ResolveError(
                f"Could not add VO clip {name!r} to the timeline (track {idx}): "
                "Resolve placed nothing at the pinned frame or at the track tail."
            )
        report["loose"] += 1
        report["looseLabels"].append(p.get("label") or name)
        lay["mode"] = "loose"
        lay["placedAt"] = tail
        report["lays"].append(lay)

    if spine_idx is not None:
        report["track"] = spine_idx
        report["trackName"] = track_name(timeline, "audio", spine_idx) or f"A{spine_idx}"
    elif pins_idx:
        report["track"] = pins_idx[0]
        report["trackName"] = track_name(timeline, "audio", pins_idx[0]) or f"A{pins_idx[0]}"
    return report


# ---------------------------------------------------------------------------
# place_sfx — a spotted SFX pass onto ONE named audio track of an EXISTING
# timeline. The pure rules live in sfx.py; this is the half that talks to
# Resolve. Added 2026-10-25 at Peter's request (CLAUDE.md "Decided").
# ---------------------------------------------------------------------------

def export_timeline_otio(resolve, timeline, path: str) -> int:
    """Write the timeline as OTIO to `path` and return the file's size.

    The enum constants come off the LIVE resolve handle (a string is silently
    rejected), and the SIZE is checked, not existence: `Timeline.Export` has
    answered True over a zero-byte file before (anti-pattern 9). Measured
    2026-10-25 on 21.1.1: EXPORT_OTIO with EXPORT_NONE writes the whole timeline
    — every track, its clips, gaps and transitions — at the timeline rate."""
    ok = timeline.Export(path, resolve.EXPORT_OTIO, resolve.EXPORT_NONE)
    size = os.path.getsize(path) if os.path.isfile(path) else 0
    if not ok or size == 0:
        raise ResolveError(
            f"Timeline.Export (OTIO) answered {ok!r} and wrote {size} bytes — no snapshot to judge against."
        )
    return size


def snapshot_otio(resolve, timeline) -> dict:
    """The timeline as parsed OTIO, through a temp file that is removed — the
    snapshot is evidence for one call, not an artefact to leave behind."""
    import json
    tmp = tempfile.mkdtemp(prefix="oside-sfx-")
    path = os.path.join(tmp, "snapshot.otio")
    try:
        export_timeline_otio(resolve, timeline, path)
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except ValueError as e:
        raise ResolveError(f"The OTIO snapshot did not parse: {e}") from e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def timeline_fps(project, timeline) -> float:
    """The timeline's own rate, falling back to the project's."""
    for src in (timeline, project):
        try:
            fps = float(src.GetSetting("timelineFrameRate") or 0)
        except (AttributeError, TypeError, ValueError):
            continue
        if fps > 0:
            return fps
    raise ResolveError("Resolve did not report a timeline frame rate.")


def audio_tracks_named(timeline, name: str) -> list[int]:
    """Every audio track index whose name is `name` (exact, after trimming)."""
    want = name.strip()
    return [i for i in range(1, audio_track_count(timeline) + 1)
            if track_name(timeline, "audio", i).strip() == want]


def items_by_path(media_pool, paths: set, prefer=None) -> dict:
    """File path -> media-pool item, for the paths asked about.

    Matched on `File Path`, never on the clip name: two libraries ship files
    with the same name, and a name match would lay the wrong sound. The
    preferred bin is walked first and the rest of the pool only for what is
    still missing — a file already imported elsewhere is reused rather than
    imported a second time."""
    found = {}
    roots = [prefer] if prefer is not None else []
    roots.append(media_pool.GetRootFolder())
    for root in roots:
        stack = [root]
        while stack and len(found) < len(paths):
            folder = stack.pop()
            for clip in folder.GetClipList() or []:
                try:
                    p = clip.GetClipProperty("File Path")
                except (AttributeError, TypeError):
                    continue
                if p in paths and p not in found:
                    found[p] = clip
            stack.extend(folder.GetSubFolderList() or [])
    return found


def _item_fps(item, fallback: float) -> float:
    try:
        fps = float(item.GetClipProperty("FPS") or 0)
    except (AttributeError, TypeError, ValueError):
        fps = 0.0
    return fps if fps > 0 else fallback


def _read_lane(timeline, index: int, start: int) -> list[dict]:
    """One audio track as plain data: each item's name, frame, length, left
    offset (timeline frames — proves the TRIM landed, not just the clip) and
    source file path (proves it is the right SOUND, not a namesake).

    Fails CLOSED. A track that does not answer as a list, or an item without a
    readable name, start or length, raises: an unreadable lane judged as an
    empty one sends an append onto an occupied frame. An empty track answers
    `[]` (measured 2026-10-25 on 21.1.1), so this refuses nothing real. An
    unreadable left offset or path is kept as None, and None never certifies
    a placement (sfx.same_clip, the read-back below)."""
    items = timeline.GetItemListInTrack("audio", index)
    if not isinstance(items, (list, tuple)):
        raise ResolveError(f"Audio track {index} did not answer with its items ({items!r}) — "
                           "refusing to judge collisions blind.")
    out = []
    for it in items:
        try:
            name = it.GetName()
            row = {"name": name, "start": int(it.GetStart()) - start, "duration": int(it.GetDuration())}
            if not isinstance(name, str):
                raise TypeError(name)
        except (AttributeError, TypeError, ValueError) as e:
            raise ResolveError(f"An item on audio track {index} did not report its name, start or length "
                               f"({e!r}) — refusing to judge collisions blind.") from e
        try:
            row["leftOffset"] = int(round(float(it.GetLeftOffset())))
        except (AttributeError, TypeError, ValueError):
            row["leftOffset"] = None
        try:
            row["path"] = it.GetMediaPoolItem().GetClipProperty("File Path") or None
        except (AttributeError, TypeError):
            row["path"] = None
        out.append(row)
    return out


def _sfx_rows(plan: dict, found: dict, tl_fps: float) -> list[dict]:
    """The plan's rows with the frames Resolve will use. A file not in the pool
    yet has no item rate, so its frames are ESTIMATED at the timeline rate —
    the real run recomputes them from the imported item before any append."""
    import sfx
    rows = []
    for p in plan["placements"]:
        item = found.get(p["file"])
        ifps = _item_fps(item, tl_fps) if item is not None else tl_fps
        s, e = sfx.item_trim(p["sourceIn"], p["sourceOut"], ifps)
        lay = sfx.expected_lay(s, e, ifps, tl_fps)
        rows.append({**p, "item": item, "name": item.GetName() if item is not None else os.path.basename(p["file"]),
                     "itemFps": ifps, "startFrame": s, "endFrame": e, "estimated": item is None,
                     "length": lay["length"], "leftOffset": lay["leftOffset"], "tolerance": lay["tolerance"]})
    return rows


def _trim_problems(rows: list[dict]) -> list[dict]:
    """Rows that trim past the end of their file. Resolve does not refuse those
    loudly, so they are refused here: a known item is measured from the pool,
    a file not imported yet from ffprobe when it is on PATH. (A trim that
    floors to NO item frames lays 0 timeline frames, which sfx.check_spans
    refuses as shorter than one frame.)"""
    from handoff import probe_duration_seconds
    out = []
    for r in rows:
        if r["item"] is not None:
            frames = clip_duration_frames(r["item"])
            if frames is not None and r["endFrame"] > frames:
                out.append({"row": r["row"], "label": r["label"], "record": r["record"], "length": r["length"],
                            "reason": f"trims to item frame {r['endFrame']}, past the clip's {frames} frames"})
        else:
            secs = probe_duration_seconds(r["file"])
            if secs is not None and r["sourceOut"] > secs + 1e-3:
                out.append({"row": r["row"], "label": r["label"], "record": r["record"], "length": r["length"],
                            "reason": f"sourceOut {r['sourceOut']}s is past the file's {secs:.3f}s"})
    return out


def _public(r: dict) -> dict:
    return {k: r[k] for k in ("row", "label", "kind", "name", "file", "record", "length", "leftOffset",
                              "startFrame", "endFrame", "itemFps", "estimated") if k in r}


def place_sfx(resolve, project, plan: dict, dry_run: bool = False, resume: bool = False,
              history: dict | None = None) -> dict:
    """Lay a validated oside-sfx-plan/v1 (sfx.load_plan) onto its track.

    The order is the whole design:
      1. refuse unless the plan's project is the OPEN one (every project made
         from the template has a "YT" with the same tracks and bins, so nothing
         after this check can tell them apart), its timeline is the CURRENT one
         (AppendToTimeline only writes there, and this tool does not move the
         editor), the track exists exactly once, and the bin exists;
      2. judge every collision from ONE read of the track, before any write —
         a refused plan writes nothing (anti-pattern 3);
      3. import what the pool lacks, as a plain list of paths (the documented
         dict form imports nothing on 21.1 — measured 2026-09-08), re-read the
         pool by File Path, recompute exact frames and judge again;
      4. snapshot the timeline (OTIO), then append ONE clip at a time and
         re-read the track after each: the new item must sit at its frame with
         its length and its trim. The first mismatch STOPS the run — no retry,
         no delete; the stray is reported so the editor can remove it. Each
         row is judged again against that read before its append, since a
         conformed clip accepted a frame long can reach into the next one;
      5. snapshot again and prove every other track is byte-identical, the
         target holds exactly what it held plus what was laid, and the
         timeline end did not move.

    A plan the track only PARTLY holds is refused unless `resume=True`, and so
    is one this plan's ledger (`history`, the `<plan>.placed.json` doc from
    sfx.read_ledger) says was laid ANYWHERE before, when any of its rows is
    missing here. Anywhere, not just here: a project, timeline or track
    renamed since reads as somewhere else, and a ledger matched on names
    would hand a deleted pass back. Laying one plan file on a second project
    takes both: its `project` pointed at that project (step 1 refuses any
    other), then the explicit `resume=True`.
    Rows missing from a track an editor has worked on were probably deleted
    on purpose — re-laying a deliberate deletion is the change "do not touch
    anything else" forbids [2026-10-25: the editor removed 21 clips of a
    51-clip pass by hand, and to this tool every one reads `toPlace`]. The partial check alone
    cannot see a pass deleted WHOLE — no row on the track reads like a plan
    never run — which is what the ledger is for. Without a ledger (deleted, or
    a plan never run through this server) a plan with no row on the track is
    treated as new. Finishing a stopped run is the explicit `resume=True`.

    Never saves. The save is the verification boundary (anti-pattern 5): run
    save_project, then this plan again with dry_run=True — every row should
    come back `alreadyPlaced`."""
    import sfx
    project_name = project.GetName()
    if project_name != plan["project"]:
        raise ResolveError(
            f"The open project is {project_name!r}, not {plan['project']!r}. Open {plan['project']!r} in "
            "Resolve first — place_sfx lays into the OPEN project and will not switch it."
        )
    timeline = project.GetCurrentTimeline()
    current = timeline.GetName() if timeline is not None else None
    if current != plan["timeline"]:
        raise ResolveError(
            f"The current timeline is {current!r}, not {plan['timeline']!r}. Open {plan['timeline']!r} in "
            "Resolve first — place_sfx lays into the CURRENT timeline and will not switch your editor."
        )
    idxs = audio_tracks_named(timeline, plan["track"])
    if len(idxs) != 1:
        raise ResolveError(
            f"Expected exactly one audio track named {plan['track']!r} on {current!r}, found {len(idxs)}. "
            "place_sfx never creates or renames tracks — add or rename it in Resolve."
        )
    idx = idxs[0]
    start = int(timeline.GetStartFrame())
    end_frame = int(timeline.GetEndFrame())
    end_limit = end_frame - start
    tl_fps = timeline_fps(project, timeline)
    media_pool = project.GetMediaPool()
    folder = find_bin(media_pool, plan["bin"])
    if folder is None:
        raise ResolveError(f"No bin named {plan['bin']!r}. place_sfx imports into an EXISTING bin only.")

    paths = sorted({p["file"] for p in plan["placements"]})
    found = items_by_path(media_pool, set(paths), prefer=folder)
    missing = [p for p in paths if p not in found]
    here = sfx.ledger_entry(history, project_name, current, plan["track"])
    laid_before = here["placedAt"] if here else None
    elsewhere = [{k: e[k] for k in ("project", "timeline", "track", "placedAt")}
                 for e in (history or {}).get("entries") or [] if e is not here]
    report = {"project": project_name, "timeline": current, "track": plan["track"], "trackIndex": idx,
              "timelineFps": tl_fps, "timelineEnd": end_limit, "planned": len(plan["placements"]),
              "dryRun": bool(dry_run), "imported": [], "wouldImport": missing if dry_run else [],
              "laidBefore": laid_before, "laidElsewhere": elsewhere, "saved": False}

    def judge(rows):
        lane = _read_lane(timeline, idx, start)
        verdict = sfx.check_spans(rows, lane, end_limit)
        verdict["collisions"] += _trim_problems(rows)
        return lane, verdict

    rows = _sfx_rows(plan, found, tl_fps)
    lane, verdict = judge(rows)

    def finish(outcome, **kw):
        report.update(outcome=outcome,
                      alreadyPlaced=[_public(r) for r in verdict["alreadyPlaced"]],
                      collisions=verdict["collisions"], **kw)
        return report

    partial = bool(verdict["alreadyPlaced"]) and bool(verdict["toPlace"])
    report["partial"] = partial
    if verdict["collisions"]:
        return finish("refused", toPlace=[_public(r) for r in verdict["toPlace"]])
    if dry_run:
        return finish("dry-run", toPlace=[_public(r) for r in verdict["toPlace"]])
    if (partial or laid_before or elsewhere) and verdict["toPlace"] and not resume:
        n, k = len(rows), len(verdict["toPlace"])
        if laid_before or not elsewhere:
            said = (f"This plan was laid here on {laid_before} and {k} of its {n} rows are not on the track now."
                    if laid_before else f"{len(verdict['alreadyPlaced'])} of {n} rows are already on the track "
                                        f"and {k} are not.")
            said += (" If an editor removed those, they were removed on purpose and this would put them back. "
                     "Pass resume=True only to finish a run that stopped.")
        else:
            e = elsewhere[0]
            said = (f"This plan was laid on {e['project']!r}, timeline {e['timeline']!r}, track {e['track']!r} "
                    f"on {e['placedAt']} — not here. A project, timeline or track renamed since reads like this, "
                    f"and then the {k} missing row(s) were removed on purpose. Pass resume=True only to lay it "
                    "here anyway.")
        return finish("refused", toPlace=[_public(r) for r in verdict["toPlace"]], failure={"reason": said})
    if not verdict["toPlace"]:
        return finish("nothing-to-do", placed=[])

    if missing:
        try:
            previous = media_pool.GetCurrentFolder()
        except AttributeError:
            previous = None
        if previous is None:
            # importing selects the plan's bin; without the editor's bin in hand it cannot be put back
            return finish("refused", toPlace=[_public(r) for r in verdict["toPlace"]], failure={
                "reason": "could not read which bin is open in the media pool, so an import would leave "
                          "another one selected — nothing was imported or laid"})
        restored, import_error = False, None
        try:
            import_into_bin(media_pool, folder, missing)   # return value not trusted: the pool is re-read
        except Exception as e:  # noqa: BLE001 — reported with the bin's state, not raised past it
            import_error = e
        finally:
            try:
                restored = bool(media_pool.SetCurrentFolder(previous))
            except Exception:  # noqa: BLE001 — any failure to put it back is reported, never raised past
                restored = False
        report["binRestored"] = restored
        bin_note = "" if restored else (" Your open bin could not be reselected — reselect it in the "
                                        "media pool.")
        try:
            found = items_by_path(media_pool, set(paths), prefer=folder)
        except Exception as e:  # noqa: BLE001 — the bin's state is reported, not raised past
            report["imported"] = None    # unknown: the import ran, and what it brought in cannot be read
            return finish("failed", toPlace=[_public(r) for r in verdict["toPlace"]], failure={
                "reason": f"the media pool could not be read back after the import ({e}) — nothing was "
                          f"laid, but files may have been imported into {plan['bin']!r}: check that bin."
                          f"{bin_note}"})
        report["imported"] = [p for p in missing if p in found]
        still = [p for p in missing if p not in found]
        if import_error is not None or still:
            what = f"the import failed ({import_error})" if import_error is not None else \
                f"Resolve did not import {len(still)} file(s): {still}"
            return finish("failed", toPlace=[_public(r) for r in verdict["toPlace"]], failure={
                "reason": f"{what} — nothing was laid.{bin_note}"})
        if not restored:
            return finish("failed", toPlace=[_public(r) for r in verdict["toPlace"]], failure={
                "reason": f"imported {len(report['imported'])} file(s) into {plan['bin']!r} but could not "
                          "reselect the bin you had open — nothing was laid. Reselect it in the media pool."})
        rows = _sfx_rows(plan, found, tl_fps)
        lane, verdict = judge(rows)
        if verdict["collisions"]:
            # an import cannot be judged exactly before it happens: the pool picks the item's rate
            return finish("refused", toPlace=[_public(r) for r in verdict["toPlace"]], failure={
                "reason": f"refused AFTER importing {len(report['imported'])} file(s) into {plan['bin']!r}: "
                          "frames are exact only once a file is in the pool, and at the rate the pool gave "
                          "it a row now collides. Nothing was laid; the imported files stay in the bin."})

    try:
        before_doc = snapshot_otio(resolve, timeline)
    except Exception as e:  # noqa: BLE001 — a disk error is as much "no snapshot" as Resolve's own refusal
        return finish("refused", toPlace=[_public(r) for r in verdict["toPlace"]],
                      failure={"reason": f"no before-snapshot, so nothing was laid: {e}"})
    # Two readings of the same track must agree before either is trusted: the
    # item list the collisions were judged from, and the export the diff
    # will compare against (names, frames and lengths agree on 21.1.1,
    # measured 2026-10-25 on a populated SFX track).
    target = sfx.find_track(before_doc, "Audio", idx)
    seen = sorted(sfx.otio_clips(target)) if target is not None else None
    read = sorted((it["name"], it["start"], it["duration"]) for it in lane)
    if seen != read:
        return finish("refused", toPlace=[_public(r) for r in verdict["toPlace"]], failure={
            "reason": "the track's item list and its export disagree, so neither can be trusted — nothing "
                      f"was laid (read {len(read)} item(s), export shows "
                      f"{'no such track' if seen is None else len(seen)})"})
    # `wrote`: did this run put anything on the track? A clip that failed its
    # check is still ON the track, and an editor who deletes it means it, so
    # the ledger must remember it as much as a clean placement. A read-back
    # that failed after an append cannot say, and unknown counts as written.
    placed, failure, wrote = [], None, False
    before = lane

    def key(it):
        return (it["name"], it["start"], it["duration"], it["leftOffset"], it["path"])

    for r in verdict["toPlace"]:
        # Every row was judged against the track before the first write, but a
        # conformed clip is accepted a frame long (sfx.expected_lay), so the
        # clip just laid can reach into this row. `before` is the track as last
        # read, and differs from the judged one only by clips this run laid.
        # An append onto a held frame lands at the track's TAIL on a plain
        # track (anti-pattern 2), so the run stops before it.
        ends = r["record"] + r["length"]
        held = [it for it in before if it["start"] < ends and r["record"] < it["start"] + it["duration"]]
        if held:
            it = held[0]
            failure = {**_public(r), "landed": [],
                       "reason": f"{it['name']!r} now holds {it['start']}..{it['start'] + it['duration']}, into "
                                 f"this row's {r['record']}..{ends}: the clip laid before it ran long. Nothing "
                                 "was appended for this row, because on a held frame Resolve lays the clip at "
                                 "the track's tail."}
            break
        try:
            media_pool.AppendToTimeline([{
                "mediaPoolItem": r["item"], "startFrame": r["startFrame"], "endFrame": r["endFrame"],
                "trackIndex": idx, "recordFrame": start + r["record"], "mediaType": 2,
            }])  # return value NOT trusted (anti-pattern 2)
        except Exception as e:  # noqa: BLE001 — judged by the re-read below, like any other answer
            report.setdefault("appendErrors", []).append({"row": r["row"], "error": str(e)})
        try:
            after = _read_lane(timeline, idx, start)
        except Exception as e:  # noqa: BLE001 — the append may have landed: reported and recorded, never raised past
            wrote = True
            failure = {**_public(r), "landed": None,
                       "reason": f"the track could not be read back after the append, so the clip may be on it "
                                 f"unchecked: {e}"}
            break
        pool = [key(it) for it in before]
        new, blind = [], False
        for it in after:
            k = key(it)
            if k in pool:
                pool.remove(k)
                # an item that reads unchanged is the same clip only by what was
                # read: with its file or trim unread, it may be a different
                # sound this run laid where an editor deleted one [Codex r5]
                blind = blind or it["path"] is None or it["leftOffset"] is None
            else:
                new.append(it)
        # the new item is the row only if sfx.same_clip says so: right file, frame, length, trim
        mine = next((it for it in new if sfx.same_clip(it, r)), None)
        # `new` also holds items already there that an editor moved while the
        # append ran — not something this run laid [Codex r1 on 0.8.1]. Only a
        # pure MOVE pairs off: an item that left its place and reappears with
        # the same name, file, length and trim. Everything else in `new` counts
        # as laid, a trim included [Codex r2, r3]: a clip laid as an editor
        # deletes one reads exactly like that clip trimmed, and the two mistakes
        # are not equal. Recording a run that laid nothing costs a refused plain
        # retry, and the failure below says to pass resume=True; missing a run
        # that laid something lets a re-run put back a clip the editor deleted.
        # ponytail: an append that lands an exact copy of a clip deleted in the
        # same instant (its file and trim read) reads as that clip staying put
        # or moving; a per-item id would close it, and GetUniqueId's stability
        # across reads is unmeasured.
        gone, laid = list(pool), []
        for it in new:
            twin = None
            # unreadable evidence certifies nothing: None == None is not the same file or trim [Codex r4]
            if it["path"] is not None and it["leftOffset"] is not None:
                twin = next((g for g in gone if (g[0], g[2], g[3], g[4]) ==
                             (it["name"], it["duration"], it["leftOffset"], it["path"])), None)
            if twin is None:
                laid.append(it)
            else:
                gone.remove(twin)
        wrote = wrote or mine is not None or bool(laid) or blind
        if mine is not None:
            # it landed right even if its append also moved something: it is on the track as planned
            placed.append({**_public(r), "placedAt": mine["start"], "laidLength": mine["duration"],
                           "laidLeftOffset": mine["leftOffset"]})
        good = len(after) == len(before) + 1 and len(new) == 1 and not pool and mine is not None
        if not good:
            failure = {**_public(r), "landed": new,
                       "reason": "nothing new on the track" if not new else
                                 "the clip landed somewhere other than its frame, length or trim"
                                 if not pool else "an item already on the track changed under the append"}
            if mine is None and ((pool and laid) or blind):
                cause = ("one it laid cannot be told from that change" if pool and laid else
                         "an item on the track whose file or trim could not be read may be one it laid")
                failure["reason"] += (f"; this run counts as having laid a clip, because {cause}. If none of "
                                      "its clips is on the track, finish the plan with resume=True")
            break
        before = after

    # From here on clips may be on the track: no error may take this report,
    # or the ledger write the server makes from it, down with it.
    report.update(placed=placed, wroteToTrack=wrote)
    try:
        after_doc = snapshot_otio(resolve, timeline)
    except Exception as e:  # noqa: BLE001 — a disk error included: the report of what landed must survive
        return finish("failed", failure=failure or {
            "reason": f"laid {len(placed)} clip(s) but the after-snapshot failed, so nothing is proven: {e}"})
    try:
        diff = sfx.otio_diff(before_doc, after_doc, "Audio", idx,
                             [(p["name"], p["placedAt"], p["laidLength"]) for p in placed])
        end_after = int(timeline.GetEndFrame())
    except Exception as e:  # noqa: BLE001 — as above
        return finish("failed", failure=failure or {
            "reason": f"laid {len(placed)} clip(s) but the before/after comparison could not run, so nothing "
                      f"is proven: {e}"})
    diff["checks"].append({"check": "timelineEndUnchanged", "pass": end_after == end_frame,
                           "before": end_frame - start, "after": end_after - start})
    diff["pass"] = all(c["pass"] for c in diff["checks"])
    report.update(placed=placed, diff=diff)
    if failure is not None:
        return finish("failed", failure=failure)
    if not diff["pass"]:
        return finish("failed", failure={"reason": "the before/after export shows a change beyond the laid clips"})
    return finish("placed")

