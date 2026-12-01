#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "requests",
#   "google-api-python-client",
#   "google-auth-httplib2",
#   "google-auth-oauthlib",
# ]
# ///
"""Upload the pipeline's per-segment videos to YouTube, into a playlist, with
chapter descriptions.

After `uv run --script pipeline.py --config event.toml` has run, this script uploads
each day's kept segment videos (the plain cut `work/<day>/out/<NN>-<slug>.mp4` --
YouTube does not surface embedded mov_text subtitles, so the rebased sidecar
`out/<NN>-<slug>.srt` is attached to each uploaded video as a caption track via the
captions API instead) to YouTube and adds them to a playlist:

  uv run --script publish_youtube.py event.toml --playlist-title "PySciComp 2025" \
      --privacy unlisted

Playlist: `--playlist-title T` reuses the channel's existing playlist named T if
there is one, else creates it; `--playlist-id ID` uses an existing playlist
directly. Videos whose title is already in the playlist are skipped, so re-running
the command after a failure only uploads what is missing.

Chapters: every uploaded segment video gets a description whose last block is the
specially formatted chapter list YouTube parses (`M:SS title` / `H:MM:SS title`
lines, first chapter at 0:00), built from the segment's kept sections/subsections
mapped onto the CUT video's timeline (breaks/off-air parts are removed, so raw
timestamps are shifted by the removed ranges -- the same mapping rebase_srt uses).

Auth: OAuth installed-app flow. `--client-secrets FILE` (or env
SUBSEGGO_YT_CLIENT_SECRETS / GOOGLE_CLIENT_SECRETS_FILE, default ./client_secret.json)
is the Google Cloud "OAuth client ID" JSON; the granted token is cached at
`--token FILE` (or env SUBSEGGO_YT_TOKEN, default
~/.config/subseggo/youtube-token.json) and refreshed automatically. Scopes:
youtube.upload + youtube + youtube.force-ssl (the captions API). The first run
opens a browser consent page; adding a scope re-triggers consent once.

Options: --privacy public|unlisted|private (default unlisted, also used when a new
playlist is created), --workdir-root, --day SLUG_OR_TITLE (repeatable, upload only
those days), --viewer-url URL (linked in each description), --dry-run (print the
full plan -- files, srt caption files, titles, chapter descriptions, playlist
target -- without any auth or upload; needs no credentials).

Each day's workdir is resolved exactly like pipeline.py does in --config mode.
Quota: one video upload costs 1600 units; playlistItems.insert 50; captions.insert 400.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))
import pipeline  # noqa: E402  (load_config, slugify, ranges_for_segment)

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube",
          "https://www.googleapis.com/auth/youtube.force-ssl"]  # captions.insert


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# Config -> days -> workdirs (same resolution as pipeline.run_pipeline)
# --------------------------------------------------------------------------- #

def resolve_days(config_path: Path, workdir_root_override: str | None) -> tuple[list[dict], Path, dict]:
    toml_globals, entries = pipeline.load_config(config_path)
    root = Path(workdir_root_override or toml_globals.get("workdir_root", "work"))
    days: list[dict] = []
    for i, entry in enumerate(entries, 1):
        title = entry["title"] or f"Day {i}"
        workdir = (Path(entry["workdir"]) if entry.get("workdir")
                   else root / pipeline.slugify(title))
        days.append({"index": i, "title": title, "url": entry["url"],
                     "path": entry["path"], "workdir": workdir,
                     "slug": pipeline.slugify(title)})
    return days, root, toml_globals


# --------------------------------------------------------------------------- #
# Segments -> per-segment output videos -> chapter descriptions
# --------------------------------------------------------------------------- #

def day_outputs(workdir: Path) -> list[dict]:
    """One entry per kept top-level segment of a day's segments.json, with the
    output file name and cut ranges exactly as pipeline.build_output_ranges
    computed them at edit time."""
    data = json.loads((workdir / "segments.json").read_text())
    kfs = None
    kf_cache, raw = workdir / "keyframes.json", workdir / "raw.mp4"
    if kf_cache.is_file() and raw.is_file():
        kfs = pipeline.load_keyframe_cache(kf_cache, raw)
    outputs = []
    n = 0
    for seg in pipeline.segments_of(data):
        ranges = pipeline.ranges_for_segment(seg, kfs)
        if not ranges:
            continue
        n += 1
        name = f"{n:02d}-{pipeline.slugify(seg.get('title') or seg.get('kind') or 'segment')}.mp4"
        outputs.append({"name": name, "seg": seg, "ranges": ranges})
    return outputs


def _kept_leaves(node: dict) -> list[tuple[str, float, float]]:
    """(title, start, end) of the kept leaf nodes under `node`, in raw-video
    seconds -- mirrors pipeline.kept_ranges (removed kinds contribute nothing)."""
    if node.get("kind") in pipeline.REMOVED_KINDS:
        return []
    children = node.get("sections") or []
    if children:
        out: list[tuple[str, float, float]] = []
        for c in children:
            out.extend(_kept_leaves(c))
        return out
    return [(str(node.get("title") or node.get("kind") or ""),
             float(node["start"]), float(node["end"]))]


def chapter_nodes(seg: dict) -> list[tuple[str, float, float]]:
    """Kept leaves of one top-level segment; falls back to the segment itself,
    like pipeline.ranges_for_segment does when everything inside was removed."""
    if seg.get("kind") in pipeline.REMOVED_KINDS:
        return []
    out = _kept_leaves(seg)
    if not out:
        out = [(str(seg.get("title") or seg.get("kind") or ""),
                float(seg["start"]), float(seg["end"]))]
    return out


def raw_to_output_map(ranges: list[tuple[float, float]]):
    """Map a raw-video timestamp onto the timeline the kept `ranges` produce
    (the same cumulative-offset arithmetic as pipeline.rebase_srt). A range start
    snapped forward onto a keyframe can sit past the leaf's raw start; clamp at 0."""
    ranges = sorted(ranges)
    cums: list[float] = []
    c = 0.0
    for s, e in ranges:
        cums.append(c)
        c += e - s
    total = c

    def map_t(t: float) -> float:
        for i, (s, e) in enumerate(ranges):
            if t < e:
                return cums[i] + max(0.0, t - s)
        return total
    return map_t


def yt_timestamp(t: float) -> str:
    """YouTube chapter timestamp: M:SS, or H:MM:SS past an hour."""
    t = max(0, int(round(t)))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def build_chapters(seg: dict, ranges: list[tuple[float, float]]) -> list[tuple[float, str]]:
    """[(output_seconds, title)] for the description's chapter block: the kept
    leaf sections mapped onto the cut video's timeline, first chapter at 0:00
    (YouTube requires it), duplicate seconds merged."""
    m = raw_to_output_map(ranges)
    raw = sorted((m(s), title) for title, s, _e in chapter_nodes(seg))
    seg_title = str(seg.get("title") or seg.get("kind") or "segment")
    out: list[tuple[float, str]] = []
    if not raw or raw[0][0] > 0.5:
        out.append((0.0, seg_title))
    for t, title in raw:
        if out and round(t) == round(out[-1][0]):
            out[-1] = (out[-1][0], f"{out[-1][1]} / {title}")
        else:
            out.append((t, title))
    return out


def build_description(seg: dict, chapters: list[tuple[float, str]],
                      viewer_url: str | None) -> str:
    seg_title = str(seg.get("title") or seg.get("kind") or "segment")
    lines = [seg_title]
    if viewer_url:
        lines += ["", f"Transcript & segment navigation: {viewer_url}"]
    lines += ["", "Chapters:"]
    lines += [f"{yt_timestamp(t)} {title}" for t, title in chapters]
    return "\n".join(lines) + "\n"


def video_title(day: dict, seg: dict) -> str:
    title = f"{day['title']}: {seg.get('title') or seg.get('kind') or 'segment'}"
    return title[:100]


def pick_upload_file(workdir: Path, name: str) -> Path | None:
    """The plain cut mp4, never the subs- variant: YouTube does not surface
    embedded mov_text subtitles, so captions go on via the API instead."""
    out_dir = workdir / "out"
    plain = out_dir / name
    if plain.is_file():
        return plain
    subs = out_dir / ("subs-" + name)
    return subs if subs.is_file() else None


def build_plan(days: list[dict], toml_globals: dict, args: argparse.Namespace) -> list[dict]:
    """One plan entry per (day, kept segment) with the file to upload, the video
    title and the chapter-formatted description."""
    lang = toml_globals.get("language")
    plan = []
    for day in days:
        wd = day["workdir"]
        seg_path = wd / "segments.json"
        if not seg_path.is_file():
            sys.exit(f"ERROR: day {day['index']} ({day['title']!r}): {seg_path} is missing -- "
                     f"run the pipeline for this day first (workdir={wd})")
        for entry in day_outputs(wd):
            f = pick_upload_file(wd, entry["name"])
            if f is None:
                sys.exit(f"ERROR: day {day['index']} ({day['title']!r}): neither "
                         f"{wd / 'out' / ('subs-' + entry['name'])} nor "
                         f"{wd / 'out' / entry['name']} exists -- run the edit stage")
            srt = (wd / "out" / entry["name"]).with_suffix(".srt")
            seg = entry["seg"]
            chapters = build_chapters(seg, entry["ranges"])
            plan.append({
                "day": day,
                "file": f,
                "output_name": entry["name"],
                "srt": srt if srt.is_file() else None,
                "title": video_title(day, seg),
                "description": build_description(seg, chapters, args.viewer_url),
                "chapters": chapters,
                "language": lang,
            })
    return plan


# --------------------------------------------------------------------------- #
# YouTube API
# --------------------------------------------------------------------------- #

def get_youtube(args: argparse.Namespace):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    secrets = (args.client_secrets
               or os.environ.get("SUBSEGGO_YT_CLIENT_SECRETS")
               or os.environ.get("GOOGLE_CLIENT_SECRETS_FILE")
               or "client_secret.json")
    token_path = Path(args.token or os.environ.get("SUBSEGGO_YT_TOKEN")
                      or "~/.config/subseggo/youtube-token.json").expanduser()
    creds = None
    if token_path.is_file():
        creds = Credentials.from_authorized_user_info(json.loads(token_path.read_text()), SCOPES)
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_path.write_text(creds.to_json())
        if creds and creds.valid and not set(SCOPES).issubset(set(creds.scopes or [])):
            log("cached token lacks a newly required scope (captions API) -- re-consent needed")
            creds = None
    if not creds or not creds.valid:
        if not Path(secrets).is_file():
            sys.exit(f"ERROR: OAuth client secrets not found: {secrets}\n"
                     f"download the 'OAuth client ID' JSON from Google Cloud Console and pass "
                     f"--client-secrets FILE (or set SUBSEGGO_YT_CLIENT_SECRETS)")
        flow = InstalledAppFlow.from_client_secrets_file(secrets, SCOPES)
        log("opening a browser for Google consent (scopes: youtube.upload, youtube) ...")
        creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json())
        log(f"token saved to {token_path}")
    return build("youtube", "v3", credentials=creds)


def resolve_playlist(youtube, args: argparse.Namespace) -> str:
    if args.playlist_id:
        return args.playlist_id
    title = args.playlist_title
    req = youtube.playlists().list(part="snippet", mine=True, maxResults=50)
    while req is not None:
        resp = req.execute()
        for pl in resp.get("items", []):
            if pl["snippet"]["title"] == title:
                log(f"playlist: reusing existing playlist {pl['id']} ({title!r})")
                return pl["id"]
        req = youtube.playlists().list_next(req, resp)
    resp = youtube.playlists().insert(
        part="snippet,status",
        body={"snippet": {"title": title,
                          "description": "Uploaded by subseggo (pipeline.py + publish_youtube.py)"},
              "status": {"privacyStatus": args.privacy}}).execute()
    log(f"playlist: created {resp['id']} ({title!r}, privacy={args.privacy})")
    return resp["id"]


def playlist_video_titles(youtube, playlist_id: str) -> dict[str, str]:
    titles: dict[str, str] = {}
    req = youtube.playlistItems().list(part="snippet", playlistId=playlist_id, maxResults=50)
    while req is not None:
        resp = req.execute()
        for it in resp.get("items", []):
            titles[it["snippet"]["title"]] = it["snippet"]["resourceId"]["videoId"]
        req = youtube.playlistItems().list_next(req, resp)
    return titles


def upload_video(youtube, entry: dict, privacy: str) -> str:
    from googleapiclient.http import MediaFileUpload
    snippet = {"title": entry["title"], "description": entry["description"]}
    if entry["language"]:
        snippet["defaultLanguage"] = entry["language"]
        snippet["defaultAudioLanguage"] = entry["language"]
    if entry["day"]["title"]:
        snippet["tags"] = [entry["day"]["title"]]
    body = {"snippet": snippet,
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    request = youtube.videos().insert(
        part="snippet,status", body=body,
        media_body=MediaFileUpload(str(entry["file"]), chunksize=-1, resumable=True))
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            log(f"    uploaded {status.progress() * 100:.0f}%")
    return response["id"]


def attach_captions(youtube, video_id: str, srt: Path, language: str | None) -> None:
    """Attach the rebased sidecar .srt as a caption track (captions.insert).
    Retries a few times: right after videos.insert the video can still be
    processing, which the API rejects until processing finishes."""
    from googleapiclient.http import HttpError, MediaFileUpload
    lang = language or "en"
    snippet = {"videoId": video_id, "language": lang,
               "name": "English" if lang == "en" else lang,
               "isDraft": False}
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            youtube.captions().insert(
                part="snippet", sync=False,  # keep our rebased timestamps as-is
                body={"snippet": snippet},
                media_body=MediaFileUpload(str(srt), mimetype="application/x-subrip")
            ).execute()
            return
        except HttpError as exc:
            last_exc = exc
            log(f"    caption attach attempt {attempt}/3 failed ({exc}); retrying ...")
            time.sleep(10 * attempt)
    raise last_exc  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Upload pipeline segment videos to YouTube into a playlist, "
                    "with chapter-formatted descriptions.")
    ap.add_argument("config", type=Path, help="the same event TOML passed to pipeline.py --config")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--playlist-title", help="use the channel playlist with this title, or create it")
    g.add_argument("--playlist-id", help="use this existing playlist id")
    ap.add_argument("--privacy", choices=["public", "unlisted", "private"], default="unlisted",
                    help="privacy for uploaded videos and for a newly created playlist "
                         "(default: unlisted)")
    ap.add_argument("--workdir-root", default=None, help="override the config's workdir_root")
    ap.add_argument("--day", action="append", default=[], metavar="SLUG_OR_TITLE",
                    help="upload only this day (repeatable; default: all days)")
    ap.add_argument("--viewer-url", default=None,
                    help="link added to each video description (the packaged viewer page)")
    ap.add_argument("--client-secrets", default=None,
                    help="OAuth client secrets JSON (or env SUBSEGGO_YT_CLIENT_SECRETS / "
                         "GOOGLE_CLIENT_SECRETS_FILE; default ./client_secret.json)")
    ap.add_argument("--token", default=None,
                    help="cached OAuth token path (or env SUBSEGGO_YT_TOKEN; default "
                         "~/.config/subseggo/youtube-token.json)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the full upload plan (files, titles, chapter descriptions) "
                         "without authenticating or uploading")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    config_path = args.config.resolve()
    if not config_path.exists():
        sys.exit(f"ERROR: config not found: {config_path}")
    days, _root, toml_globals = resolve_days(config_path, args.workdir_root)
    if args.day:
        wanted = set(args.day)
        days = [d for d in days if d["slug"] in wanted or d["title"] in wanted]
        missing = wanted - {d["slug"] for d in days} - {d["title"] for d in days}
        if missing:
            sys.exit(f"ERROR: --day value(s) not matching any day: {sorted(missing)}")
    log(f"config: {config_path} ({len(days)} day(s) selected)")

    plan = build_plan(days, toml_globals, args)
    if not plan:
        sys.exit("ERROR: no kept segment videos found -- nothing to upload")
    playlist_desc = (f"--playlist-id {args.playlist_id}" if args.playlist_id
                     else f"--playlist-title {args.playlist_title!r}")
    log(f"plan: {len(plan)} video(s) -> {playlist_desc}, privacy={args.privacy}")

    if args.dry_run:
        for e in plan:
            log(f"\n=== {e['day']['title']} / {e['output_name']} ===")
            log(f"file:  {e['file']}")
            if e["srt"]:
                log(f"srt:   {e['srt']} (attached via the captions API)")
            log(f"title: {e['title']}")
            log("description:")
            for line in e["description"].rstrip("\n").splitlines():
                log(f"  | {line}")
        log("\nDRY RUN: nothing was uploaded (no auth needed).")
        return

    youtube = get_youtube(args)
    playlist_id = resolve_playlist(youtube, args)
    existing = playlist_video_titles(youtube, playlist_id)
    log(f"playlist {playlist_id} already has {len(existing)} video(s)")

    failures = 0
    uploaded = 0
    for e in plan:
        if e["title"] in existing:
            log(f"skip (already in playlist): {e['title']} [{e['file'].name}]")
            continue
        log(f"uploading {e['file']}  ({e['file'].stat().st_size / 1e6:.1f} MB)")
        log(f"  title: {e['title']}")
        try:
            video_id = upload_video(youtube, e, args.privacy)
            youtube.playlistItems().insert(
                part="snippet",
                body={"snippet": {"playlistId": playlist_id,
                                  "resourceId": {"kind": "youtube#video",
                                                 "videoId": video_id}}}).execute()
            existing[e["title"]] = video_id
            uploaded += 1
            log(f"  -> https://www.youtube.com/watch?v={video_id} (added to playlist)")
        except Exception as exc:  # keep going; report at the end
            failures += 1
            log(f"  ERROR uploading {e['file'].name}: {exc}")
            continue
        if e["srt"]:
            try:
                attach_captions(youtube, video_id, e["srt"], e["language"])
                log(f"  -> captions attached from {e['srt'].name} "
                    f"(language={e['language'] or 'en'})")
            except Exception as exc:
                failures += 1
                log(f"  ERROR attaching captions from {e['srt'].name}: {exc}")
    log(f"\nDONE: {uploaded} uploaded, {failures} failed, "
        f"playlist: https://www.youtube.com/playlist?list={playlist_id}")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
