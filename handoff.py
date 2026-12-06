# ============================================================================
# handoff.py — the PURE half of the bridge: everything that can be decided
# from the manifest, the filesystem and plain observations WITHOUT a live
# Resolve object.
#
#   plan_timeline(...)   what build_timeline WOULD do — the dry-run plan, and
#                        the same rows the real build reports back
#   evaluate_verify(...) the acceptance gate as a per-check table over an
#                        observed timeline (see resolve_api.observe_timeline)
#   load_cues(...)       manifest.cues → the dialogue-cues.csv rows
#
# Kept free of Resolve imports so tests/ can drive both ends on synthetic data.
# Pattern from OpenChatCut (AGPL) — plan-before-touch and a real acceptance
# gate — restated here from scratch; no code or prose copied.
# ============================================================================

import csv
import json
import math
import os
import re
import shutil
import subprocess
from fractions import Fraction

from resolve_api import (
    CUE_MARKER_COLORS, CUE_TAG, SHOT_MARKER_COLOR, SHOT_TAG, STOCK_TAG, TEXT_TASK_TAG,
    VO_TRACK_NAME,
    VO_PINS_TRACK_NAME,
)

MANIFEST_FORMAT = "oside-davinci/v1"
# 0.9.0 (OSIDE Package 5) — v1.1 is v1 plus two per-video keys: `portion`
# ({start, end} in seconds on the original clip) and `provisional` read as a
# marker. The studio writes v1.1 whenever any video carries a portion or
# provisional footage and plain v1 otherwise, so a 0.8.3 reader REFUSES a
# package it would have laid wrong ("Not an oside-davinci/v1 manifest") — that
# refusal is the old reader's only protection, and it is kept, not widened.
MANIFEST_FORMAT_V1_1 = "oside-davinci/v1.1"
MANIFEST_FORMAT_V1_2 = "oside-davinci/v1.2"
MANIFEST_FORMATS = (MANIFEST_FORMAT, MANIFEST_FORMAT_V1_1, MANIFEST_FORMAT_V1_2)
FEATURES = ["placements", "cues", "dry_run", "verify_v2", "vo_track", "look", "text_tasks",
            # 0.5.0 — the gate now BINDS each marker to the shot it names, scores
            # cue/text rows against what the build intended to place rather than
            # the raw worklist, and covers the stock marker and the VO track.
            "verify_v3",
            # 0.5.0 — the pipeline saves before it verifies, so the acceptance
            # read happens on the far side of the save boundary.
            "post_save",
            # 0.5.0 — a CDL outside the starting-balance envelope is refused per
            # clip instead of applied as if it were a balance.
            "cdl_envelope",
            # 0.5.0 — apply_look(verify=True) READS THE GRADE BACK out of an
            # EXPORT_EDL+EXPORT_CDL export instead of trusting SetCDL's return.
            "cdl_readback",
            # 0.6.0 — verify_import writes verify.json beside the manifest, one
            # row per clip keyed by the manifest's generationId, so the verdict
            # reaches OSIDE's ledger (PLAN-SHARED-GENERATION-ID step e).
            "verify_json",
            # 0.6.0 — narration rides ONE LANE PER DOOR: board-wide takes on
            # `VO`, pinned takes on `VO PINS` (overflow `VO PINS 2`…). Declared
            # because an MCP without it lays both on one track, where the spine
            # swallows every pinned frame and the build cannot pass verify.
            "vo_lanes",
            # 0.7.0 — place_sfx lays an oside-sfx-plan/v1 pass onto ONE existing
            # audio track of an existing timeline and proves, from a before/after
            # OTIO export, that nothing else moved; snapshot_timeline exports
            # the OTIO a spotting pass reads.
            "sfx_plan",
            # 0.7.1 — snapshot_timeline stamps the export with the project and
            # timeline it came from: Resolve's OTIO leaves the timeline unnamed.
            "snapshot_stamp",
            # 0.8.0 — an oside-sfx-plan/v1 must name its `project`, and place_sfx
            # refuses any other open project: every project made from the template
            # has a "YT" with the same tracks and bins.
            "sfx_plan_project",
            # 0.9.0 — a video's `portion` lays only that part of the clip (item
            # frames, start rounded UP, exclusive end rounded DOWN), picture and
            # its own sound together, and the gate reads the trim back.
            "portions",
            # 0.9.0 — provisional footage is named on its shot marker and note
            # (`PROVISIONAL — APPROVED` / `PROVISIONAL — UNREVIEWED`), in v1 and
            # v1.1 packages alike, and the gate reads the marker back.
            "provisional_mark",
            # 0.10.0 — one package video file can supply several independently
            # trimmed timeline items in manifest order, each with its own sound.
            "shared_source",
            # 0.10.0 — an exclusive "picture" end uses the video's frame count.
            "picture_end"]

VERIFY_FORMAT = "oside-verify/1"
VERIFY_SIDECAR = "verify.json"
# Frames a PINNED take that landed on its exact frame may fall short of its
# manifest length before the gate calls it truncated. Absorbs the honest
# disagreement between the exporter's durationSeconds and the conformed file.
VO_LENGTH_SLACK = 2


def verify_sidecar(manifest: dict, observed: dict, result: dict, verified_at: str) -> dict:
    """The per-clip verdict OSIDE reads back (PLAN-SHARED-GENERATION-ID step e).

    Until now `verify_import`'s result was RETURNED and never written anywhere:
    the manifest's per-clip `generationId` was emitted by OSIDE and read by
    nothing, so the first end-of-pipeline truth about a render never reached
    the row that paid for it. One row per manifest video, keyed by its
    generationId: `placed` = that basename sits on V1 of the observed timeline,
    with its start/duration in frames when it does. A video without a
    generationId (a hand-built manifest) is listed under `unkeyed` by file so
    nothing is silently dropped. Pure — the caller writes it."""
    tl = (observed or {}).get("timeline") or {}
    entries = VideoEntries(manifest)
    v1 = entries.observed(tl.get("v1") or [])
    clips: dict = {}
    unkeyed: list = []
    for key, v in entries.by_key.items():
        name = os.path.basename(v.get("file", ""))
        item = v1.get(key)
        row = {
            "file": name,
            "placed": item is not None,
            "start": item.get("start") if item else None,
            "duration": item.get("duration") if item else None,
        }
        gid = v.get("generationId")
        if gid:
            clips[str(gid)] = row
        else:
            unkeyed.append(row)
    return {
        "format": VERIFY_FORMAT,
        "verifiedAt": verified_at,
        "manifest": {"project": manifest.get("project"), "kind": manifest.get("kind"),
                     "exportedAt": manifest.get("exportedAt")},
        "timeline": {"name": tl.get("name")},
        "overall": result.get("overall"),
        "clips": clips,
        **({"unkeyed": unkeyed} if unkeyed else {}),
    }


def write_verify_sidecar(base: str, sidecar: dict) -> str:
    """Write verify.json beside the manifest; returns the path. Overwrites — the
    latest verify is the truth, and verifiedAt says when."""
    path = os.path.join(base, VERIFY_SIDECAR)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sidecar, f, indent=2)
        f.write("\n")
    return path

# The template a kind maps to fixes the timeline rate. templates/templates.json
# carries each template's `fps` (server reads it); this is the last-resort
# default when that file cannot be read.
KIND_FPS = {"cinematic": 23.976, "explainer": 60.0}

# What the dry run says about bin presence when it cannot look
BIN_UNKNOWN_OFFLINE = "unknown — Resolve not connected"
BIN_UNKNOWN_NOT_IMPORTED = "unknown — not imported yet"
BIN_UNKNOWN_NOT_OPEN = "unknown — target project exists but is not open"

# Resolve keeps ONE marker per frame. A cue laid exactly on its shot's first
# frame would fight the Blue shot marker there, so cues start one frame in.
CUE_FRAME_OFFSET = 1
# In-frame-text markers sit behind the cues on a shot that has them, and one
# frame further in than a cue on a shot that does not — so a silent shot's text
# task never lands on frame 1 where a cue would go if dialogue were added later.
TEXT_TASK_FRAME_OFFSET = 2


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def shot_word(manifest: dict) -> str:
    return "block" if manifest.get("kind") == "explainer" else "shot"


def scene_word(manifest: dict) -> str:
    return "section" if manifest.get("kind") == "explainer" else "scene"


def display_name(manifest: dict, v: dict) -> str:
    """'scene 1 shot 1A' — the wording the studio's own warnings use."""
    return f"{scene_word(manifest)} {v.get('sceneIndex', '?')} {shot_word(manifest)} {v.get('shotNumber', '?')}"


def kind_fps(manifest: dict) -> float:
    return KIND_FPS.get(manifest.get("kind") or "cinematic", KIND_FPS["cinematic"])


def seconds_to_frames(seconds, fps: float) -> int | None:
    if seconds is None:
        return None
    try:
        return max(1, int(round(float(seconds) * float(fps))))
    except (TypeError, ValueError):
        return None


def seconds_to_clip_frames(seconds, fps: float) -> int | None:
    """Seconds -> the number of TIMELINE frames a clip of that length occupies.

    FLOOR, not round — measured against Resolve 21.0.4.5 on the 2026-08-24 walk:
    a 5.041667 s source lands as 120 frames on a 23.976 timeline (round gives
    121) and as 302 on a 60 fps timeline (round gives 303). Flooring matched
    reality in both, so the dry run's clip starts now agree with the built
    timeline instead of drifting a frame per clip.

    `seconds_to_frames` keeps rounding and is still what CUE durations use: a
    marker's range is a reading aid, and shaving a frame off every spoken line
    is the wrong direction for that.
    """
    if seconds is None:
        return None
    try:
        return max(1, int(float(seconds) * float(fps)))
    except (TypeError, ValueError):
        return None


def probe_duration_seconds(path: str) -> float | None:
    """Clip length via ffprobe when it is on PATH; None otherwise. Only the
    dry run needs this — the real build reads lengths off the media pool."""
    if not shutil.which("ffprobe") or not os.path.isfile(path):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=20, check=False,
        ).stdout.strip()
        return float(out) if out else None
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def probe_video_rate(path: str) -> float | None:
    """The first video stream's frame rate via ffprobe ("24/1", "24000/1001"),
    None when ffprobe is absent or cannot read the file. Only the offline plan
    of a PORTION needs it — a trim is counted in the clip's own frames."""
    if not shutil.which("ffprobe") or not os.path.isfile(path):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=20, check=False,
        ).stdout.strip().splitlines()
        num, _, den = (out[0] if out else "").strip().rstrip(",").partition("/")
        rate = float(num) / float(den or 1)
        return rate if rate > 0 else None
    except (subprocess.SubprocessError, ValueError, OSError, ZeroDivisionError):
        return None


def probe_video_frames(path: str) -> int | None:
    """The first VIDEO stream's own frame count via ffprobe — never the
    container duration, which runs to the end of the LONGEST stream, so sound
    that outlasts the picture would count frames the clip does not have
    (round 2, Codex 2026-12-01). Only the stream's own `nb_frames` counts.
    Round 3 (owner terms 85): no estimate from duration × rate — on
    variable-rate media it can overstate the clip. None when ffprobe is absent
    or the stream carries no frame count: the length is then unknown, and a
    portion on it is refused before any append."""
    if not shutil.which("ffprobe") or not os.path.isfile(path):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=nb_frames", "-of", "json", path],
            capture_output=True, text=True, timeout=20, check=False,
        ).stdout
        stream = (json.loads(out or "{}").get("streams") or [{}])[0]
    except (subprocess.SubprocessError, ValueError, OSError, AttributeError):
        return None
    n = str(stream.get("nb_frames") or "")
    return int(n) if n.isdigit() and int(n) > 0 else None


def cue_color_map(speakers) -> dict:
    """Speaker → Resolve marker colour, stable for a project: speakers are
    sorted, so the same cast gets the same colours on every export."""
    # ponytail: 15 colours then wrap — two speakers share a colour past that
    ordered = sorted({s for s in speakers if s})
    return {s: CUE_MARKER_COLORS[i % len(CUE_MARKER_COLORS)] for i, s in enumerate(ordered)}


# ---------------------------------------------------------------------------
# cues
# ---------------------------------------------------------------------------

def load_cues(manifest: dict, base: str) -> tuple[list[dict], str | None]:
    """The dialogue cues named by manifest.cues (a CSV filename written by the
    studio's export: Scene, Shot, Speaker, Line, Est s, File, Audio, Outcome).

    Returns (cues, warning). No key → ([], None). Named but missing on disk →
    ([], reason) — a cue file is advisory, its absence never blocks a build.
    """
    name = manifest.get("cues")
    if not name or not isinstance(name, str):
        return [], None
    path = os.path.join(base, name)
    if not os.path.isfile(path):
        return [], f"cues file named by the manifest is missing: {path}"
    cues = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            line = (row.get("Line") or "").strip()
            if not line:
                continue
            est = row.get("Est s")
            try:
                est_s = float(est) if est not in (None, "") else None
            except ValueError:
                est_s = None
            cues.append({
                "speaker": (row.get("Speaker") or "").strip() or "Dialogue",
                "line": line,
                "videoFile": (row.get("File") or "").strip(),
                "shotNumber": (row.get("Shot") or "").strip(),
                "sceneName": (row.get("Scene") or "").strip(),
                "estSeconds": est_s,
            })
    return cues, None


def load_text_tasks(manifest: dict, base: str) -> tuple[list[dict], str | None]:
    """The in-frame-text worklist named by manifest.textTasks (a CSV written by
    the studio's export: Scene, Shot, Text, Where it lands, File, Outcome).

    Same contract as load_cues, and for the same reason: no key → ([], None),
    named but missing on disk → ([], reason). The worklist is advisory — its
    absence never blocks a build, because a package exported before the studio
    learned to write it is still a valid package.
    """
    name = manifest.get("textTasks")
    if not name or not isinstance(name, str):
        return [], None
    path = os.path.join(base, name)
    if not os.path.isfile(path):
        return [], f"text-tasks file named by the manifest is missing: {path}"
    tasks = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            text = (row.get("Text") or "").strip()
            if not text:
                continue
            tasks.append({
                "text": text,
                "videoFile": (row.get("File") or "").strip(),
                "shotNumber": (row.get("Shot") or "").strip(),
                "sceneName": (row.get("Scene") or "").strip(),
            })
    return tasks, None


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------

def _basename(rel: str) -> str:
    return os.path.basename(rel or "")


class VideoEntries:
    """Identify an edit by manifest position when its source has several uses.

    A unique basename is already an unambiguous key (also used by the v1
    planning APIs). A pin or CSV row for a repeated file needs its shot fields.
    """
    def __init__(self, manifest):
        self.videos = manifest.get("videos") or []
        names = [_basename(v["file"]) for v in self.videos]
        self.by_name = {}
        for i, name in enumerate(names):
            self.by_name.setdefault(name, []).append(i)
        self.keys = [i if len(self.by_name[name]) > 1 else name for i, name in enumerate(names)]
        self.by_key = dict(zip(self.keys, self.videos))
        self.trimmed = {key for key, v in self.by_key.items() if has_portion(v)}
        self.interval_indices = [i for i, key in enumerate(self.keys) if isinstance(key, int) or key in self.trimmed]

    def target(self, reference):
        name = _basename(reference.get("videoFile"))
        candidates = self.by_name.get(name, [])
        if len(candidates) <= 1:
            return name
        fields = ("sceneIndex", "shotIndex", "sceneName", "shotNumber")
        matches = [i for i in candidates if all(
            str(self.videos[i].get(k)) == str(reference[k])
            for k in fields if reference.get(k) not in (None, "")
        )]
        return matches[0] if len(matches) == 1 else None

    def observed(self, v1):
        """Align repeated names by V1 position. Count and order have their own gate rows."""
        items = {it["name"]: it for it in v1}
        for i, key in enumerate(self.keys):
            if isinstance(key, int) and i < len(v1) and v1[i]["name"] == _basename(self.videos[i]["file"]):
                items[key] = v1[i]
        return {key: items[key] for key in self.keys if key in items}


def _row_key(row):
    return row.get("videoIndex", row.get("file"))


PROVISIONAL_KINDS = ("approved", "unreviewed")
PROVISIONAL_NOTE = {
    "approved": "approved provisional footage stands in for this shot's chosen take; exported on purpose.",
    "unreviewed": "unreviewed provisional footage stands in for this shot's chosen take; nobody has reviewed it yet.",
}


def provisional_label(v: dict) -> str | None:
    """`PROVISIONAL — APPROVED` / `PROVISIONAL — UNREVIEWED` for a video the
    studio exported as provisional footage (a stand-in for a shot with no chosen
    take), None otherwise. The owner's ruling 2 (Package 5): the shot keeps its
    Blue marker and its identity, the marker and its note carry this label, the
    outcome information already there stays, and there is NO clip colour —
    Resolve's palette is spoken for. Read in v1 packages too: the studio has
    written `provisional` since before v1.1, and 0.8.3 ignored it, so an
    approved provisional take reached Resolve looking like a chosen one."""
    kind = v.get("provisional")
    if not isinstance(kind, str) or kind.strip().lower() not in PROVISIONAL_KINDS:
        return None
    return f"PROVISIONAL — {kind.strip().upper()}"


def shot_marker_name(sw: str, v: dict) -> str:
    """The shot marker's NAME — the one place the plan and the verify gate must
    agree. RM-10: an unapproved take carries its outcome in the name. 0.9.0:
    provisional footage then carries its label, after any outcome suffix —
    "shot 2 · PENDING TAKE · PROVISIONAL — UNREVIEWED"."""
    outcome = (v.get("outcome") or "").strip().lower()
    base = f"{sw} {v.get('shotNumber', '?')}"
    name = base + (f" · {outcome.upper()} TAKE" if outcome and outcome != "approved" else "")
    label = provisional_label(v)
    return name + (f" · {label}" if label else "")


def marker_names_shot(name: str, base: str) -> bool:
    """Does a marker named `name` name the shot whose base name is `base`
    ("shot 2")? The naming CONTRACT is the base: a timeline built before 0.6.0
    (no suffix), an approved take, and one built after ("shot 2 · PENDING
    TAKE") all name their own shot. So the name is the base, or the base and
    ONE outcome suffix, " · <outcome> TAKE".

    The outcome is the studio's word, not a vocabulary this repo owns, so any
    text is one: capitals, `_` and `-` only left "shot 2 · NEEDS WORK TAKE"
    unrecognised, and a correct build failed the naming row [audit 2026-09-12
    R-9]. The base comes from the manifest and is never guessed from the name:
    shot numbers are free text, and cutting at the first " · " failed a correct
    "shot 2 · alt · PENDING TAKE" and passed it for shot 2 [Codex 2026-10-31].
    An outcome holding "·" fails the row; the studio writes none.

    0.9.0 adds ONE optional tail after either form, the provisional label
    (" · PROVISIONAL — APPROVED" / " · PROVISIONAL — UNREVIEWED"). Every name
    this accepted before still matches: both groups are optional, and the
    outcome group is the old pattern unchanged. Whether a shot SHOULD carry the
    label is the provisional row's business, not this one's."""
    name = name or ""
    return name == base or re.fullmatch(
        re.escape(base) + r"(?:\s·\s[^·]+ TAKE)?(?:\s·\sPROVISIONAL — (?:APPROVED|UNREVIEWED))?",
        name) is not None


# ---------------------------------------------------------------------------
# selected portions (0.9.0, OSIDE Package 5)
# ---------------------------------------------------------------------------

# The owner's ruling 1: timeline conformance of a trimmed clip may differ by
# one frame. The gate holds the trimmed interval and every clip start to this,
# and never lets the error ACCUMULATE along V1.
PORTION_TOLERANCE = 1
# Rates closer than this are the SAME rate for a portion. Deliberately not
# sfx._SAME_RATE (0.05): Resolve conforms a 24 fps clip on a 23.976 timeline by
# duration — 121 source frames lay 120 (CLAUDE.md anti-pattern 7), 48 lay 47
# (the 47-frame observation) — so for a trim, 24 and 23.976 differ.
_PORTION_SAME_RATE = 1e-3
# Resolve reports NTSC rates rounded ("23.976"); the clip's frames tick at the
# exact rate. Exact arithmetic on the rounded rate would put a boundary a hair
# off the real frame edge.
_NTSC = {round(n * 1000 / 1001, 3): Fraction(n * 1000, 1001) for n in (24, 30, 48, 60, 120)}


def _exact(x) -> Fraction:
    """A JSON number or reported rate as the decimal it was WRITTEN as —
    1.01 is 101/100, not the binary float nearest it. Round 1 (Codex,
    2026-12-01): a float epsilon applied both ways let 1.00000001 s round DOWN
    to frame 24; exact arithmetic needs no slack, so none can point outward."""
    if isinstance(x, int):
        return Fraction(x)
    return Fraction(repr(float(x)))


def _exact_rate(fps) -> Fraction:
    f = float(fps)
    return _NTSC.get(round(f, 3), _exact(f)) if abs(f - round(f, 3)) < 1e-9 else _exact(f)


def has_portion(v: dict) -> bool:
    return isinstance(v, dict) and v.get("portion") is not None


def portion_item_frames(start_s: float, end_s: float | str, item_fps: float,
                        item_frames: int | None = None) -> tuple[int, int | None]:
    """A portion's seconds → (startFrame, endFrame) in the ITEM's own frames,
    endFrame EXCLUSIVE (AppendToTimeline's clip-info unit; measured 2026-08-16:
    endFrame 47 lands 47 frames).

    The owner's ruling 1: the start rounds UP and the exclusive end rounds DOWN,
    so a frame only partly inside the portion is left out at both ends and
    footage the director excluded never reappears. EXACT arithmetic (seconds as
    written, NTSC rates as their true fractions), so no tolerance can move a
    bound outward. `start == end` after rounding is an interval with no whole
    frame — the caller refuses it."""
    rate = _exact_rate(item_fps)
    end = item_frames if end_s == "picture" else math.floor(_exact(end_s) * rate)
    return math.ceil(_exact(start_s) * rate), end


def portion_lay(start_frame: int, end_frame: int, item_fps: float, timeline_fps: float) -> dict:
    """What V1 should hold for item frames [start_frame, end_frame).

    `in` / `out`: the interval in TIMELINE frames, unrounded — the left offset
    and exclusive out the gate holds the read-back to (±1 frame, ruling 1).
    `length` / `leftOffset`: whole timeline frames, the PLAN's estimate of the
    lay (floored by duration like sfx.expected_lay) that positions the clips,
    pins and cues after it. A different rate conforms by duration — measured for
    audio only (25 fps WAV on 60 fps, 2026-10-25), NOT yet for a trimmed video
    clip; the FLOWTEST check measures it."""
    n = max(0, int(end_frame) - int(start_frame))
    if abs(float(item_fps) - float(timeline_fps)) < _PORTION_SAME_RATE:
        k = Fraction(1)
    else:
        k = _exact_rate(timeline_fps) / _exact_rate(item_fps)
    return {"length": math.floor(n * k), "leftOffset": math.floor(int(start_frame) * k),
            "in": round(float(int(start_frame) * k), 3), "out": round(float(int(end_frame) * k), 3),
            "tolerance": PORTION_TOLERANCE}


def _secs(x) -> str:
    return f"{float(x):g}"


def portion_problem(index: int, v: dict, start_frame: int, end_frame: int, item_fps: float,
                    item_frames: int | None) -> str | None:
    """Why this portion cannot be laid, as the README error-table sentence, or
    None. Only decidable once the clip's own rate is known (the media pool, or
    ffprobe), which is why the loader cannot ask it.

    The end is held against the clip in SECONDS, unrounded (round 1): rounding
    the end down first let a portion ending 0.01 s past a 4 s clip pass."""
    p = v.get("portion") or {"start": 0, "end": "picture"}
    name = _basename(v.get("file"))
    if end_frame <= start_frame:
        if p["end"] == "picture":
            return (f"manifest.videos[{index}].portion from {_secs(p['start'])} s to picture end holds no "
                    f"whole frame of {name} at its {float(item_fps):g} fps — move the start earlier.")
        return (f"manifest.videos[{index}].portion {_secs(p['start'])}–{_secs(p['end'])} s holds no whole "
                f"frame of {name} at its {float(item_fps):g} fps — widen the portion in the studio, or clear it "
                "to lay the whole clip.")
    if p["end"] != "picture" and item_frames is not None and _exact(p["end"]) * _exact_rate(item_fps) > int(item_frames):
        return (f"manifest.videos[{index}].portion ends at {_secs(p['end'])} s, past the end of {name} "
                f"({int(item_frames)} frames at {float(item_fps):g} fps) — set the portion again in the studio.")
    return None


# item_lookup's source when the pool holds a clip of this NAME but none whose
# File Path is the package's file (round 2): a namesake is never trimmed.
NOT_THE_PACKAGE_FILE = "not this package's file"


def portion_not_package_file(index: int, v: dict) -> str:
    name = _basename(v.get("file"))
    return (f"manifest.videos[{index}].portion cannot be laid: the media pool's {name} is not this package's "
            f"file (no {name} in the bin has its File Path), so its frames would be another clip's — import "
            "the package again, then build again.")


def portion_unverifiable(index: int, v: dict) -> str:
    """The real build's refusal when the clip's own rate or length is unknown
    (round 1): its frames would be a guess, and a guess is never sent."""
    return (f"manifest.videos[{index}].portion cannot be laid: Resolve did not report the frame rate or "
            f"length of {_basename(v.get('file'))}, so its frames would be a guess — check the clip opens in "
            "Resolve, then build again.")


def portion_row(index: int, manifest: dict, v: dict, item_fps: float | None, item_frames: int | None,
                rate_source: str, timeline_fps: float, timeline_fps_measured: bool = True,
                media_id: str | None = None) -> dict:
    """One portion, decided: its item frames, what V1 should hold, and why it
    cannot be laid when it cannot. `item_fps` None means the clip's rate is not
    known (offline with no ffprobe answer, or a pool that will not say): the
    frames are then ESTIMATED at the timeline rate for the plan's positions and
    flagged. A dry run warns; a real build REFUSES (`unverifiable`) before any
    append, and the gate never certifies an estimate."""
    # A shared whole entry is appended bare, but the gate still needs the
    # interval and pool identity it should read back for that occurrence.
    p = v.get("portion") or {"start": 0, "end": "picture"}
    estimated = not item_fps
    rate = float(item_fps) if item_fps else float(timeline_fps)
    s, e = portion_item_frames(p["start"], p["end"], rate, item_frames)
    lay = portion_lay(s, e, rate, timeline_fps) if e is not None else {
        "length": None, "leftOffset": None, "in": None, "out": None, "tolerance": PORTION_TOLERANCE}
    row = {"shot": display_name(manifest, v), "file": _basename(v.get("file")),
           "start": p["start"], "end": p["end"], "startFrame": s, "endFrame": e,
           "itemFps": rate, "itemFpsSource": "estimate (timeline rate)" if estimated else rate_source,
           "itemFrames": item_frames, "timelineFps": float(timeline_fps), **lay}
    if not timeline_fps_measured:
        row["timelineFpsSource"] = "not read off the timeline"
    if media_id is not None:
        row["mediaId"] = media_id
    if rate_source == NOT_THE_PACKAGE_FILE:
        row["itemFpsSource"] = NOT_THE_PACKAGE_FILE
        row["unverifiable"] = portion_not_package_file(index, v)
    elif estimated or item_frames is None:
        row["unverifiable"] = portion_unverifiable(index, v)
    problem = portion_problem(index, v, s, e, rate, item_frames) if e is not None else None
    if problem and estimated:
        row["warning"] = problem + " (estimated at the timeline rate — the build decides at the clip's own)"
    elif problem:
        row["problem"] = problem
    return row


def no_frame_reason(vf: str | int | None, starts_by_file: dict, start) -> str:
    """WHY a row has no frame — the clip is not on V1, or it IS planned but its
    position cannot be computed because a clip before it has no measurable
    duration. Before 0.6.0 both cases said "shot has no clip on V1", so an
    offline dry run without ffprobe blamed a clip that was on disk and planned
    (audit 2026-09-06 RM-11); `durationSource: "unknown"` was the only tell."""
    if vf not in starts_by_file:
        return "no frame (shot has no clip on V1)"
    if start is None:
        return ("frame unknown — the clip is planned on V1 but a clip before it has no "
                "measurable duration (durationSource unknown: is ffprobe on PATH?)")
    return "no frame"


def cumulative_starts(durations: list) -> list:
    """Timeline-relative start of each clip in append order; None once any
    earlier duration is unknown (the position cannot be computed past a gap)."""
    starts, cursor = [], 0
    for d in durations:
        starts.append(cursor)
        if cursor is None or d is None:
            cursor = None
        else:
            cursor += int(d)
    return starts


def vo_rows(manifest: dict, starts_by_file: dict, planned_files: set,
            on_disk: dict, in_bin: dict) -> list[dict]:
    """One row per VO LAY (a take pinned to several shots is laid once per
    shot). mode: underShot | atHead — the same split build_timeline reports.

    The row names the LANE its door uses: a board-wide take rides `VO` (the
    spine), a pinned take rides `VO PINS`. They overlap in time — a spine is
    often as long as the finished piece — so one track cannot hold both, and
    laying them together refused every pin to the tail [measured 2026-09-08].
    Neither ever rides A1: the shot clips' embedded audio owns it.

    A plan names the lane FAMILY. Pins that collide with each other open
    `VO PINS 2`, `VO PINS 3`… and which take lands where is decided at build
    time against the real track, never guessed here."""
    rows = []
    entries = VideoEntries(manifest)
    for a in manifest.get("audio") or []:
        fname = _basename(a["file"])
        common = {
            "file": a["file"], "label": a.get("label"),
            "onDisk": on_disk.get(fname), "inBin": in_bin.get(fname),
        }
        placements = a.get("placements") or []
        laid = False
        for p in placements:
            key = entries.target(p)
            if key in planned_files:
                laid = True
                v = entries.by_key.get(key)
                rows.append({
                    **common, "track": VO_PINS_TRACK_NAME, "mode": "underShot",
                    "targetShot": display_name(manifest, v) if v else key,
                    "targetFile": p.get("videoFile"),
                    "startFrame": starts_by_file.get(key),
                })
        if not laid:
            reason = "no placements (board-wide VO)" if not placements else "pinned shot has no clip in this package"
            rows.append({
                **common, "track": VO_TRACK_NAME, "mode": "atHead", "targetShot": None, "targetFile": None,
                "startFrame": 0, "reason": reason,
            })
    return rows


def cue_rows(manifest: dict, cues: list, starts_by_file: dict, durations_by_file: dict,
             fps: float) -> list[dict]:
    """Range-marker rows for the dialogue cues, timeline-relative frames.

    Lines under one shot are laid back to back from the shot's first frame
    (+CUE_FRAME_OFFSET), each as long as its estimate — or the shot itself
    when the cue carries no estimate. A cue whose shot has no clip on the
    timeline gets frame None and is reported, not placed.
    """
    entries = VideoEntries(manifest)
    colors = cue_color_map(c["speaker"] for c in cues)
    cursor_by_file: dict = {}
    rows = []
    for c in cues:
        vf = _basename(c.get("videoFile") or "")
        key = entries.target(c)
        v = entries.by_key.get(key)
        start = starts_by_file.get(key)
        shot_len = durations_by_file.get(key)
        duration = seconds_to_frames(c.get("estSeconds"), fps)
        duration_source = "estimate"
        if duration is None:
            # A cue with no `Est s` used to claim the WHOLE SHOT, which then
            # cascaded every following cue off the end of it and swallowed every
            # text task on that shot. A nominal second is the honest reservation
            # for a line whose length nobody measured [audit 2026-08-24].
            duration, duration_source = seconds_to_frames(1.0, fps), "nominal"
        shot = display_name(manifest, v) if v else (vf or None)
        row = {
            "shot": shot, "file": vf or None, "duration": duration,
            **({"videoIndex": key} if isinstance(key, int) else {}),
            "durationSource": duration_source, "color": colors[c["speaker"]],
            "name": c["speaker"], "note": c["line"],
        }
        if start is None:
            rows.append({**row, "frame": None, "limit": None,
                         "reason": no_frame_reason(key, starts_by_file, start)})
            continue
        offset = cursor_by_file.get(key, CUE_FRAME_OFFSET)
        # NEVER LET A CUE LAND PAST ITS OWN CLIP. text_task_rows has enforced
        # this since 0.4.0 and the changelog gives the reason — "a marker sitting
        # on the next shot would tell the editor to title the wrong picture,
        # which is worse than no marker". The identical sentence is true of a
        # line of dialogue, and the guard was simply never retrofitted here: two
        # ordinary lines under a five-second generated shot put cue 2 on the next
        # shot and cue 3 past the end of the timeline, silently [audit
        # 2026-08-24]. `limit` carries the boundary through to the placement
        # nudge, which would otherwise walk across it anyway.
        if shot_len is not None and offset >= shot_len:
            rows.append({**row, "frame": None, "limit": None,
                         "reason": "no room left in this shot for its dialogue"})
            continue
        cursor_by_file[key] = offset + (duration or 1)
        rows.append({**row, "frame": start + offset,
                     "limit": (start + shot_len) if shot_len is not None else None})
    return rows


def text_task_rows(manifest: dict, tasks: list, cue_marker_rows: list,
                   starts_by_file: dict, durations_by_file: dict) -> list[dict]:
    """Point-marker rows for the in-frame-text worklist, timeline-relative.

    PLACED AFTER THE CUES, and that is the whole subtlety. Resolve keeps one
    marker per frame; shot 1's Blue marker owns frame 0 and the dialogue cues
    cascade forward from frame 1 for as long as their estimates run. So the
    frames a text task may use are computed from the cue rows ALREADY BUILT for
    the same shot — start after the last one ends — rather than from a fixed
    offset that would fight them on any shot carrying dialogue.

    A task whose shot has no clip on the timeline gets frame None and is
    reported. A task whose free frame would fall past the end of its own clip
    also gets None WITH ITS REASON: a marker sitting on the next shot would tell
    the editor to title the wrong picture, which is worse than no marker.
    """
    entries = VideoEntries(manifest)
    # the first frame each file is free from, after its cues have been laid
    free_from: dict = {}
    for c in cue_marker_rows:
        key = _row_key(c)
        if key is None or c.get("frame") is None:
            continue
        end = int(c["frame"]) + max(1, int(c.get("duration") or 1))
        free_from[key] = max(free_from.get(key, 0), end)

    rows = []
    for t in tasks:
        vf = _basename(t.get("videoFile") or "")
        key = entries.target(t)
        v = entries.by_key.get(key)
        start = starts_by_file.get(key)
        shot_len = durations_by_file.get(key)
        identity = {"videoIndex": key} if isinstance(key, int) else {}
        name = f"Text: {t['text']}"
        note = "; ".join(x for x in (
            t["text"] and f'"{t["text"]}"',
            t.get("shotNumber") and f"shot {t['shotNumber']}",
            "lay this as a title over the clip — the generation deliberately did not render it",
        ) if x)

        if start is None:
            rows.append({**identity, "shot": (display_name(manifest, v) if v else (vf or None)),
                         "file": vf or None, "frame": None, "limit": None,
                         "name": name, "note": note,
                         "reason": no_frame_reason(key, starts_by_file, start)})
            continue

        offset = max(free_from.get(key, 0) - start, TEXT_TASK_FRAME_OFFSET)
        frame = start + offset
        # never let a task land past its own clip
        if shot_len is not None and offset >= shot_len:
            rows.append({**identity, "shot": display_name(manifest, v) if v else vf, "file": vf,
                         "frame": None, "limit": None, "name": name, "note": note,
                         "reason": "no free frame inside this shot (its cues fill it)"})
            continue
        free_from[key] = start + offset + 1
        # `limit` carries this decision through to add_text_task_markers. The
        # planner's guard alone was not enough: the 12-frame placement nudge knew
        # nothing about the clip and walked a correctly-planned task onto the next
        # shot anyway, reporting it `placed` [audit 2026-08-24].
        rows.append({**identity, "shot": display_name(manifest, v) if v else vf, "file": vf,
                     "frame": frame, "name": name, "note": note,
                     "limit": (start + shot_len) if shot_len is not None else None})
    return rows


def plan_timeline(manifest: dict, base: str, timeline_name: str, cues: list,
                  fps: float, fps_source: str, resolve_connected: bool,
                  bin_lookup, duration_lookup, bin_unknown: str = BIN_UNKNOWN_OFFLINE,
                  target_project: dict | None = None, text_tasks: list | None = None,
                  item_lookup=None) -> dict:
    """What build_timeline would lay down, decided from the manifest + disk +
    (optionally) the media pool. Never touches Resolve.

    bin_lookup(kind, basename)  -> True | False | None   (None = cannot look:
        Resolve not connected, or the target project is not the open one —
        `bin_unknown` is the wording the rows then carry, and wouldBuild is
        judged on disk presence alone)
    duration_lookup(video_entry, abs_path) -> (frames | None, source_str)
    target_project: {"name", "exists", "current"} when the caller named one
    item_lookup(video_entry, abs_path) -> (item_fps | None, item_frames | None, source_str)
        asked for a portion or a shared source: the clip's own
        rate and length decide its item frames. A package without portions
        never calls it, so its plan is the 0.8.3 plan byte for byte.
    """
    entries = VideoEntries(manifest)
    videos = entries.videos
    audio = manifest.get("audio") or []
    unknown = bin_unknown

    clips, missing, durations = [], [], []
    intervals = []
    source_info = {}
    for i, v in enumerate(videos):
        fname = _basename(v["file"])
        abs_path = os.path.join(base, v["file"])
        on_disk = os.path.isfile(abs_path)
        in_bin = bin_lookup("videos", fname)
        portion = None
        if i in entries.interval_indices:
            # A PORTION'S LENGTH, NOT THE CLIP'S, sets every later start, VO pin
            # and cue frame. The whole-clip length stays on the row for the
            # reader (`clipFrames`).
            if abs_path not in source_info:
                source_info[abs_path] = item_lookup(v, abs_path) if item_lookup else (None, None, "unknown")
            ifps, iframes, isrc = source_info[abs_path]
            interval = portion_row(i, manifest, v, ifps, iframes, isrc, fps)
            if isinstance(entries.keys[i], int):
                interval["videoIndex"] = i
            intervals.append(interval)
            dur, src = interval["length"], isrc
            if has_portion(v):
                portion = interval
                src = "portion"
                if isinstance(entries.keys[i], int) or portion["end"] == "picture":
                    # The whole source length shown beside this edit is also
                    # measured on the picture, even when audio runs longer.
                    whole = portion_lay(0, iframes, ifps, fps)["length"] if iframes is not None and ifps else None
                else:
                    whole, _ = duration_lookup(v, abs_path)
        else:
            dur, src = duration_lookup(v, abs_path)
        durations.append(dur)
        if not on_disk:
            missing.append({"file": v["file"], "where": "disk"})
        if in_bin is False:
            missing.append({"file": v["file"], "where": "bin"})
        clips.append({
            "index": i + 1,
            "shot": display_name(manifest, v),
            "shotNumber": v.get("shotNumber"),
            "file": v["file"],
            "onDisk": on_disk,
            "inBin": unknown if in_bin is None else in_bin,
            "durationFrames": dur,
            "durationSource": src,
            **({"clipFrames": whole, "portion": portion} if portion else {}),
        })
    starts = cumulative_starts(durations)
    for c, s in zip(clips, starts):
        c["startFrame"] = s

    # only clips that will actually be appended count as targets: the build
    # reads the BIN, so the bin decides when Resolve is there; the disk stands
    # in for it when it is not
    planned = {key for key, c in zip(entries.keys, clips)
               if c["inBin"] is True or (c["inBin"] is not False and c["onDisk"])}
    starts_by_file = {key: c["startFrame"] for key, c in zip(entries.keys, clips) if key in planned}
    durations_by_file = dict(zip(entries.keys, durations))

    a_on_disk, a_in_bin = {}, {}
    for a in audio:
        fname = _basename(a["file"])
        a_on_disk[fname] = os.path.isfile(os.path.join(base, a["file"]))
        b = bin_lookup("audio", fname)
        a_in_bin[fname] = unknown if b is None else b
        if not a_on_disk[fname]:
            missing.append({"file": a["file"], "where": "disk"})
        if b is False:
            missing.append({"file": a["file"], "where": "bin"})

    sw = shot_word(manifest)
    markers = []
    for key, c, v in zip(entries.keys, clips, videos):
        if key not in planned:
            continue
        note = v.get("description") or ""
        if v.get("vo"):
            note = f"{note}\nVO: {v['vo']}".strip()
        # RM-10 (audit 2026-09-06): OSIDE deliberately exports UNAPPROVED takes
        # and warns; the MCP laid a `pending` clip on V1 with nothing on the
        # timeline saying so. The marker keeps the shot colour and tag (identity
        # is the tag, Resolve's palette is spoken for) and carries the outcome
        # in its NAME and the head of its note, where the editor reads.
        outcome = (v.get("outcome") or "").strip().lower()
        unapproved = bool(outcome) and outcome != "approved"
        name = shot_marker_name(sw, v)
        if unapproved:
            note = f"UNAPPROVED TAKE (outcome: {outcome}) — exported on purpose, not a dailies verdict.\n{note}".strip()
        # 0.9.0, the owner's ruling 2: provisional footage is said at the HEAD
        # of the note too, above the outcome line it keeps. Blue and the tag
        # stay; no clip colour.
        label = provisional_label(v)
        if label:
            note = f"{label} — {PROVISIONAL_NOTE[v['provisional'].strip().lower()]}\n{note}".strip()
        row = {
            "frame": c["startFrame"], "color": SHOT_MARKER_COLOR, "duration": 1,
            "name": name, "note": note, "shot": c["shot"],
            "file": _basename(c["file"]), "outcome": outcome or None,
            **({"provisional": v["provisional"].strip().lower()} if label else {}),
        }
        if c["startFrame"] is None:
            # RM-11: a row without a frame says why, never a bare null
            row["reason"] = no_frame_reason(key, starts_by_file, None)
        markers.append(row)

    vo = vo_rows(manifest, starts_by_file, planned, a_on_disk, a_in_bin)
    cue_list = cue_rows(manifest, cues, starts_by_file, durations_by_file, fps)
    # AFTER the cues, and from their laid rows — see text_task_rows on why a
    # fixed offset would fight them on any shot that carries dialogue.
    # `text_tasks` defaults to None so every existing caller keeps working.
    text_task_list = text_task_rows(
        manifest, text_tasks or [], cue_list, starts_by_file, durations_by_file,
    )

    portion_rows = [c["portion"] for c in clips if c.get("portion")]
    problems = [r["problem"] for r in intervals if r.get("problem")]
    # A portion whose clip rate or length Resolve would not give: the real
    # build refuses it before any append (round 1). Connected, the plan says
    # so with wouldBuild False; offline the pool was never asked, so it warns.
    unverifiable = [r["unverifiable"] for r in intervals if r.get("unverifiable")]
    would_build = (not missing and len(planned) == len(videos) and not problems
                   and not (unverifiable and resolve_connected)
                   and all(r["endFrame"] is not None for r in intervals))
    extra = {}
    if portion_rows:
        # keys only a package WITH portions carries, so a v1 plan is unchanged
        extra["portions"] = portion_rows
    if problems:
        extra["portionProblems"] = problems
    if unverifiable:
        extra["portionUnverifiable"] = unverifiable
    return {
        "timeline": timeline_name,
        "resolveConnected": resolve_connected,
        "targetProject": target_project,
        "voTrack": VO_TRACK_NAME,
        "fps": fps,
        "fpsSource": fps_source,
        "clips": clips,
        "markers": markers,
        "vo": vo,
        "cueMarkers": cue_list,
        "textTaskMarkers": text_task_list,
        "missing": missing,
        "wouldBuild": would_build,
        **extra,
    }


def summarize(plan: dict) -> dict:
    """The count fields build_timeline has always returned, from a plan."""
    vo = plan["vo"]
    return {
        "timeline": plan["timeline"],
        "clips": len(plan["markers"]),  # one shot marker per appended clip
        "markers": len(plan["markers"]),
        "voClips": len(vo),
        "voUnderShot": sum(1 for r in vo if r["mode"] == "underShot"),
        "voAtHead": sum(1 for r in vo if r["mode"] == "atHead"),
        "voLoose": 0,
        "voLooseLabels": [],
        "cueMarkers": len(plan["cueMarkers"]),
        # .get: a plan built by an older caller has no such key, and a KeyError
        # here would take down a build over an advisory worklist.
        "textTaskMarkers": len(plan.get("textTaskMarkers") or []),
    }


# ---------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------

def _is_shot_marker(m: dict) -> bool:
    tag = m.get("customData") or ""
    # timelines built before markers were tagged: a bare Blue marker is a shot
    return tag == SHOT_TAG or (not tag and m.get("color") == SHOT_MARKER_COLOR)


def _is_cue_marker(m: dict) -> bool:
    return (m.get("customData") or "") == CUE_TAG


def _is_text_task_marker(m: dict) -> bool:
    return (m.get("customData") or "") == TEXT_TASK_TAG


def _is_stock_marker(m: dict) -> bool:
    return (m.get("customData") or "") == STOCK_TAG


def _placeable(rows: list | None) -> int | None:
    """How many planned marker rows actually CARRY a frame — i.e. what the build
    intended to place, as opposed to how many lines the worklist CSV holds.

    The gate used to score `found` against the raw CSV count, so a cue or text
    task the planner deliberately refused (no room inside its own shot) was
    counted as a failure and the whole build reported FAIL for behaving exactly
    as designed [audit 2026-08-24]. Returns None when no plan was handed over,
    and the caller falls back to the old count."""
    if rows is None:
        return None
    return sum(1 for r in rows if r.get("frame") is not None)


def evaluate_verify(manifest: dict, cues: list, observed: dict, cues_expected: bool = True,
                    text_tasks: list | None = None, planned_cues: list | None = None,
                    planned_text_tasks: list | None = None, stock_intent: str | None = None,
                    sidecar_warnings: list | None = None, fps: float | None = None,
                    portions: list | None = None, authored_cues: list | None = None,
                    authored_text_tasks: list | None = None) -> dict:
    """The acceptance gate. observed:
        {"binVideos": set|None, "binAudio": set|None,
         "timeline": {"name", "v1": [{"name","start","duration"}],
                      "a1": [{"name","start"}],
                      "audioTracks": [{"index","name","items":[{"name","start"}]}],
                      "markers": {frame: {...}}} | None}
    VO takes are looked for on EVERY audio track (`audioTracks`; `a1` alone
    for older observations) and each VO row names the track the take sits on.
    `fps` is the timeline's measured rate, which the VO length row converts
    seconds at; None falls back to the kind's default (KIND_FPS).
    `portions` (0.9.0): one `portion_row` per video carrying a portion, decided
    at the clip's OWN rate (verify_import reads it off the media pool), plus
    `hasAudio` when the clip is known to carry sound. V1 items then carry
    `leftOffset`. A package with portions handed no rows FAILS its trim rows:
    a gate that cannot know the intended frames certifies nothing.
    Returns {"checks": [{check, expected, found, pass, ...}], "overall", "report"}
    — `report` is the pre-v2 shape, kept for callers that read it.
    """
    checks = []

    def check(name, expected, found, ok, **extra):
        checks.append({"check": name, "expected": expected, "found": found, "pass": bool(ok), **extra})
        return bool(ok)

    videos = manifest.get("videos") or []
    audio = manifest.get("audio") or []
    video_names = [_basename(v["file"]) for v in videos]
    audio_names = [_basename(a["file"]) for a in audio]

    report = {}
    for key, names, present in (("videos", list(dict.fromkeys(video_names)), observed.get("binVideos")),
                                ("audio", audio_names, observed.get("binAudio"))):
        present = set(present or [])
        missing = [n for n in names if n not in present]
        report[key] = {"expected": len(names), "found": len(names) - len(missing), "missing": missing}
        check(f"{key} in bin", len(names), len(names) - len(missing), not missing, missing=missing)

    tl = observed.get("timeline")
    if not tl:
        report["timeline"] = None
        for name in ("V1 clip count", "V1 clip order", "no stray V1 clips", "shot markers", "shot marker positions", "cue markers", "text-task markers"):
            check(name, None, None, False, detail="no timeline")
        for a in audio:
            check(f"VO {_basename(a['file'])}", None, None, False, detail="no timeline")
        return {"checks": checks, "overall": "FAIL", "report": report}

    v1 = tl.get("v1") or []
    audio_tracks = tl.get("audioTracks")
    if not audio_tracks:
        audio_tracks = [{"index": 1, "name": "A1", "items": tl.get("a1") or []}]
    markers = tl.get("markers") or {}
    v1_names = [it["name"] for it in v1]
    report["timeline"] = {"name": tl.get("name"), "videoClips": len(v1), "markers": len(markers)}

    check("V1 clip count", len(video_names), len(v1), len(v1) == len(video_names))
    in_package = [n for n in v1_names if n in set(video_names)]
    first_diff = next((i for i, (a, b) in enumerate(zip(in_package, video_names)) if a != b), None)
    check("V1 clip order", video_names, in_package, in_package == video_names,
          firstDivergence=first_diff)
    strays = [n for n in v1_names if n not in set(video_names)]
    check("no stray V1 clips", [], strays, not strays)

    # every pinned VO lay sits on its shot's first frame (zero tolerance).
    # Unpinned takes (spine, board-wide) are MEANT for the head, but a track
    # holds one clip per frame, so a second head take is appended loose by
    # design — those rows pass on presence and report where the take sits.
    # Takes are looked for on every audio track; the row names the track.
    entries = VideoEntries(manifest)
    v1_start = {key: it["start"] for key, it in entries.observed(v1).items()}
    audio_by_name: dict = {}   # name -> [(start, track label)]
    for tr in audio_tracks:
        label = f"A{tr.get('index')} {tr.get('name') or ''}".strip()
        for it in tr.get("items") or []:
            audio_by_name.setdefault(it["name"], []).append((it["start"], label, it.get("duration")))
    for a in audio:
        fname = _basename(a["file"])
        found = audio_by_name.get(fname, [])
        targets = []
        for p in a.get("placements") or []:
            key = entries.target(p)
            if key in v1_start:
                targets.append((_basename(p["videoFile"]), v1_start[key]))
        pinned = bool(targets)
        if not targets:
            targets = [("head", 0)]
        for label, expected in targets:
            if found:
                nearest, track, placed_frames = min(found, key=lambda ft: abs(ft[0] - expected))
                delta = nearest - expected
            else:
                nearest, track, delta, placed_frames = None, None, None, None
            ok = (delta == 0) if pinned else (nearest is not None)
            # `lengthFrames` rides the row so a FAIL is DIAGNOSABLE: a take that
            # moved is a relocation, a take that moved AND shrank is Resolve's
            # truncation mode (21.1.0.14, 2026-09-08 — an append onto an occupied
            # frame lands at the track tail cut to ~min(recordFrame, clipLength)).
            check(f"VO {fname} @ {label}", expected, nearest, ok, delta=delta, track=track,
                  lengthFrames=placed_frames,
                  rule="pinned: exact frame" if pinned else "unpinned: present on an audio track (head when free)")
            # NARRATION MUST NOT BE ON A1. The `vo_track` feature exists because
            # the 2026-08-16 live walk found A1 already full of the shot clips'
            # embedded audio, so Resolve accepted the append and placed nothing.
            # The gate looked on every track (right, so a take is always found)
            # and reported which one — but never asserted it, so narration back
            # on A1 PASSed: the exact defect the feature was built to prevent
            # [audit 2026-08-24].
            if track is not None:
                on_a1 = track.split()[0] == "A1"
                check(f"VO {fname} not on A1", f"a track named {VO_TRACK_NAME}", track, not on_a1,
                      rule="narration rides its own track; A1 is the shot clips' embedded audio")
                # A PINNED TAKE MUST NOT SHARE THE SPINE'S LANE. A board-wide
                # narration is often as long as the whole piece, so a pin laid
                # on `VO` behind it is refused and slid to the tail — the exact
                # failure this split removes [measured 2026-09-08]. The frame
                # row above catches the slide; this one names the CAUSE, so a
                # regression reads as "back on the spine" and not as a mystery
                # 169-frame delta.
                if pinned:
                    lane = track.split(" ", 1)[1].strip() if " " in track else track
                    check(f"VO {fname} rides a pins lane",
                          f"a track named {VO_PINS_TRACK_NAME}[ n]", track,
                          lane.upper().startswith(VO_PINS_TRACK_NAME),
                          rule="pinned takes checkerboard on their own lanes; VO carries the spine")
            # THE ONE LENGTH CASE THE ROWS ABOVE CANNOT SEE. Every check so far
            # compares a START frame. Resolve's truncation mode always MOVES the
            # clip too, so it already reds — except for a take that landed on its
            # exact frame and is short anyway (a re-cut file, a bad export, a
            # mode we have not measured). That is the only uncovered gap, so it
            # is the only thing asserted here.
            #
            # Deliberately narrow. `durationSeconds` is the exporter's DB value
            # and the placed length is the conformed file, so the two disagree by
            # a frame or so honestly (a 3.1 s take lands 75 where the floor gives
            # 74) — hence the slack, the one-sided test (short only; longer is
            # conform rounding), and pinned-only (an unpinned take is MEANT to
            # slide, and its length is nobody's contract).
            #
            # The length is in TIMELINE frames, so the seconds convert at the rate
            # the timeline actually runs at, measured by verify_import. The kind's
            # default rate was only right while the timeline happened to match it:
            # a 3.1 s take wants 186 frames on a 60 fps timeline but 74 at the
            # cinematic default, so a take cut to 1.2 s passed [audit 2026-09-12 R-6].
            if pinned and delta == 0 and placed_frames is not None:
                rate = float(fps) if fps else kind_fps(manifest)
                want = seconds_to_clip_frames(a.get("durationSeconds"), rate)
                if want is not None:
                    short_by = want - int(placed_frames)
                    check(f"VO {fname} length", want, int(placed_frames),
                          short_by <= VO_LENGTH_SLACK, shortBy=short_by, track=track, fps=rate,
                          rule=f"a pinned take on its own frame may not be over {VO_LENGTH_SLACK} frames short")

    shot_frames = sorted(f for f, m in markers.items() if _is_shot_marker(m))
    expected_frames = sorted(v1_start.values())
    check("shot markers", len(video_names), len(shot_frames), len(shot_frames) == len(video_names))
    # RM-10: unapproved takes on V1 are NAMED in the gate — an advisory row
    # (pass stays true: OSIDE exported them on purpose and warned), so the
    # verdict carries what the timeline holds instead of a green over it
    unapproved_takes = [display_name(manifest, v) for v in videos
                        if (v.get("outcome") or "").strip().lower() not in ("", "approved")]
    check("unapproved takes on V1", 0, len(unapproved_takes), True,
          detail=("advisory — " + ", ".join(unapproved_takes)) if unapproved_takes else "none",
          advisory=True)
    check("shot marker positions", expected_frames, shot_frames, shot_frames == expected_frames)

    # BIND EACH MARKER TO THE SHOT IT NAMES. The two rows above compare sorted
    # frame MULTISETS, so rotating every shot marker onto a different clip left
    # both of them green and the whole gate PASSed a timeline where every marker
    # named the wrong picture [audit 2026-08-24]. The marker's name is observed
    # and carried; it was simply never read. This is the row that makes a
    # mis-zipped build (markers stamped onto the wrong clips) visible.
    sw = shot_word(manifest)
    expected_named = {}
    for key, v in entries.by_key.items():
        if key in v1_start:
            expected_named[v1_start[key]] = f"{sw} {v.get('shotNumber', '?')}"
    # Only TAGGED markers are held to the naming contract. A bare Blue marker
    # from a pre-0.2 timeline still counts as a shot marker (README: "a bare Blue
    # marker from a pre-0.2 timeline still counts"), and those were written
    # before this server named them — holding them to a name this version
    # invented would fail a timeline that is legitimately fine.
    tagged = {f: (m.get("name") or "") for f, m in markers.items()
              if (m.get("customData") or "") == SHOT_TAG}
    mismatched = sorted(
        f"frame {f}: expected {want!r}, found {tagged.get(f, '(no marker)')!r}"
        for f, want in expected_named.items() if f in tagged and not marker_names_shot(tagged[f], want)
    )
    check("shot markers name their own shot", expected_named, tagged, not mismatched,
          mismatched=mismatched,
          rule="tagged markers only; untagged pre-0.2 Blue markers are exempt")

    _portion_checks(check, manifest, v1, audio_tracks, portions)
    _provisional_check(check, manifest, v1_start, markers)

    # Cue and text-task rows are scored against WHAT THE BUILD INTENDED TO PLACE
    # (planned rows carrying a frame), not against the raw worklist — a
    # deliberately skipped row is a correct outcome, not a failure. The raw
    # counts remain the fallback for a caller that hands over no plan.
    cue_found = sum(1 for m in markers.values() if _is_cue_marker(m))
    planned_cue_count = _placeable(planned_cues)
    cue_expected = 0 if not cues_expected else (
        planned_cue_count if planned_cue_count is not None else len(cues))
    cue_skipped = (len(planned_cues) - planned_cue_count) if planned_cue_count is not None else 0
    # Round 2 (Codex 2026-12-01): a cue the TRIM left no room for was written
    # to sit inside its shot; it is not "skipped by design", and the count
    # does not stay green without it. Only a package with portions passes
    # `authored_cues`, so a v1 row is 0.8.3's.
    dropped = _dropped_by_trim(manifest, authored_cues, planned_cues) if cues_expected else []
    if dropped:
        cue_expected += len(dropped)
        cue_skipped -= len(dropped)
        check("cue markers", cue_expected, cue_found, cue_found == cue_expected,
              skippedByDesign=cue_skipped, droppedByTrim=len(dropped),
              detail=(f"handoff incomplete — {len(dropped)} cue(s) written inside a trimmed shot could not be "
                      "laid; see 'cues on trimmed shots as written'"))
    else:
        check("cue markers", cue_expected, cue_found, cue_found == cue_expected,
              skippedByDesign=cue_skipped)

    # In-frame text (2026-08-17). Checked only when the package HAS a worklist:
    # a package exported before the studio wrote one must still PASS, so an
    # empty list adds no row rather than a row asserting zero.
    if text_tasks:
        text_found = sum(1 for m in markers.values() if _is_text_task_marker(m))
        planned_text_count = _placeable(planned_text_tasks)
        text_expected = (planned_text_count if planned_text_count is not None
                         else len(text_tasks))
        text_skipped = (len(planned_text_tasks) - planned_text_count
                        if planned_text_count is not None else 0)
        check("text-task markers", text_expected, text_found, text_found == text_expected,
              skippedByDesign=text_skipped)
    _trimmed_cues_check(check, manifest, v1, markers, authored_cues if cues_expected else None,
                        planned_text_tasks, authored_text_tasks)

    # The film-stock intent is a SHIPPED feature (0.3.1) that had no gate row at
    # all — add_stock_marker can report `placed: False` and nothing noticed the
    # colourist's note had gone missing [audit 2026-08-24].
    if stock_intent:
        stock_found = sum(1 for m in markers.values() if _is_stock_marker(m))
        check("film-stock marker", 1, stock_found, stock_found == 1)

    # A manifest that NAMES a cue or text file which is not on disk is not an
    # error — the build must not block on an advisory worklist. But reporting
    # PASS without mentioning it turns a half-copied package into a clean
    # handoff. "Does not block" and "is not worth saying" are different claims.
    for w in (sidecar_warnings or []):
        check("worklist file present", "named by the manifest", w, False, detail=w)

    overall = "PASS" if all(c["pass"] for c in checks) else "FAIL"
    return {"checks": checks, "overall": overall, "report": report}


def portion_expectations(manifest: dict, item_info: dict, timeline_fps: float,
                         timeline_fps_measured: bool = True) -> list[dict]:
    """The gate's `portions`: one row per video carrying a portion. `item_info`
    maps a clip's basename to (item_fps | None, item_frames | None, has_audio |
    None, media_id | None[, source]) as the media pool reports it (a 3-tuple
    leaves the id unknown; `source` NOT_THE_PACKAGE_FILE when only a namesake
    is in the pool). `timeline_fps_measured` False: the rate is the template's,
    not Resolve's, so the conformed interval is an estimate and nothing is
    certified on it (round 1)."""
    rows = []
    entries = VideoEntries(manifest)
    for i in entries.interval_indices:
        v = entries.videos[i]
        ifps, iframes, audio, mid, src = (tuple(item_info.get(_basename(v.get("file"))) or ())
                                          + (None,) * 5)[:5]
        row = portion_row(i, manifest, v, ifps, iframes, src or "resolve", timeline_fps,
                          timeline_fps_measured=timeline_fps_measured, media_id=mid)
        row["hasAudio"] = audio
        if isinstance(entries.keys[i], int):
            row["videoIndex"] = i
        rows.append(row)
    return rows


def _uncertified(r: dict, it: dict | None) -> str | None:
    """Why a portion's V1 read-back cannot certify the director's frames, or
    None. Every reason is a thing nobody could read: an estimate is never a
    pass (round 1, Codex 2026-12-01)."""
    if r.get("problem"):
        return r["problem"]
    if r.get("itemFpsSource") == NOT_THE_PACKAGE_FILE:
        return "no media-pool item holds this package's file (a clip of the same name does), so there is nothing to certify"
    if str(r.get("itemFpsSource", "")).startswith("estimate"):
        return "the clip's own frame rate was not read, so the intended frames are an estimate"
    if r.get("itemFrames") is None:
        return "the clip's length was not read, so its end could not be held to it"
    if r.get("timelineFpsSource"):
        return "the timeline's frame rate was not read off Resolve (the template's was used), so the laid interval is an estimate"
    if it is None:
        return "not on V1"
    if it.get("sourceStartFrame") is None or it.get("sourceEndFrame") is None:
        return ("source frames unreadable — Resolve did not report which source frames it laid, and a trim "
                "is never certified on a conversion (round 4)")
    if r.get("mediaId") is None or it.get("mediaId") is None:
        return "which media-pool item the clip on V1 plays could not be read"
    if it["mediaId"] != r["mediaId"]:
        return "the clip on V1 plays a different media-pool item that shares its name"
    return None


def _frames(a: int, b: int) -> str:
    """Item frames [a, b) in words: "frame 71", "frames 70–71"."""
    return f"frame {a}" if b - a == 1 else f"frames {a}–{b - 1}"


def _source_misses(r: dict, it: dict, tol: int) -> tuple[list[str], list[int]]:
    """Round 4 (owner terms 86, FLOWTEST 2026-12-01): a trim is judged on the
    SOURCE frames Resolve reports it laid — sourceStartFrame and the EXCLUSIVE
    sourceEndFrame (a whole 120-frame clip reads 0..119 laid 119 long, a trim
    of [25,71) at the same rate as its timeline reads 25..71, FLOWTEST (d)) —
    against the intended [startFrame, endFrame). Returns (misses, conformance
    loss).

    The start must be exact: no excluded footage at the head, no intended
    frame lost. The end never past endFrame: no excluded footage at the tail.
    A shortfall of ONE frame at the end is Resolve's conformance loss, accepted
    and named, only where the clip's rate and the timeline's differ — a 24 fps
    clip on 23.976 loses its last frame exactly as whole clips do (120 -> 119);
    at equal rates, or two frames short, intended footage is lost and it fails.
    The laid length must hold those source frames at these rates (±tol): a
    length they cannot fill is a retime.

    Round 5 (owner terms 89): the allowance needs a reported interval holding
    at least one source frame. [25,25) for a [25,26) request is no footage
    at all, never a conformance loss."""
    s, e = int(r["startFrame"]), int(r["endFrame"])
    gs, ge = it["sourceStartFrame"], it["sourceEndFrame"]
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in (gs, ge)):
        return [f"source frames not whole frames ({gs!r}, {ge!r}), so nothing is certified"], []
    differ = abs(float(r["itemFps"]) - float(r["timelineFps"])) >= _PORTION_SAME_RATE
    empty = ge <= gs
    misses, loss = [], []
    if empty:
        misses.append(f"Resolve reports no source frame laid ([{gs}, {ge}) holds none), so no conformance "
                      "loss can be accepted")
    if gs < s:
        misses.append(f"source starts at frame {gs}, not {s} — excluded {_frames(gs, s)} laid")
    elif gs > s:
        misses.append(f"source starts at frame {gs}, not {s} — intended {_frames(s, gs)} lost")
    if ge > e:
        misses.append(f"source runs to frame {ge} (exclusive), past {e} — excluded {_frames(e, ge)} laid")
    elif ge < e:
        short = e - ge
        if short == 1 and differ and not empty:
            loss = [ge]
        else:
            misses.append(f"source stops at frame {ge} (exclusive), {short} frame{'s' if short > 1 else ''} short "
                          f"of {e} — intended {_frames(max(ge, s), e)} lost"
                          + ("; the rates are the same, so this is no conformance loss"
                             if short == 1 and not differ else ""))
    k = _exact_rate(r["timelineFps"]) / _exact_rate(r["itemFps"]) if differ else Fraction(1)
    held = (ge - gs) * k
    if abs(round(float(int(it["duration"]) - held), 6)) > tol:
        misses.append(f"laid {int(it['duration'])} timeline frame(s) long for {ge - gs} source frame(s) — "
                      f"{round(float(held), 3):g} ±{tol} at these rates (a retime)")
    return misses, loss


def _portion_checks(check, manifest: dict, v1: list, audio_tracks: list, portions: list | None) -> None:
    """The owner's ruling 1 and 6, read off the timeline — never off the
    manifest. Added only for a package carrying portions, so a v1 gate is the
    0.8.3 gate.

      V1 trim <clip>      the SOURCE frames Resolve reports it laid
                          [sourceStartFrame, sourceEndFrame) against the
                          portion's item frames [startFrame, endFrame): start
                          exact, end never past, one frame short only as a
                          named conformance loss where the rates differ, and
                          a laid length that holds them (round 4); source
                          frames unreadable = FAIL, never a conversion
      A1 trim <clip>      the clip's OWN sound — the same media-pool item —
                          from its picture's frame, playing exactly the
                          picture's source frames for its length (offset
                          zero, round 2); unknown whether it has sound, or a
                          picture whose trim did not pass = unverified
      V1 clips follow each other
                          no gap, no overlap, and no drift that accumulates:
                          every start within ±1 of where the plan's lengths
                          (a portion's conformed, floored length — what every
                          marker, cue and VO line was placed by) put it, the
                          last clip's END too (round 5), and only once every
                          portion's trim is certified"""
    entries = VideoEntries(manifest)
    if not entries.interval_indices:
        return
    tol = PORTION_TOLERANCE
    by_entry = {_row_key(r): r for r in (portions or [])}
    on_v1 = entries.observed(v1)
    a1_items = (audio_tracks[0].get("items") or []) if audio_tracks else []
    rule = ("held against the source frames Resolve reports [sourceStartFrame, sourceEndFrame): the "
            "start exactly, the end never past endFrame; one frame short at the end only where the clip's rate "
            "and the timeline's differ — Resolve's conformance loss, named — and the laid length holding those "
            f"source frames within ±{tol} timeline frame")
    uncertified = {}
    for i in entries.interval_indices:
        key = entries.keys[i]
        name = _basename(entries.videos[i]["file"])
        if isinstance(key, int):
            name = f"{name} (videos[{i}])"
        r = by_entry.get(key)
        it = on_v1.get(key)
        if r is None:
            uncertified[name] = "the clip's own frame rate was not read, so the intended frames are unknown"
            check(f"V1 trim {name}", "the portion's item frames", None, False, detail=uncertified[name])
            check(f"A1 trim {name}", "the clip's own sound trimmed with its picture", None, False,
                  unverified=True, detail="unverified — " + uncertified[name])
            continue
        want = {"sourceStart": r["startFrame"], "sourceEnd": r["endFrame"]}
        found = None if it is None else {"sourceStart": it.get("sourceStartFrame"),
                                         "sourceEnd": it.get("sourceEndFrame")}
        reason = _uncertified(r, it)
        misses, loss = ([], []) if reason else _source_misses(r, it, tol)
        if reason:
            uncertified[name] = reason
        elif misses:
            uncertified[name] = "laid off its portion: " + ", ".join(misses)
        named = (f"Resolve conformance dropped source frame {loss[0]} (one frame) — the same loss whole clips "
                 f"show at {float(r['itemFps']):g} fps on a {float(r['timelineFps']):g} fps timeline") if loss else ""
        bounds = "exclusive end at the picture's frame count" if r["end"] == "picture" else "exclusive end rounded down"
        check(f"V1 trim {name}", want, found, not reason and not misses, shot=r["shot"],
              startFrame=r["startFrame"], endFrame=r["endFrame"], itemFps=r["itemFps"],
              itemFpsSource=r.get("itemFpsSource"), timelineFps=r.get("timelineFps"), tolerance=tol,
              rule=f"item frames [startFrame, endFrame) of the clip's own rate (start rounded up, {bounds}), {rule}",
              **({"laid": {"start": it["start"], "duration": it["duration"], "leftOffset": it.get("leftOffset")}}
                 if it is not None else {}),
              **({"conformanceLoss": loss} if loss else {}),
              **({"detail": reason} if reason else {"detail": ", ".join(misses)} if misses
                 else {"detail": named} if named else {}))
        # RULING 6: the clip's own sound is trimmed WITH its picture. A clip
        # the pool says is silent has none to trim; one the pool will not
        # describe is UNVERIFIED, which is not a pass (round 1).
        if r.get("hasAudio") is False:
            continue
        if r.get("hasAudio") is None:
            check(f"A1 trim {name}", "the clip's own sound trimmed with its picture", None, False,
                  unverified=True,
                  detail="unverified — the media pool did not say whether this clip carries sound")
            continue
        # Round 2: only a picture whose trim PASSED can certify its sound — a
        # failed interval is not a reference to be in sync with.
        if reason or misses:
            check(f"A1 trim {name}", "the clip's own sound trimmed with its picture", None, False,
                  unverified=True, detail="unverified — its picture's trim is not certified: "
                                          + (reason or ", ".join(misses)))
            continue
        # matched by WHAT it plays — the same media-pool item — and WHERE: the
        # picture's own timeline frame. SYNC IS PICTURE TO SOUND, exactly
        # (round 2): the sound plays the picture's own source frames, in and
        # out, from the same frame. ±1 against the REQUEST let a picture laid
        # a frame early and its sound a frame late both pass, two frames apart.
        snd = next((a for a in a1_items if a.get("mediaId") is not None and a.get("mediaId") == it["mediaId"]
                    and int(a.get("start", -1)) == int(it["start"])), None)
        want_a = {"start": it["start"], "duration": int(it["duration"]),
                  "sourceStart": found["sourceStart"], "sourceEnd": found["sourceEnd"]}
        found_a = None if snd is None else {
            "start": snd.get("start"), "duration": snd.get("duration"),
            "sourceStart": snd.get("sourceStartFrame"), "sourceEnd": snd.get("sourceEndFrame")}
        if snd is None:
            detail_a = "no sound from this clip's media-pool item starts on its picture's frame on A1"
        elif found_a["sourceStart"] is None or found_a["sourceEnd"] is None:
            detail_a = "source frames unreadable"
        else:
            detail_a = ", ".join(f"picture-to-sound offset {d:+d} frame(s) at the {what}" for what, d in (
                ("in point", int(found_a["sourceStart"]) - int(want_a["sourceStart"])),
                ("exclusive out", int(found_a["sourceEnd"]) - int(want_a["sourceEnd"])),
                ("length", int(found_a["duration"]) - int(want_a["duration"]))) if d)
        ok_a = snd is not None and found_a == want_a
        check(f"A1 trim {name}", want_a, found_a, ok_a, tolerance=0,
              rule=("a portion trims the clip's own picture and sound together, in sync (ruling 6): the same "
                    "media-pool item on A1, from its picture's frame, for its length, playing exactly the "
                    "source frames Resolve reports for the picture — picture-to-sound offset zero"),
              **({"detail": detail_a} if detail_a else {}))

    # NO GAP, NO OVERLAP, NO DRIFT THAT ACCUMULATES. ±1 per clip is allowed;
    # ±1 per clip ADDED UP is not — every start is held to where the plan's
    # lengths put it: a portion's conformed length, floored as Resolve lays it
    # (FLOWTEST 2026-12-01: [25,72) at 24 fps on 23.976 laid 46, the plan's
    # 46) — the positions every marker, cue and VO line was placed by. Round 4:
    # the unrounded length (46.953) counted each portion's accepted
    # conformance frame as drift, so two such portions failed on a lay exactly
    # as planned. A whole clip contributes what it laid; no claim is made on
    # it. A portion whose trim is not certified certifies no position after it
    # (round 1).
    names = entries.by_name
    seq = sorted(v1, key=lambda x: x["start"])
    problems, cursor, expected_cursor = [], 0, 0.0
    for name, why in uncertified.items():
        problems.append(f"{name}: its trim is not certified ({why})")
    for i, it in enumerate(seq):
        if it["start"] != cursor:
            problems.append(f"{it['name']} starts at {it['start']}, "
                            f"{'a gap' if it['start'] > cursor else 'an overlap'} after frame {cursor}")
        if it["name"] in names:
            drift = it["start"] - expected_cursor
            if abs(round(drift, 6)) > tol:
                problems.append(f"{it['name']} starts at {it['start']}, {round(drift, 3):+g} from where the "
                                f"planned lengths put it ({round(expected_cursor, 3):g})")
            key = i if len(entries.by_name[it["name"]]) > 1 else it["name"]
            r = by_entry.get(key)
            expected_cursor += int(r["length"]) if r and r["length"] is not None else int(it["duration"])
        else:
            expected_cursor += int(it["duration"])
        cursor = it["start"] + int(it["duration"])
    # Round 5 (owner terms 89): the timeline's END is held to the plan too,
    # carrying every frame of drift before it. Starts alone let the last
    # portions each lay a frame short and the edit end two frames early.
    if seq:
        last = seq[-1]
        end = int(last["start"]) + int(last["duration"])
        drift = end - expected_cursor
        if abs(round(drift, 6)) > tol:
            problems.append(f"{last['name']} ends at {end}, {round(drift, 3):+g} from where the planned "
                            f"lengths put the end ({round(expected_cursor, 3):g})")
    check("V1 clips follow each other", "no gap, no overlap, drift within ±1 frame", problems or "none",
          not problems, problems=problems, tolerance=tol)


def _provisional_check(check, manifest: dict, v1_start: dict, markers: dict) -> None:
    """Ruling 2, read back: each provisional shot's marker is still the shot's
    — Blue, tagged — and carries what the build promised: the exact name
    (outcome suffix, then label), the label at the head of the note and, for
    an unapproved take, the outcome line under it. No other shot carries a
    label. Added only when the package has provisional footage (v1 or v1.1).
    Round 1: losing Blue or the outcome text no longer passes."""
    videos = manifest.get("videos") or []
    if not any(provisional_label(v) for v in videos):
        return
    sw = shot_word(manifest)
    expected, found, wrong = {}, {}, []
    for key, v in VideoEntries(manifest).by_key.items():
        if key not in v1_start:
            continue
        frame = v1_start[key]
        label = provisional_label(v)
        m = markers.get(frame) or {}
        mname = m.get("name") or ""
        found[frame] = mname
        if not label:
            if "PROVISIONAL —" in mname:
                wrong.append(f"{display_name(manifest, v)}: marker {mname!r} says provisional, the package does not")
            continue
        want = shot_marker_name(sw, v)
        expected[frame] = want
        lines = (m.get("note") or "").splitlines()
        outcome = (v.get("outcome") or "").strip().lower()
        misses = []
        if (m.get("customData") or "") != SHOT_TAG:
            misses.append("is not the shot's tagged marker")
        if m.get("color") != SHOT_MARKER_COLOR:
            misses.append(f"is {m.get('color')!r}, not {SHOT_MARKER_COLOR}")
        if mname != want:
            misses.append(f"is named {mname!r}, not {want!r}")
        if not (lines and lines[0].startswith(f"{label} — ")):
            misses.append(f"note does not start with {label}")
        if outcome and outcome != "approved" and not (
                len(lines) > 1 and lines[1].startswith(f"UNAPPROVED TAKE (outcome: {outcome})")):
            misses.append(f"note lost its outcome line (UNAPPROVED TAKE (outcome: {outcome}))")
        if misses:
            wrong.append(f"{display_name(manifest, v)}: marker " + "; ".join(misses))
    named = [f"{display_name(manifest, v)} ({provisional_label(v)})" for v in videos if provisional_label(v)]
    check("provisional footage marked", expected, found, not wrong, mismatched=wrong,
          detail=", ".join(named),
          rule=(f"the shot's {SHOT_MARKER_COLOR} tagged marker, named exactly as built (outcome, then "
                "PROVISIONAL — APPROVED or UNREVIEWED), its note starting with that label and keeping the "
                "outcome line"))


def authored_rows(manifest: dict, cues: list, tasks: list, starts_by_file: dict,
                  durations_by_file: dict, fps: float, portions: list | None,
                  timeline_fps: float | None) -> tuple[list, list]:
    """Where the cues and text tasks of a TRIMMED shot were written to sit:
    the plan as if the WHOLE clip were laid, from the shot's real first frame.
    Each cue at its written offset and length (never cut short by the trim),
    each text task as the whole clip would fit it. A cue or task the whole
    clip has no room for is left out here as the build always left it out —
    not the trim's doing. The gate holds the built markers to this (round 1,
    ruling 6). Untrimmed shots plan exactly as the build planned them. A clip
    whose length was not read plans with no end at all (its trim row fails)."""
    trimmed = VideoEntries(manifest).trimmed
    whole = dict(durations_by_file)
    for f in trimmed:
        whole.pop(f, None)
    for r in portions or []:
        key = _row_key(r)
        if key in trimmed and r.get("itemFrames") is not None and timeline_fps:
            whole[key] = portion_lay(0, int(r["itemFrames"]), r["itemFps"], timeline_fps)["length"]
    cue_list = cue_rows(manifest, cues or [], starts_by_file, whole, fps)
    return cue_list, text_task_rows(manifest, tasks or [], cue_list, starts_by_file, whole)


def _dropped_by_trim(manifest: dict, authored_cues: list | None, planned_cues: list | None) -> list:
    """The cues of trimmed shots the WHOLE clip had room for and the build
    did not lay. `authored_cues` and `planned_cues` are cue_rows over the same
    cue list, so they pair by position."""
    if not authored_cues or planned_cues is None or len(authored_cues) != len(planned_cues):
        return []
    trimmed = VideoEntries(manifest).trimmed
    return [a for a, p in zip(authored_cues, planned_cues)
            if _row_key(a) in trimmed and a.get("frame") is not None and p.get("frame") is None]


def _trimmed_cues_check(check, manifest: dict, v1: list, markers: dict, authored_cues: list | None,
                        planned_text_tasks: list | None, authored_text_tasks: list | None) -> None:
    """Ruling 6, read off the BUILT markers (round 1, Codex 2026-12-01): on a
    trimmed shot every written cue is on the timeline at its written frame and
    its written length. One omitted (it started past the trimmed end), moved
    or retimed is NAMED and the row FAILS — 0.9.0's row read the plan and was
    always green. A cue that runs past the trimmed end keeps its length and is
    named, not failed; so is a text task the shorter shot left no room for.
    Added only for a package carrying portions."""
    entries = VideoEntries(manifest)
    trimmed = entries.trimmed
    if not trimmed or (authored_cues is None and authored_text_tasks is None):
        return
    # each trimmed shot's BUILT interval: a cue is looked for only there, so a
    # namesake line on the next shot is that shot's cue, never this one's
    # (round 2, Codex 2026-12-01)
    span = {key: (int(it["start"]), int(it["start"]) + int(it["duration"]))
            for key, it in entries.observed(v1).items()}
    pool = sorted(((int(f), m) for f, m in markers.items() if _is_cue_marker(m)), key=lambda x: x[0])
    used: set = set()
    wrong, named, conflicts, ok = [], [], [], 0
    written = [c for c in authored_cues or [] if _row_key(c) in trimmed and c.get("frame") is not None]
    for c in written:
        who = f"{c.get('shot')}: {c.get('name')} \"{c.get('note')}\""
        want_at, want_len = int(c["frame"]), max(1, int(c.get("duration") or 1))
        begin, end = span.get(_row_key(c), (None, None))
        same = [(f, m) for f, m in pool if f not in used and begin is not None and begin <= f < end
                and m.get("name") == c.get("name") and (m.get("note") or "") == (c.get("note") or "")]
        hit = min(same, key=lambda x: abs(x[0] - want_at), default=None)
        if hit is None:
            # The owner's ruling (terms 84): where the shorter shot leaves a
            # line no place, nothing is invented — the line's own information
            # travels with the refusal, for editorial resolution.
            if end is not None and want_at >= end:
                wrong.append(f"{who} — not laid, handoff incomplete: written to start at frame {want_at} "
                             f"({want_at - begin} frames into its shot) for {want_len} frame(s), past the end of "
                             f"its trimmed shot (frame {end}); place it in the edit")
                conflicts.append({"shot": c.get("shot"), "speaker": c.get("name"), "line": c.get("note"),
                                  "frame": want_at, "duration": want_len, "offsetInShot": want_at - begin,
                                  "shotEnd": end})
            else:
                wrong.append(f"{who} — omitted: written at frame {want_at} for {want_len} frame(s), no such "
                             "marker inside its shot" + (f" (frames {begin}–{end - 1})" if begin is not None
                                                         else " (the shot is not on V1)"))
            continue
        used.add(hit[0])
        got_len = max(1, int(hit[1].get("duration") or 1))
        bad = []
        if hit[0] != want_at:
            bad.append(f"moved from frame {want_at} to {hit[0]}")
        if got_len != want_len:
            bad.append(f"{'shortened' if got_len < want_len else 'lengthened'} from {want_len} to {got_len} frame(s)")
        if bad:
            wrong.append(f"{who} — " + ", ".join(bad))
            continue
        ok += 1
        if end is not None and want_at + want_len > end:
            named.append(f"{who} — runs {want_at + want_len - end} frame(s) past the end of its trimmed shot, "
                         "kept at its written length")
    for a, p in zip(authored_text_tasks or [], planned_text_tasks or []):
        if _row_key(a) in trimmed and a.get("frame") is not None and p.get("frame") is None:
            named.append(f"{a.get('shot')}: {a.get('name')} — no marker: {p.get('reason') or 'no room'}; the "
                         "whole clip had room, the trimmed shot does not")
    check("cues on trimmed shots as written", len(written), ok, not wrong, notAsWritten=wrong, named=named,
          **({"conflicts": conflicts} if conflicts else {}),
          detail=(("handoff incomplete — " if wrong else "") + "; ".join(wrong + named)) or "none",
          rule=("ruling 6: on a trimmed shot each cue is on the timeline at its written frame and length — "
                "never omitted, moved or retimed to fit; one running past the trimmed end is named"))


# ---------------------------------------------------------------------------
# "look travels" (2026-08-16) — the look block + the per-clip CDL file
# ---------------------------------------------------------------------------

LOOK_CDL_FILE = "look-cdl.json"
LOOK_SCHEMA = "oside-look/1"  # the manifest's look block; checked at load (RM-4)
LOOK_CDL_SCHEMA = "oside-look-cdl/1"


def _fmt3(v) -> str:
    return " ".join(f"{float(x):.4f}" for x in v)


def cdl_payload(cdl: dict, node: int = 1) -> dict:
    """An ASC CDL dict {slope,offset,power,saturation} → the SetCDL argument
    Resolve's scripting API takes (strings, node index as a string)."""
    return {
        "NodeIndex": str(node),
        "Slope": _fmt3(cdl["slope"]),
        "Offset": _fmt3(cdl["offset"]),
        "Power": _fmt3(cdl["power"]),
        "Saturation": f"{float(cdl['saturation']):.3f}",
    }


def load_look_cdl(manifest: dict, base: str) -> tuple[dict | None, str | None]:
    """The per-clip CDL file Depth Converter writes beside the manifest
    (`depthc look-compare --manifest --emit-cdl`). Returns (doc, reason):
    no `look` block → (None, why); file missing → (None, why); wrong schema →
    (None, why). The reason is the sentence the tool refuses with — a look that
    cannot be applied honestly is not applied at all."""
    if not manifest.get("look"):
        return None, "manifest carries no `look` block — the studio project had no Style Constant with hexes; nothing to apply"
    path = os.path.join(base, LOOK_CDL_FILE)
    if not os.path.isfile(path):
        return None, (f"{LOOK_CDL_FILE} is missing beside the manifest — run "
                      "`depthc look-compare --manifest <manifest.json> --emit-cdl` first (Depth Converter measures each clip; this tool only applies)")
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        return None, f"{LOOK_CDL_FILE} unreadable: {e}"
    if doc.get("schema") != LOOK_CDL_SCHEMA:
        return None, f"{LOOK_CDL_FILE} schema {doc.get('schema')!r} is not {LOOK_CDL_SCHEMA}"
    return doc, None


def stock_intent_note(manifest: dict) -> str | None:
    """The one line the film-stock marker carries, or None when the manifest
    names no stock.

    Read defensively: `stockIntent` is an ADDITIVE key on `oside-look/1`, so a
    manifest written by an older studio build simply will not have it, and a
    hand-edited one may have it half-filled. Anything unusable reads as "no
    stock" rather than putting a broken marker on a colourist's timeline.
    """
    look = manifest.get("look")
    if not isinstance(look, dict):
        return None
    intent = look.get("stockIntent")
    if not isinstance(intent, dict):
        return None
    label = str(intent.get("label") or "").strip()
    if not label:
        return None
    balance = str(intent.get("balance") or "").strip()
    note = str(intent.get("note") or "").strip()
    head = f"Stock intent: {label}" + (f" ({balance})" if balance else "")
    # The studio's note already carries the evidence AND the "nothing applied"
    # scope, so the head stays a label — repeating the clause here made the
    # marker say the same sentence twice. Only a note-less manifest (older or
    # hand-edited) needs the fallback clause.
    return f"{head} — {note}" if note else f"{head} — colourist's call, nothing applied."


# The enforceable form of "a starting balance, never a creative grade". Depth
# Converter's own emitter clamps to these (CDL_OFFSET_MAX 0.25, saturation
# 0.5–1.5, slope/power fixed at 1) — but nothing on THIS side checked, so the
# promise in apply_look's docstring was carried entirely in prose. A depthc bug
# emitting saturation 0.1 would have graded every clip and reported success
# [audit 2026-08-24]. Values outside the envelope are refused per clip, by name,
# rather than taking the whole tool down.
CDL_SLOPE_RANGE = (0.5, 2.0)
CDL_POWER_RANGE = (0.5, 2.0)
CDL_OFFSET_LIMIT = 0.25
CDL_SAT_RANGE = (0.5, 1.5)


def cdl_problem(cdl) -> str | None:
    """Why this CDL cannot be applied honestly, or None when it is in bounds.

    Shape first: cdl_payload does `cdl["slope"]` unguarded and joins whatever
    arity it is handed, so a 2-element vector produced a silently malformed
    SetCDL argument and a missing key raised KeyError inside apply_look's
    blanket except — one bad clip entry killed the entire run."""
    if not isinstance(cdl, dict):
        return "not a CDL object"
    for key, rng in (("slope", CDL_SLOPE_RANGE), ("power", CDL_POWER_RANGE), ("offset", None)):
        v = cdl.get(key)
        if not isinstance(v, (list, tuple)) or len(v) != 3:
            return f"{key} must be a list of 3 numbers"
        try:
            nums = [float(x) for x in v]
        except (TypeError, ValueError):
            return f"{key} holds a non-numeric value"
        if any(x != x or x in (float("inf"), float("-inf")) for x in nums):
            return f"{key} holds a non-finite value"
        if rng and any(not (rng[0] <= x <= rng[1]) for x in nums):
            return f"{key} {nums} outside the starting-balance envelope {rng}"
        if key == "offset" and any(abs(x) > CDL_OFFSET_LIMIT for x in nums):
            return f"offset {nums} exceeds ±{CDL_OFFSET_LIMIT} — that is a grade, not a balance"
    try:
        sat = float(cdl.get("saturation"))
    except (TypeError, ValueError):
        return "saturation is missing or non-numeric"
    if not (CDL_SAT_RANGE[0] <= sat <= CDL_SAT_RANGE[1]):
        return f"saturation {sat} outside the starting-balance envelope {CDL_SAT_RANGE}"
    return None


CDL_READBACK_TOL = 1e-3


def parse_cdl_edl(text: str) -> list[dict]:
    """The ASC CDL values out of an EDL exported with EXPORT_EDL+EXPORT_CDL, in
    EVENT ORDER (which is timeline order, i.e. V1 order).

    Resolve exposes no `GetCDL`, so this export is the only way to READ BACK
    what a `SetCDL` actually did. Proven on the 2026-08-24 walk: the file came
    back carrying the exact values just applied. The reel column is `AX` for
    every event — there are no clip names in it — so events match clips BY
    POSITION and nothing else.

        001  AX       V     C        00:00:00:00 ...
        *ASC_SOP (1.000000 1.000000 1.000000)(-0.025000 ...)(1.000000 ...)
        *ASC_SAT 0.940000
    """
    triple = r"\(\s*([-\d.eE+]+)\s+([-\d.eE+]+)\s+([-\d.eE+]+)\s*\)"
    sop_re = re.compile(r"\*\s*ASC_SOP\s*" + triple + r"\s*" + triple + r"\s*" + triple)
    sat_re = re.compile(r"\*\s*ASC_SAT\s+([-\d.eE+]+)")
    out: list[dict] = []
    for line in text.splitlines():
        m = sop_re.search(line)
        if m:
            v = [float(x) for x in m.groups()]
            out.append({"slope": v[0:3], "offset": v[3:6], "power": v[6:9], "saturation": None})
            continue
        m = sat_re.search(line)
        if m and out:
            out[-1]["saturation"] = float(m.group(1))
    return out


def compare_cdl(expected: dict, found: dict | None, tol: float = CDL_READBACK_TOL) -> dict:
    """Did the CDL we set come back? {match: bool, diffs: [...]} — a real
    read-back verdict, as opposed to SetCDL's own answer about itself."""
    if not found:
        return {"match": False, "diffs": ["no CDL for this clip in the exported EDL"]}
    diffs = []
    for key in ("slope", "offset", "power"):
        want, got = expected.get(key), found.get(key)
        if not isinstance(got, (list, tuple)) or len(got) != 3:
            diffs.append(f"{key}: unreadable in the EDL")
            continue
        for i, (a, b) in enumerate(zip(want, got)):
            if abs(float(a) - float(b)) > tol:
                diffs.append(f"{key}[{i}]: set {float(a):.4f}, read back {float(b):.4f}")
    want_sat, got_sat = expected.get("saturation"), found.get("saturation")
    if got_sat is None:
        diffs.append("saturation: absent from the EDL")
    elif abs(float(want_sat) - float(got_sat)) > tol:
        diffs.append(f"saturation: set {float(want_sat):.3f}, read back {float(got_sat):.3f}")
    return {"match": not diffs, "diffs": diffs}


def plan_look(manifest: dict, cdl_doc: dict, v1_items: list[dict]) -> dict:
    """Decide, from the manifest + the CDL file + the observed V1 items, what
    apply_look will do — offline-testable. Rows match by clip NAME (the file's
    basename, which is what Resolve names an imported clip). Returns
    {rows, missing, extra}: rows carry the CDL to set per timeline item;
    `missing` = manifest clips with no CDL or not on V1; `extra` = V1 items
    the manifest does not know (left untouched, never graded)."""
    by_file = {}
    for c in cdl_doc.get("clips") or []:
        if c.get("cdl"):
            by_file[_basename(c["file"])] = c
    on_v1 = {it["name"]: it for it in v1_items}
    rows, missing = [], []
    for v in manifest.get("videos") or []:
        name = _basename(v["file"])
        c = by_file.get(name)
        if c is None:
            missing.append({"clip": name, "why": "no CDL for this clip in look-cdl.json (measured file missing or unreadable)"})
            continue
        if name not in on_v1:
            missing.append({"clip": name, "why": "not on V1 of the timeline"})
            continue
        problem = cdl_problem(c.get("cdl"))
        if problem:
            missing.append({"clip": name, "why": f"CDL refused: {problem}"})
            continue
        rows.append({
            "clip": name,
            "shot": display_name(manifest, v),
            "identity": bool(c.get("identity")),
            "measured": c.get("measured") or {},
            "cdl": c["cdl"],
            "set": cdl_payload(c["cdl"]),
        })
    known = {_basename(v["file"]) for v in manifest.get("videos") or []}
    extra = [n for n in on_v1 if n not in known]
    return {"rows": rows, "missing": missing, "extra": extra}
