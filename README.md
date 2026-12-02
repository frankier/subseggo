# subseggo

![logo](https://raw.githubusercontent.com/frankier/subseggo/main/logo.png)

🤖 This repo is 100% vibe coded and the README is all LLM text 🤖 

YouTube → subtitles → hierarchical segmentation → cut videos with aligned subtitles

`pipeline.py` is a PEP 723 script (`uv run --script`) that:

1. **download** – grabs a YouTube video with `yt-dlp` → `work/<video_id>/raw.mp4`
2. **transcribe** – cuts the audio into chunks and sends each one to the selected
   provider's `POST /v1/audio/transcriptions` endpoint. The chunk boundaries come
   from the audio itself: `silencedetect` finds every stretch below
   `--silence-dbfs` (default −60), each chunk runs from the first non-silent sample
   to the next silence of at least `--chunk-silence-min-seconds` (default 30 s), and
   a speech region still longer than `--chunk-minutes` (55) is split into the
   fewest equal pieces that fit, overlapping by `--chunk-overlap-seconds`
   (default 60 s). Silences are never uploaded — 42 % of a typical conference day —
   and no chunk contains one, which is the point (see *Why the chunk boundaries
   follow silence*). Each chunk's transcript is then checked against its own audio
   (`transcript-coverage.txt`; `--no-transcript-coverage-check` disables). The
   default is **Voxtral-3-small** (`voxtral-small-transcribe-3`) with segment timestamps
   → `transcript.json`, `raw.srt`, `transcript.txt`. With Mistral, **speaker
   diarization** is on by default (`diarize=true`): every segment then carries a
   `speaker_id` label (e.g. `speaker_1`; labels are assigned per chunk, so the same
   label in two chunks is not guaranteed to be the same person), kept in
   `transcript.json` and used to color the subtitles by speaker in the viewer
   (`--no-diarize` disables; OpenAI Whisper has no diarization)
3. **segment** – pipes the timestamped transcript to **`pi` in oneshot mode**
   (`pi --print --session <workdir>/agent-scratch/pi-session.jsonl --model
   mistral/mistral-large-latest --thinking medium`, plus `--effort medium` when the
   pi build supports it; the literal Mistral-Large-3 id `mistral/mistral-large-2512`
   can be pinned with `--segment-model`). pi always runs with a **bare config**:
   `PI_CODING_AGENT_DIR` points at a fresh empty dir in `agent-scratch/`, so the
   user's `~/.pi/agent` (settings, extensions, custom models, auth) is never read —
   same as inside the Docker image, where no `~/.pi/agent` exists; the API key comes
   from the selected provider's environment variable. The command asks the model to
   segment hierarchically into **segments (icebreaker/episode/off-air/break) →
   sections (content/exercise/break) → subsections** → intermediate format
   `segments.json`. Days are never
   guessed: with `--config` each video is one day named by its `[[days]]` entry;
   a single-video run gets no day level at all. The pi run **persists its transcript**:
   `pi-session.jsonl` (pi's native JSONL session — inside the bwrap sandbox it is
   written to the writable `agent-scratch/` and copied out afterwards; pi appends
   incrementally, so it survives even a crashed run) and `pi-transcript.json` (a
   plain-JSON extraction: messages with text/tool calls/tool results, per-message
   usage, and summed token + cost totals).
   The prompt tells the model to first anchor every boundary to a transcript
   timestamp, then optionally fine-tune it visually: `ffprobe` keyframe listing +
   `ffmpeg` frame extraction, ImageMagick `compare -metric` between frames, and
   viewing the extracted frames directly (the model is multimodal). Cut points
   should land on video keyframes — seek **backwards** to the previous keyframe at
   the beginning of a segment (a mid-GOP start would make the stream-copied cut
   begin at the *next* keyframe, dropping the segment start), and **forwards** to
   the next keyframe at the end of one so the tail is not cut off mid-GOP.
   With `--schedule-url URL` (or `schedule_url = "..."` in the TOML), the pipeline
   also downloads the event's schedule page (e.g.
   `https://scicomp.aalto.fi/training/scip/python-for-scicomp-2026/#schedule`),
   extracts the section the URL's `#fragment` points at (a `<section id=...>`, or a
   heading plus everything up to the next same-level heading), converts it to
   markdown with a small built-in HTML→markdown converter, and embeds it in the
   prompt. The page is cached in the workdir (`schedule.html`/`.md`/`.json`, keyed
   by URL + content hash), capped at 30 000 chars, and a failed download only warns
   — the run continues without a schedule. The prompt tells the model to take the
   **titles** from the schedule, but that the schedule is only a **plan**: what
   happened in the video is the actual source of truth. Diarized transcripts also
   prefix each prompt line with its `speaker_id`, so the model can tell speakers
   apart.
4. **edit** – cuts each output's kept ranges (everything except `break`/`off-air`
   nodes, at any level of the tree) straight out of
   `raw.mp4` with `-c copy`, rebases `raw.srt` onto the resulting timeline, and then
   muxes/burns the subtitle (`subs-` prefix when embedded). The cutting is done here
   rather than by a tool, because every detail of the timeline has to be controlled:
   - each range starts at the **exact PTS** of the nearest video keyframe (`--no-snap-keyframes`
     disables that). A stream copy can only begin on a keyframe, so a boundary that
     is not one has to move; snapping to the *nearest* keyframe rather than always
     forwards avoids the silent loss of up to a GOP of content per cut, and any move
     over 2 s is logged.
   - ffmpeg seeks with `-ss` as an **input** option, which lands on the keyframe at or
     before the requested time. An output-side `-ss` (what ffmpeg-editlist used) drops
     packets until the *next* keyframe and so loses content instead.
   - the parts are joined with the concat demuxer **declaring each part's duration
     explicitly**. Without that it advances by each part's container duration — the
     longer of its two tracks — so audio creeps ahead of video and of the .srt at
     every join (55 ms per join, unbounded in the number of cuts).
   - the `.srt` is rebased from the ranges *actually cut*, and a cue broken by a cut
     is clipped and merged back rather than emitted twice.
   `--reencode` re-encodes instead, which seeks frame-accurately and needs no
   keyframes at all.
5. **align** – measures the result and repairs it. At `--align-samples` points
   (default 8) it finds where the output's sound really came from by
   cross-correlating its loudness envelope against `raw.mp4` across
   `±--align-search-seconds` (default 3 s), and independently locates a 1 s burst of
   downscaled greyscale frames to do the same for the picture. Measurements that
   cannot be trusted (silence, or a static slide where every offset ties) are
   rejected rather than guessed. The sidecar `.srt` is then shifted by the
   interpolated lag, so whatever residual the cut and the transcript leave is
   cancelled and reported (`out/align-report.txt`) instead of shipped. Disable with
   `--no-align-check`, or measure without rewriting the `.srt` with `--no-align-repair`.
6. **realign** – only for days that have **both** a local raw (`path=`) and a YouTube
   `url=`: the url is downloaded as `yt.mp4` and *checked* against `raw.mp4` (the raw
   is always the processing source). At `--realign-samples` points (default 24) the
   raw's loudness envelope is cross-correlated against the YouTube audio over
   `±--realign-search-seconds` (default 30 s) and a 1 s frame burst is matched
   independently for the picture, giving the constant offset `c` with
   `yt_time = raw_time + c`. The two files are supposed to be the same recording, so
   the check is strict: if `|c| > --realign-threshold-seconds` (default 0.1 s) or the
   offset is not constant, the run **carries on but errors at the very end** and the
   viewer export stays disabled for that day; the recommended constant is printed and
   written to `workdir/realign-report.txt` / `realign.json` (cached, fingerprint-bound
   to both files). Putting that constant into the config as `yt_offset = <c>` is the
   human vouching for the pair: the measurement is skipped and the viewer works again.
   When the check passes, the constant is applied to `segments.json`/`transcript.json`
   and written as `segments-yt.json` / `transcript-yt.json` — used **only** by the
   viewer export (the viewer plays the YouTube video and seeks to those timestamps);
   every other output stays on the raw timeline. Days with only `url=` need no
   realign (`raw.mp4` *is* the download); days with only `path=` support only the
   YouTube export, not the viewer.

## Why the chunk boundaries follow silence

The subtitles were once badly out of sync, and the cut/mux/`.srt` stage was not the
cause: measured on rebuilt outputs of that day, audio, video and `.srt` agreed
within 50 ms. The transcription was. A provider's segment timestamps are produced per chunk, so
its idea of how quickly time passes inside a chunk is the only thing that can put
cues minutes away from the speech they belong to — and a long silence inside a
chunk is where that estimate goes wrong. On one day of a three-day event:

| chunk | real silence | what the provider emitted | effect on that chunk's cues |
| --- | --- | --- | --- |
| 3 | 347.7 s | 77.9 s | +92 s before it, −180 s after |
| 4 | 714 s | 925 s | +211 s, and a 484.6 s silence shrank to 36.9 s |

Chunk 4 also degenerated into a repetition loop around 16190–16700 s: 910 cues
carrying 56 distinct texts. Nothing downstream can repair that, because the error
is not a shift but a locally varying warp.

The silences themselves are real — 42–54 % of each day is constant-`-91 dBFS`
audio — so they are worth avoiding rather than tolerating: no chunk contains one,
none is uploaded (42 % less audio), and each chunk's transcript is checked against
its own audio afterwards so that a provider which still drifts is reported instead
of quietly shipped. The post-edit alignment pass then measures what actually
landed and cancels the residual.

## Outputs (in `work/<video_id>/out/`)

- `original-with-subs.mp4` – the original mp4 with subtitles applied
- `<NN>-<segment>.mp4` – one file per kept segment (icebreaker/episode),
  **`break`/`off-air` parts removed**, subtitles applied (`subs-` prefix when embedded)
- `full-nobreaks.mp4` – the whole video with all `break`/`off-air` parts removed
  (disable with `--no-combined`)
- `chapters.txt`, `sync-report.txt` (structural: does each output's video timeline
  match the timeline its `.srt` was rebased onto, plus the measured alignment),
  `align-report.txt` (per output, the lag measured at every sample point), plus
  intermediates in the workdir: `transcript.json`, `raw.srt`,
  `transcript-coverage.txt`, `segments.json`, `keyframes.json`, `silences.json`,
  `segment-prompt.md`, `segment-raw-output.txt`, `pi-session.jsonl`,
  `pi-transcript.json`. For raw-sourced days with a `url=` (both `path=` and
  `url=`), additionally: `yt.mp4` + `yt.info.json` (the YouTube reference),
  `realign-report.txt` + `realign.json` (the stage-6 check), and
  `segments-yt.json` + `transcript-yt.json` — the segments/transcript on the
  **YouTube timeline** (raw times + the measured constant correction), used only
  by the viewer export.

## API accounting

Every API request is recorded as one row in an **`api-usage.csv`** ledger, itemized
per day/step — columns: `timestamp, day, step, detail, model, requests, input_tokens,
output_tokens, cache_read_tokens, cache_write_tokens, total_tokens, audio_seconds,
cost_usd`.

- **config mode**: one CSV at the workdir root (`workdir_root/api-usage.csv`, e.g.
  `pyscicomp2025/api-usage.csv`), rows carry the `day` column.
- **single-video mode**: the CSV lives in the video's workdir (`work/<id>/api-usage.csv`).

Rows are appended when a request is actually made (cached transcription chunks are
not re-billed), so re-running a command never double-counts. Transcription usage
(`usage.prompt_audio_seconds` + tokens) is also cached per chunk in
`workdir/chunks/chunk-NNN.json` and aggregated into `transcript.json`; the segment
step's usage/cost is read from `pi-transcript.json`.

The `detail` field includes the provider on new rows. Transcription cost is
estimated from list prices and audio duration. The segmentation ledger uses pi's
catalog-derived cost from the session when available. Override transcription
prices with `OPENAI_TRANSCRIBE_USD_PER_AUDIO_HOUR` (Whisper default 0.36) or
`MISTRAL_TRANSCRIBE_USD_PER_AUDIO_HOUR` (default 0.24). Mistral token-price
fallbacks can be overridden with `MISTRAL_USD_PER_1M_INPUT`
(2.0), `MISTRAL_USD_PER_1M_OUTPUT` (6.0), `MISTRAL_USD_PER_1M_CACHE_READ` (0.2),
`MISTRAL_USD_PER_1M_CACHE_WRITE` (0.0).

After **any** command (even a failed or fully-cached one) the pipeline prints the API
usage of the run (per day/step) and the total recorded in the ledger.

## Run locally

```sh
export MISTRAL_API_KEY=...
uv run --script pipeline.py "https://www.youtube.com/watch?v=VIDEO_ID" \
    --workdir work/VIDEO_ID
```

## Multi-day events via a TOML config

Instead of one video, pass `--config event.toml` listing the **day videos** of an
event (see `config.example.toml`):

```toml
workdir_root = "work"
language = "en"
subs = "embed"
schedule_url = "https://scicomp.aalto.fi/training/scip/python-for-scicomp-2026/#schedule"

[[days]]
url = "https://www.youtube.com/watch?v=DAY1_VIDEO_ID"
title = "Day 1"

[[days]]
path = "/data/event/day2.mp4"     # local file works too
title = "Day 2"

[[days]]                          # both: raw is processed, YouTube is the viewer ref
path = "/recordings/day3-obs.mkv"
url = "https://www.youtube.com/watch?v=DAY3_VIDEO_ID"
title = "Day 3"
# yt_offset = 0.042               # manual realign correction (see stage 6)
```

```sh
uv run --script pipeline.py --config event.toml
```

Each `[[days]]` entry must have at least one of `url=` (YouTube) or `path=` (local
file), plus an optional `title=` that names the day. With **both**, `path=` is the
processing source (`raw.mp4`) and `url=` is downloaded separately (`yt.mp4`) for the
stage-6 realign check that feeds only the viewer export; a `path=`-only day has no
YouTube video, so only the YouTube export (not the viewer) is supported for it.
Every video is processed in
its own workdir (`workdir_root/<slug(title)>`, or `workdir=` if given) and treated
as exactly that one day — the segment stage never guesses days; the day only
appears as context in the prompt and as a header in `chapters.txt`. Top-level TOML
keys set global options, `[[days]]` entries may override them per day, and
explicit CLI flags win over both (resolution: CLI > per-day TOML > global TOML >
built-in default).

Requirements on PATH: `uv`, `ffmpeg`, `ffprobe`, ImageMagick (`compare`, used only by
the *segment* model when it fine-tunes cut points visually), `pi`, `node` (yt-dlp JS
runtime). No ffmpeg-editlist: the edit stage cuts the video itself.
Options: `--language en`, `--subs embed|burn|sidecar`, `--reencode`,
`--transcribe-provider`, `--segment-provider`,
`--transcribe-model`, `--segment-model`, `--effort`, `--chunk-minutes`,
`--chunk-silence-min-seconds`, `--chunk-overlap-seconds`, `--silence-dbfs`,
`--silence-min-seconds`, `--no-transcript-coverage-check`,
`--skip-download/--skip-transcribe/--skip-segment/--skip-edit`, `--force-edit`,
`--no-snap-keyframes`, `--align-samples`, `--align-search-seconds`,
`--no-align-check`, `--no-align-repair`, `--sandbox auto|bwrap|none`,
`--skip-realign`, `--realign-samples`, `--realign-search-seconds`,
`--realign-threshold-seconds`, `--yt-offset SECONDS`, `--raw-file PATH`
(single-video mode: process a local file, URL stays the viewer reference),
`--mock-transcript`, `--mock-segments` (offline testing), `--no-diarize`
(skip speaker diarization in transcription), `--schedule-url URL` (event
schedule page whose `#fragment` section is converted to markdown and added to
the segmentation prompt as a plan). See `--help`.

## Providers

Transcription and segmentation each default to Mistral. Set either provider to
`"openai"` at the top level or in a `[[days]]` entry, or pass the corresponding
CLI flag. Supply `MISTRAL_API_KEY` and/or `OPENAI_API_KEY` in the environment for
the stages that make API calls. For Docker, pass the keys with `-e MISTRAL_API_KEY`
and/or `-e OPENAI_API_KEY`.

| Provider | Transcription model | Segmentation model | Segmentation effort |
| --- | --- | --- | --- |
| `mistral` | `voxtral-small-transcribe-3` | `mistral/mistral-large-latest` | `medium` |
| `openai` | `whisper-1` | `openai/gpt-6.1-terra` | `medium` |

For example, this event uses Voxtral for transcription and Terra for
segmentation. To switch transcription to OpenAI, set
`transcribe_provider = "openai"`.

```toml
transcribe_provider = "mistral"
segment_provider = "openai"

[providers.openai.transcribe]
model = "whisper-1"

[providers.openai.segment]
model = "gpt-6.1-terra"
effort = "medium"

[[days]]
path = "recordings/day-1.mp4"
title = "Day 1"
```

The provider tables are optional. Existing `transcribe_model`, `segment_model`
and `effort` overrides take precedence over the selected provider's settings.
If a day or CLI flag switches providers, model and effort overrides from TOML
apply only where the provider matches. OpenAI transcription model overrides must
support segment timestamps in `verbose_json`.

OpenAI transcription uses Whisper's timestamped response as a temporary bridge
until its [scheduled shutdown on February 26, 2027](https://developers.openai.com/api/docs/guides/speech-to-text#timestamps).
OpenAI audio uploads must be under 25 MB. The default 55-minute MP3 chunks fit
under this limit, and the silence-aware chunking above only makes them shorter.
Set a smaller `chunk_minutes` if needed.

## Retries and resuming a partial run

- Each transcription chunk is retried on HTTP 5xx/429/network errors with
  exponential backoff + jitter: `--max-retries 5 --retry-base-seconds 2
  --retry-max-seconds 120` (2s, 4s, 8s, … capped at 120s). Other 4xx errors are
  fatal immediately.
- Every finished chunk's API result is cached atomically in
  `workdir/chunks/chunk-NNN.json`, tagged with a fingerprint of the chunking that
  produced it (offsets, silences, settings). If a run dies (e.g. a persistent 520 on the last
  chunk), just **re-run the same command**: finished chunks are loaded from cache
  and only the missing ones are re-requested. Same for the other stages:
  `raw.mp4`, `transcript.json`, `segments.json` and the `.edit-done` marker make
  download/transcribe/segment/edit resumable. A provider, model or effort change
  refreshes the affected stage and its downstream outputs. Use distinct workdirs
  to keep outputs from both runs for comparison. `--skip-*` forces skipping a stage
  and `--force-edit` redoes the edit stage.
- `workdir/keyframes.json` (the video keyframe probe used for cut snapping) is
  probed once right after download and cached with a fingerprint of `raw.mp4`
  (size + sha256 of the first 1 MiB). The cache is written atomically and
  validated on read: a corrupt or foreign file is moved aside to
  `keyframes.json.bad-*` and re-probed, and a cache from a different `raw.mp4`
  is ignored -- neither crashes the pipeline.

## Sandboxing the segment agent

The `pi` oneshot that segments the video is run inside a bubblewrap sandbox
(`--sandbox auto`, the default; `bwrap` must be on PATH, `none` disables): a
whitelist, not a read-only whole filesystem. Mounted are only the system trees
needed to run the tools and reach the model API (`/usr`, `/etc`, `/run`, `/opt`,
`/sys`, `/bin`, `/sbin`, `/lib`, `/lib64`, plus the `pi` binary itself when it is
installed outside those, e.g. under `~/bin`), and of the workdir just its input
files (`segment-prompt.md`, `raw.mp4`, `raw.info.json`, `keyframes.json`,
`silences.json`, `transcript.*`) read-only at their original paths, plus a writable
`workdir/agent-scratch/` and an ephemeral `/tmp`. A previous run's outputs
(`segments.json`, `pi-session.jsonl`, `pi-transcript.json`, ...), the other
days' workdirs of a `--config` event, the usage ledger and the rest of the
filesystem are not mounted at all, so the agent can neither read nor modify
them. It also gets only the `read` and `bash` tools (`--tools read,bash`).
Network stays up for the model API call. With `--sandbox auto` and no `bwrap`,
the pipeline warns and runs unsandboxed.

Independently of the sandbox, pi never uses the user's `~/.pi/agent`: every pi
invocation (including the `--help` capability probes) gets `PI_CODING_AGENT_DIR`
pointing at a freshly emptied `workdir/agent-scratch/pi-agent/`, so pi runs on its
built-in defaults — the same bare configuration as inside the Docker image. Pi
reads the selected provider's API key from the environment and resolves the
model from its built-in catalog via `--model`. The bare
dir lives in `agent-scratch/`, so it is writable both inside the bwrap sandbox
(the only writable bind) and outside. Unit tests:
`uv run --script tests/test_pipeline_units.py`.
- Test the retry/resume logic offline against a mock API:
  `tests/mock_mistral_server.py` (env `FAIL_FIRST=N` fails the first N requests
  with 520, `FAIL_FILE` fails while the file exists), then run with
  `MISTRAL_API_BASE=http://127.0.0.1:8799/v1 MISTRAL_API_KEY=dummy ...`.

## Run in Docker

```sh
docker build -t yt-segment .
docker run --rm \
    -e MISTRAL_API_KEY="$MISTRAL_API_KEY" \
    -v "$PWD/work:/work/work" \
    yt-segment "https://www.youtube.com/watch?v=VIDEO_ID"
```

With rootless podman on an SELinux system the bind mount needs a relabel
(`-v "$PWD/work:/work/work:Z"`); otherwise the container cannot write into it.
The pipeline was tested end-to-end in this image (download → silence-aware
chunking → Voxtral transcription → pi segmentation → keyframe cutting → alignment
→ mp4 + mov_text outputs).

The image is `debian:bookworm-slim` + ffmpeg + ImageMagick + Node 22 (official
tarball; pi needs ≥ 22.19, yt-dlp uses it as JS runtime) + `uv` + `pi`
(`npm i -g @earendil-works/pi-coding-agent@1.5.2`). Entrypoint is
`uv run --script /app/pipeline.py`, so all script args pass straight through.

## Publishing

Two scripts turn the pipeline's `--config` outputs into published artifacts. Both
take the same event TOML as `pipeline.py --config` and resolve each day's workdir
the same way (`workdir=` if given, else `<workdir_root>/<slug(title)>`).

**Viewer page** — `publish_subseggo_viewer.py` collates the per-day workdirs into
one directory that is a complete, ready-to-upload static site for the `viewer/`
app (built on demand with `npm run bundle` unless `--no-build`):

```sh
uv run --script publish_subseggo_viewer.py event.toml dist-site/ --title "PySciComp 2025"
```

`dist-site/` gets the bundled viewer plus `config.json` (`{"days": [{title,
videoId, dir}]}`), `days/<slug>/{transcript.json, segments.json}` and the
`out/chapters.txt` / sync / align reports per day, `api-usage.csv`, and a
`manifest.json` audit trail (which records per day whether the exported timeline
is the YouTube one and the correction applied). `--with-videos` also copies the
cut mp4s + srt sidecars into `days/<slug>/videos/`; `--data-only` writes only the
data files (into an already-built `viewer/dist`). Serve over http from any static
host (`python3 -m http.server -d dist-site/` works); `?day=<index|title>`
preselects a day. When the transcript was diarized, the viewer colors each
subtitle (text, speaker chip and left bar) by `speaker_id`, cycling an 8-color
palette in order of first appearance — see `viewer/src/subtitles.ts`. The viewer
plays the YouTube video and seeks to the exported
timestamps, so they must be in the YouTube timeline: for a day with both `path=`
and `url=`, the realigned `segments-yt.json`/`transcript-yt.json` from the
day's workdir are exported (the pipeline writes them when its realign check
passes, or when a manual `yt_offset` is configured — if the check failed, this
script errors and prints the recommended `yt_offset`); for a `url=`-only day the
plain `segments.json`/`transcript.json` already are. A `path=`-only day (raw, no
YouTube video) cannot be embedded — only the YouTube export supports it, and
this script errors on such days. `--video-id <slug>=VIDEO_ID` overrides the
day's video id.

**YouTube** — `publish_youtube.py` uploads each day's kept segment videos (the
plain cut `out/<NN>-<slug>.mp4` — YouTube does not surface embedded mov_text
subtitles, so the rebased sidecar `out/<NN>-<slug>.srt` is attached to each
uploaded video as a caption track via the captions API) into a playlist via the
YouTube Data API, and gives every video a chapter-formatted description:

```sh
uv run --script publish_youtube.py event.toml --playlist-title "PySciComp 2025" \
    --privacy unlisted --viewer-url "https://example.com/dist-site/"
```

`--playlist-title T` reuses the channel's existing playlist named T or creates
it; `--playlist-id ID` targets an existing playlist. Videos already in the
playlist (by title) are skipped, so re-running after a failure resumes cleanly.
The description ends with a `Chapters:` block of `M:SS title` lines (first
chapter at `0:00`) built from the segment's kept sections/subsections mapped onto
the cut video's timeline — removed breaks shift later chapters, exactly like the
rebased `.srt`. Auth is an OAuth installed-app flow: `--client-secrets` (or
`SUBSEGGO_YT_CLIENT_SECRETS` / `GOOGLE_CLIENT_SECRETS_FILE`, default
`./client_secret.json`) plus a cached token at `--token` (or `SUBSEGGO_YT_TOKEN`,
default `~/.config/subseggo/youtube-token.json`). `--dry-run` prints the whole
plan (files, titles, chapter descriptions) with no credentials. Options: `--day
SLUG_OR_TITLE` (repeatable), `--workdir-root`, `--privacy public|unlisted|private`
(default `unlisted`, also used for a newly created playlist).

## Intermediate format (`segments.json`)

```json
{
  "segments": [
    {
      "kind": "icebreaker | episode | off-air | break",
      "title": "...", "start": 0, "end": 5400,
      "sections": [
        {
          "kind": "content | exercise | break",
          "title": "...", "start": 0, "end": 1800,
          "sections": [
            {"kind": "content | break | exercise-start | exercise-break | exercise-review",
             "title": "...", "start": 0, "end": 600}
          ]
        }
      ]
    }
  ]
}
```

(The legacy `{"days": [{... "segments": [...]}]}` wrapper is still accepted and
flattened.) All times are seconds in the original video; children partition their
parent. The tree is up to three levels deep — **segments → sections → subsections**:

- Top-level segments are `icebreaker` / `episode`, plus `off-air` (a long silent
  stretch with a title card at its beginning and end) and `break` — a break
  *between* episodes is its own top-level segment, not nested inside an episode.
- Sections are `content` / `exercise` / `break`; a `break` may appear at any level,
  wherever the break actually is.
- Subsections subdivide a section one layer further: an `exercise` into
  `exercise-start` (instructions) / `exercise-break` (participants working) /
  `exercise-review` (reviewing the results), any other section into
  `content` / `break`. A section without subsections is a leaf.

Any node of kind `break` or `off-air`, at any level, is **removed** from the edited
outputs (`exercise-break` is not — it belongs to the exercise and stays).
`build_output_ranges()` turns this into one output per kept top-level segment (the
list of its kept leaf ranges; a top-level `break`/`off-air` produces no output),
and `render_ranges()` cuts them out of `raw.mp4` and rebases `raw.srt` onto the
result; `--no-combined` drops the extra output that concatenates everything kept.
