#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "requests",
# ]
# ///
"""Collate the pipeline's per-day workdirs into a packaged viewer page.

After `uv run --script pipeline.py --config event.toml` has run, this script turns
the scattered `work/<day>/...` outputs into ONE directory that is a complete,
ready-to-publish static site for the viewer in `viewer/`:

  uv run --script publish_subseggo_viewer.py event.toml dist-site/

Layout produced in OUTDIR:

  index.html, assets/...     the bundled viewer app (viewer/dist, built on demand
                             with `npm run bundle` unless --no-build/--data-only)
  config.json                {"days": [{title, videoId, dir: "days/<slug>"}]}
  days/<slug>/transcript.json, segments.json   copied from each day's workdir
  days/<slug>/chapters.txt, sync-report.txt, align-report.txt   from workdir/out/
  days/<slug>/videos/...     only with --with-videos (the cut mp4s + .srt sidecars)
  api-usage.csv              the event ledger, if present at the workdir root
  manifest.json              what was collated from where (audit trail)

Each day's workdir is resolved exactly like pipeline.py does in --config mode:
`workdir=` if the [[days]] entry has one, else `<workdir_root>/<slug(title)>`
(title defaulting to "Day N"). The day's YouTube videoId comes from its `url=`
(or --video-id slug=ID=...). The viewer plays the YouTube video and seeks to the
timestamps in segments.json/transcript.json, so those timestamps must be in the
YouTube video's timeline:

  - day with url= only: raw.mp4 IS the YouTube download, so the plain
    segments.json/transcript.json are used as-is.
  - day with BOTH path= and url=: the pipeline processed the raw and its stage-6
    realign check wrote segments-yt.json/transcript-yt.json (raw times + the
    constant correction onto the YouTube timeline). Those are exported here as
    segments.json/transcript.json. If they are missing -- the realign check
    failed (raw and YouTube video differ by more than the threshold) or the day
    was run with --skip-realign -- this script errors and tells you the
    recommended `yt_offset` to put into the [[days]] entry; the YouTube export
    (publish_youtube.py) is unaffected and still works.
  - day with path= only (raw, no YouTube video): the viewer has nothing to embed,
    so only the YouTube export is supported for such days; this script errors.

Serve OUTDIR over http from any static host, e.g.
`python3 -m http.server -d OUTDIR 8080`; open `?day=<index|title>` to preselect.

Options: --workdir-root (override the config's workdir_root), --viewer-dir,
--no-build (require an existing viewer/dist), --data-only (write only
config.json + days/ + manifest into OUTDIR, e.g. into an already-built dist),
--with-videos, --force (allow reusing a non-empty OUTDIR), --title (page title),
--video-id slug-or-title=VIDEO_ID (repeatable).
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))
import pipeline  # noqa: E402  (load_config, slugify, video_id_from_url)


def log(msg: str) -> None:
    print(msg, flush=True)


def resolve_days(config_path: Path, workdir_root_override: str | None) -> tuple[list[dict], Path]:
    """The [[days]] entries with their workdirs, resolved exactly like
    pipeline.run_pipeline does in --config mode."""
    toml_globals, entries = pipeline.load_config(config_path)
    root = Path(workdir_root_override or toml_globals.get("workdir_root", "work"))
    days: list[dict] = []
    used: dict[str, int] = {}
    for i, entry in enumerate(entries, 1):
        title = entry["title"] or f"Day {i}"
        workdir = (Path(entry["workdir"]) if entry.get("workdir")
                   else root / pipeline.slugify(title))
        slug = pipeline.slugify(title)
        n = used.get(slug, 0)
        used[slug] = n + 1
        if n:
            slug = f"{slug}-{n + 1}"
        days.append({"index": i, "title": title, "url": entry["url"],
                     "path": entry["path"], "workdir": workdir, "slug": slug})
    return days, root


def video_id_for(day: dict, overrides: dict[str, str]) -> tuple[str, str | None]:
    """(videoId, warning): --video-id wins (keyed by day slug or title), then the
    day's YouTube url, then raw.info.json's id (only a real id for url downloads).
    Days with path= only never reach this (the viewer does not support them)."""
    for key in (day["slug"], day["title"]):
        if key in overrides:
            return overrides[key], None
    if day["url"]:
        return pipeline.video_id_from_url(day["url"]), None
    info = day["workdir"] / "raw.info.json"
    vid = ""
    if info.exists():
        vid = str(json.loads(info.read_text()).get("id") or "")
    if re.fullmatch(r"[\w-]{11}", vid or ""):
        return vid, None
    return vid or day["slug"], (
        f"day {day['index']} ({day['title']!r}) has no YouTube url and raw.info.json id "
        f"{vid!r} is not a YouTube video id -- the viewer cannot embed it; pass "
        f"--video-id {day['slug']}=VIDEO_ID or use ?v=VIDEO_ID in the page URL")


def ensure_viewer_dist(viewer_dir: Path, no_build: bool) -> Path:
    dist = viewer_dir / "dist"
    if dist.is_dir() and any(dist.iterdir()):
        return dist
    if no_build:
        sys.exit(f"ERROR: {dist} does not exist and --no-build was given "
                 f"(run `npm run bundle` in {viewer_dir} first)")
    if shutil.which("npm") is None:
        sys.exit(f"ERROR: {dist} does not exist and npm is not on PATH to build it "
                 f"(run `npm install && npm run bundle` in {viewer_dir}, or pass --data-only)")
    log(f"building the viewer app in {viewer_dir} (npm run bundle) ...")
    if not (viewer_dir / "node_modules").is_dir():
        subprocess.run(["npm", "install", "--no-audit", "--no-fund"],
                       cwd=viewer_dir, check=True)
    subprocess.run(["npm", "run", "bundle"], cwd=viewer_dir, check=True)
    if not (dist.is_dir() and any(dist.iterdir())):
        sys.exit(f"ERROR: npm run bundle did not produce {dist}")
    return dist


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Collate pipeline --config workdirs into a packaged viewer site.")
    ap.add_argument("config", type=Path, help="the same event TOML passed to pipeline.py --config")
    ap.add_argument("outdir", type=Path, help="output directory for the packaged viewer page")
    ap.add_argument("--workdir-root", default=None,
                    help="override the config's workdir_root (default: its value, else 'work')")
    ap.add_argument("--viewer-dir", type=Path, default=REPO_ROOT / "viewer",
                    help="viewer checkout to bundle from (default: ./viewer)")
    ap.add_argument("--no-build", action="store_true",
                    help="never run npm; require an existing <viewer-dir>/dist")
    ap.add_argument("--data-only", action="store_true",
                    help="write only config.json + days/ + manifest.json into OUTDIR "
                         "(no viewer app copy/build -- for dropping into an existing dist)")
    ap.add_argument("--with-videos", action="store_true",
                    help="also copy each day's out/*.mp4 and *.srt into days/<slug>/videos/")
    ap.add_argument("--force", action="store_true",
                    help="allow OUTDIR to exist and be non-empty (it is wiped)")
    ap.add_argument("--title", default=None, help="page <title> for the packaged index.html")
    ap.add_argument("--video-id", action="append", default=[], metavar="SLUG_OR_TITLE=VIDEO_ID",
                    help="override the YouTube video id for a day (repeatable); by default "
                         "it comes from the day's url=")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    config_path = args.config.resolve()
    if not config_path.exists():
        sys.exit(f"ERROR: config not found: {config_path}")
    outdir = args.outdir.resolve()
    if outdir.exists() and not outdir.is_dir():
        sys.exit(f"ERROR: {outdir} exists and is not a directory")
    if outdir.is_dir() and any(outdir.iterdir()):
        if not args.force:
            sys.exit(f"ERROR: {outdir} exists and is not empty (use --force to wipe it)")
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True)

    overrides = {}
    for item in args.video_id:
        if "=" not in item:
            sys.exit(f"ERROR: --video-id expects SLUG_OR_TITLE=VIDEO_ID, got {item!r}")
        k, v = item.split("=", 1)
        overrides[k.strip()] = v.strip()

    days, workdir_root = resolve_days(config_path, args.workdir_root)
    log(f"config: {config_path} (workdir_root={workdir_root}, {len(days)} day(s))")

    # --- the viewer app itself -------------------------------------------------
    if not args.data_only:
        dist = ensure_viewer_dist(args.viewer_dir.resolve(), args.no_build)
        log(f"viewer app: copying {dist} -> {outdir}")
        shutil.copytree(dist, outdir, dirs_exist_ok=True)
        # drop the bundled samples; the real collated data is written below
        for rel in ("config.json", "transcript.json", "segments.json"):
            (outdir / rel).unlink(missing_ok=True)
        shutil.rmtree(outdir / "days", ignore_errors=True)
        if args.title:
            index = outdir / "index.html"
            if index.exists():
                html = index.read_text()
                html = re.sub(r"<title>.*?</title>",
                              f"<title>{args.title}</title>", html, count=1, flags=re.S)
                index.write_text(html)
                log(f"page title set to {args.title!r}")

    # --- per-day data ------------------------------------------------------------
    viewer_days = []
    manifest_days = []
    for day in days:
        wd = day["workdir"]
        warnings: list[str] = []
        if day["path"] and not day["url"]:
            sys.exit(f"ERROR: day {day['index']} ({day['title']!r}) is raws-only "
                     f"(path= without url=): the viewer embeds the YouTube video, so "
                     f"only the YouTube export (publish_youtube.py) is supported for "
                     f"raws-only days")
        # The viewer plays the YouTube video and seeks to the timestamps in
        # segments.json/transcript.json, so those must be in the YouTube video's
        # timeline. For a day with both path= and url= that is the realigned
        # segments-yt.json/transcript-yt.json written by the pipeline's stage-6
        # realign check; for a url=-only day the plain files already are.
        if day["path"] and day["url"]:
            seg_src, tr_src = wd / "segments-yt.json", wd / "transcript-yt.json"
            timeline = "youtube-realigned"
            if not (seg_src.is_file() and tr_src.is_file()):
                hint = ""
                rj = wd / "realign.json"
                if rj.is_file():
                    try:
                        r = json.loads(rj.read_text())
                        if not r.get("ok"):
                            hint = (f" The realign check failed ({r.get('reason')}); add "
                                    f"`yt_offset = {float(r.get('correction') or 0.0):.3f}` "
                                    f"to this day's [[days]] entry in {config_path} and "
                                    f"re-run the pipeline to enable the viewer for it")
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pass
                sys.exit(f"ERROR: day {day['index']} ({day['title']!r}) has both path= and "
                         f"url= but {seg_src.name}/{tr_src.name} are missing in {wd} -- "
                         f"run the pipeline for this day first{hint}")
            correction = None
            rj = wd / "realign.json"
            if rj.is_file():
                try:
                    correction = json.loads(rj.read_text()).get("correction")
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            if correction is not None:
                timeline += f" (constant correction {float(correction):+.3f}s)"
        else:
            seg_src, tr_src = wd / "segments.json", wd / "transcript.json"
            timeline = "youtube (raw.mp4 is the download)"
        for req in (seg_src, tr_src):
            if not req.is_file():
                sys.exit(f"ERROR: day {day['index']} ({day['title']!r}): {req} is missing -- "
                         f"run the pipeline for this day first (workdir={wd})")
        video_id, warn = video_id_for(day, overrides)
        if warn:
            warnings.append(warn)
            log(f"WARNING: {warn}")

        day_dir = outdir / "days" / day["slug"]
        day_dir.mkdir(parents=True, exist_ok=True)
        copied = []
        for src, name in ((seg_src, "segments.json"), (tr_src, "transcript.json")):
            shutil.copyfile(src, day_dir / name)
            copied.append(f"days/{day['slug']}/{name}")
        out_dir = wd / "out"
        for name in ("chapters.txt", "sync-report.txt", "align-report.txt"):
            if (out_dir / name).is_file():
                shutil.copyfile(out_dir / name, day_dir / name)
                copied.append(f"days/{day['slug']}/{name}")
        if args.with_videos and out_dir.is_dir():
            vid_dir = day_dir / "videos"
            vid_dir.mkdir(exist_ok=True)
            for f in sorted(out_dir.iterdir()):
                if f.suffix in (".mp4", ".srt") and f.is_file():
                    shutil.copyfile(f, vid_dir / f.name)
                    copied.append(f"days/{day['slug']}/videos/{f.name}")
        viewer_days.append({"title": day["title"], "videoId": video_id,
                            "dir": f"days/{day['slug']}"})
        manifest_days.append({"title": day["title"], "slug": day["slug"],
                              "videoId": video_id, "workdir": str(wd),
                              "timeline": timeline,
                              "dir": f"days/{day['slug']}", "files": copied,
                              "warnings": warnings})
        log(f"day {day['index']}: {day['title']!r} -> days/{day['slug']}/ "
            f"(videoId={video_id}, timeline: {timeline}, {len(copied)} file(s))")

    (outdir / "config.json").write_text(json.dumps({"days": viewer_days}, indent=2) + "\n")
    usage_csv = workdir_root / pipeline.USAGE_CSV_NAME
    if usage_csv.is_file():
        shutil.copyfile(usage_csv, outdir / usage_csv.name)
        log(f"copied {usage_csv} -> {outdir / usage_csv.name}")
    manifest = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "config": str(config_path),
        "workdir_root": str(workdir_root),
        "data_only": args.data_only,
        "with_videos": args.with_videos,
        "days": manifest_days,
    }
    (outdir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    log(f"DONE. Packaged viewer page in {outdir} "
        f"({len(viewer_days)} day(s), {'data only' if args.data_only else 'app + data'})")
    log(f"serve it over http from any static host, e.g.:  python3 -m http.server -d {outdir} 8080")


if __name__ == "__main__":
    main()
