# Measured ffmpeg facts

Everything here was **measured on this machine against the real footage** with
`ffmpeg/ffprobe 9.0.1-full_build-www.gyan.dev`. Several results contradict the obvious approach.
Treat this as the source of truth; if you change an ffmpeg command line, re-verify against a real
file before landing it.

## Stream layout

| Camera | Codec | Dimensions | Streams |
|---|---|---|---|
| HERO8 BLACK | h264 / avc1 | 2704x1520 @ 60000/1001 | `avc1, mp4a, tmcd, gpmd, fdsc` |
| HERO13 Black | hevc / hvc1 | 5312x2988 @ 60000/1001 | `hvc1, mp4a, tmcd, gpmd` |

`gpmd` is the GoPro GPMF telemetry track (handler `GoPro MET`). It must survive merging — the
user drives RaceRender off it. `has_b_frames == 0` on both cameras. Keyframes sit on an exact
`n * 1.001 s` grid (measured deep into a 4 GB file, not just at the start).

## 1. `-map 0 -c copy -copy_unknown` FAILS

```
Could not find tag for codec none in stream #2, codec not currently supported in container
Could not write header (incorrect codec parameters ?): Invalid argument
```

The `tmcd` track cannot be muxed. This fails for **mp4 and mov alike**, and on direct input as
well as through concat. The canonical "preserve everything" incantation does not work here.

**Do this instead** — explicit mapping, with the `gpmd` index *probed, never assumed*:

```
-map 0:0 -map 0:1 -map 0:<gpmd_index> -c copy
```

Verified to work. The mov muxer regenerates a valid `tmcd` track by itself, so nothing is lost
there. `fdsc` (HERO8 only) is dropped and carries nothing RaceRender uses.

Do **not** add `-copy_unknown` back "for safety": it is unnecessary with explicit mapping, and its
presence invites a later simplification to `-map 0`, which breaks.

## 2. MKV cannot carry telemetry

```
Only audio, video, and subtitles are supported for Matroska
```

Matroska is therefore **disqualified** for GoPro output. MP4 only. (MKV is still the right choice
for YouTube downloads, where there is no `gpmd` and the codecs are VP9/AV1 + Opus.)

Add a preflight assertion: if `gpmd` is mapped, the output container must be MP4.

## 3. `inpoint` on a non-keyframe produces NEGATIVE timestamps

Asking for `inpoint 5.0` seeks **backward** to keyframe `4.004`, then rebases as `pts - inpoint`,
so the first packet lands at `-0.996`.

**Rule: snap every `inpoint` UP to a probed keyframe pts.** Snapping up (into the action) is
correct for this use case — the user is deleting dead time, so overshooting by <=1.001 s beats
showing a second of pit lane.

With `inpoint` on an exact keyframe the first video packet lands at exactly `0.000`.

`outpoint` is frame-accurate and needs no keyframe snapping: the demuxer drops packets with
`pts >= outpoint`, and with no B-frames a mid-GOP truncation decodes cleanly.

## 4. `-avoid_negative_ts make_zero` + a mapped `tmcd` = 3.34 s corruption

The input `tmcd` track carries a packet at `-3.34 s`. If `tmcd` were mapped, `make_zero` would
shift the **entire output** by 3.34 seconds to accommodate it.

This is safe **only because we do not map `tmcd`** (see #1). The two facts are load-bearing
together — keep this comment next to the flag in `render.py`.

## 5. ffconcat scripts need FORWARD-slash Windows paths

A backslash path inside a concat list is mangled — the parser treats `\` as an escape:

```
D:\VideoMaking\GoPro\2025-11-13\...   ->   GoPro\x025-11-13
```

So: `D:/VideoMaking/GoPro/...` inside the script, `D:\VideoMaking\...` for argv. These are two
distinct representations (`win_fwd` vs `win`) and must never be conflated.

Other concat-script rules:
- Single-quote each path; escape embedded `'` as `'\''`.
- Directives (`inpoint`/`outpoint`) come **after** the `file` line they modify.
- Absolute paths only.
- Never emit `duration` alongside `inpoint`/`outpoint` — the demuxer derives the length, and a
  disagreement desynchronises the whole downstream timeline.
- The same file may appear twice; that is exactly how an interior cut is expressed.
- Write the script to a real file (not stdin) so stdin stays free for `q`-based cancellation.

## 6. Timestamps across chapter boundaries are already correct

Measured at a real 2-file seam: video is bit-exactly continuous (last packet + one frame duration
== next file's first pts). Audio has a ~13 ms gap, and is **re-anchored to the video timeline at
every boundary**, so error does not accumulate over a long concat.

Therefore: **do not use `-fflags +genpts`.** It would synthesise timestamps over correct ones.

## 7. ffprobe 9.x emits every stream twice with `-of csv`

Caused by the new `[STREAM_GROUP]` section. **Always parse `-of json` and read `.streams` only.**

## 8. Costs, measured

| Operation | Cost |
|---|---|
| `ffprobe -show_streams -show_format` per file | ~0.25 s |
| Windowed keyframe probe (`-read_intervals "200%+6"`) | ~0.36 s |
| 60 s keyframe thumbnail strip, HERO8 h264 | ~3.3 s |
| 60 s keyframe thumbnail strip, HERO13 5.3K hevc | **~0.4 s** |
| Sequential read, D: drive | ~115-143 MB/s (the bottleneck) |

Input-side `-ss` (before `-i`) is what makes strips cheap — it seeks rather than streaming.
hwaccel is measurably unnecessary.

**Use `-discard:v nokey`, not `-skip_frame nokey`.** `-skip_frame` only spares the *decoder*; the
demuxer still reads every packet. `-discard:v` drops them at the demuxer. Measured on a real
HERO13 4K chapter, 60-frame strip, two independent offsets:

```
-skip_frame nokey   11.06 s / 11.00 s
-discard:v nokey     3.22 s /  3.14 s      3.5x faster
```

**Qualify the stream.** An unqualified `-discard nokey` was measured *worse* than either.
Adding `-discard:a all -discard:d all` helps further on the HERO8.

Two cautions on the figures in the table above: they were taken warm, and a cold run is several
times slower. And beware measuring with an `-ss` past end-of-file — it returns quickly with zero
frames and looks like a fast success. Always assert the frame count.

`-ss`/`-t` is exactly half-open `[ss, ss+t)`, so fixed tiles join with no gap and no duplicate.

**Do not parallelise strip extraction.** Measured 4x15 s concurrent = 9.2 s vs 6.0 s serial;
6x10 s = 14.3 s. The drive is the bottleneck and concurrency makes it thrash.

*Unresolved:* an agent reported that mjpeg refuses this footage as full-range unless
`format=yuvj420p` is appended to the filter chain, producing zero frames. **I could not reproduce
this** on either camera — the HERO8 is `yuvj420p` (genuinely full-range) and wrote frames with and
without the filter. Keep `format=yuvj420p` anyway: it is free, and it is a real mjpeg failure mode
even if the exact trigger here is unidentified.

## 9. `-movflags +faststart` is a real second pass

It rewrites the entire file to relocate the moov: roughly **+12 minutes on a 43 GB output** on
this drive. It buys progressive HTTP streaming, which nothing in this workflow needs. Default off.

Do not substitute fragmented MP4 (`+frag_keyframe+empty_moov`) — it breaks GPMF parsers and NLEs.

## 10. Cancellation crosses the WSL/Windows boundary

`Popen.terminate()` kills the WSL interop relay and can orphan an `ffmpeg.exe` holding a 40 GB
partial file. Instead:

1. Write `q\n` to stdin. ffmpeg finalises the moov and exits 0, leaving a *valid* shorter file.
2. After a timeout, PowerShell kill targeted by the job UUID embedded in the temp filename, so an
   unrelated ffmpeg is never touched.
3. Sweep stale `*.o2k-*.partial.mp4` on startup.

## Canonical render command

```
ffmpeg.exe -hide_banner -loglevel warning -y -progress pipe:1 -nostats \
  -f concat -safe 0 -i "D:\...\<uuid>.ffconcat" \
  -map 0:0 -map 0:1 -map 0:<gpmd> -c copy \
  -tag:v hvc1 \                                  # HEVC only
  -avoid_negative_ts make_zero \                 # safe ONLY because tmcd is unmapped
  -movflags +use_metadata_tags \
  -metadata creation_time=<from first member> \
  -f mp4 "D:\...\.<name>.o2k-<uuid>.partial.mp4"
```

The concat demuxer exposes no container metadata, so `-map_metadata 0` is a no-op — inject
`creation_time` explicitly from the first member's probe.

## 11. The `gpmd` index is NOT stable, and chapters of one clip can disagree

Audited across the **394** real source files (depth-restricted; see section 14 — an earlier
recursive count of 426 swept in 32 editing proxies and inflated these figures):

```
gpmd at index 3 : 389 files
gpmd absent     :   3 files   (GH020494, GH030494, GH110500)
gpmd at index 2 :   2 files   (GX010373/374 — no audio track at all)
```

Note every gpmd-less **source** is a broken chapter of the two clips below. All 32 proxies also
lack gpmd, which is what an earlier "35 absent" figure was really counting.

So `-map 0:3` is wrong for 5 files, and on the two audio-less clips it would have written
telemetry into what the muxer took to be an audio track.

Worse, **2 of 298 clips have chapters that disagree with each other**:

```
2025-03-08/HERO8 BLACK 1  clip 0494
  ch01 ('avc1','mp4a','tmcd','gpmd','fdsc')
  ch02 ('avc1','mp4a','tmcd','fdsc')          <- index 3 is now fdsc
  ch03 ('avc1','mp4a','tmcd','fdsc')

2025-04-06/HERO8 BLACK 1  clip 0500
  ch01..ch10 ('avc1','mp4a','tmcd','gpmd','fdsc')
  ch11       ('avc1','mp4a','tmcd','fdsc')    <- index 3 is now fdsc
```

In both cases it is the **final** chapter that lost its telemetry track — consistent with a
recording that ended abnormally (battery/card) so the `gpmd` track was never flushed.

This is the concrete silent-corruption case: the concat demuxer builds its stream list from the
**first** file and maps every later file **by index**. `-map 0:3` on clip 0494 would splice
`gpmd` from chapter 1 together with `fdsc` from chapters 2-3 into a single output track that
claims to be telemetry.

### Mapping policy

Derive the map from **all** members, never from the first:

- Map `gpmd` **only if every member has `gpmd` at the same index.**
- Otherwise **drop `gpmd` for the whole group**, warn loudly, and name the exact chapter that
  broke it so the user can decide.
- Chapters of one clip must still merge — they are one continuous recording. Refusing is not an
  option; dropping telemetry with a clear warning is.
- Assert video is index 0 and audio index 1 in every member before mapping them by index.

This costs telemetry on 2 clips out of 298. Everything else keeps it.

## 12. Same day, same camera, same geometry, different extradata

**16** distinct `CopySignature`s across the 394 real sources (23 if the 32 proxies are included —
an earlier "19" was measured over a mixed pool and does not reproduce).

`2025-06-03/HERO8 BLACK 1/` is the clearest case: **three** formats interleaved in one folder,
switching back and forth clip by clip.

```
GX010001  3840x2160  60fps   Main      8c885868
GX010002  5312x2988  120fps  Main      fad8aee7
GX010003  5312x2988  60fps   Main 10   8485404e
GX010006  5312x2988  120fps  Main      fad8aee7
```

Clips 0003-0005 sit between 120 fps clips, so this is not one mode change but repeated switching.
Two of these share geometry exactly (5312x2988) and differ only in frame rate, profile and
extradata.

Matching on geometry and codec alone would have permitted an unsafe stream copy. The **video
extradata CRC32 is the test that catches it**, which is why it is the primary field in
`CopySignature`.

## 13. The Windows binaries CAN read WSL-side files, over UNC

`wslpath -w` on a path inside the WSL filesystem yields a UNC path
(`//wsl.localhost/Ubuntu-22.04/home/...`), and `ffmpeg.exe` reads and concatenates those fine —
verified with a real fixture merge. This is what lets the test suite keep its fixtures in the
repo rather than on `D:`.

It is correct for tests and small files only. UNC access to the WSL VHD is markedly slower than
the `/mnt/d` 9p path, so **real renders must always use drive-letter paths**. Note also that the
forward-slash rule from #5 still applies inside concat scripts — UNC paths are no exception.

## 14. Valid GoPro filenames are NOT proof of a source file

Two `Proxies/` directories in the library hold editing proxies whose names match the GoPro
grammar exactly:

```
2025-07-12/HERO13 Black 2/Proxies/GX010081.MP4    406x720   h264   468K  ('avc1','mp4a','tmcd')
2025-07-12/HERO13 Black 2/GX010081.MP4          3840x2160   hevc    23M  ('hvc1','mp4a','tmcd','gpmd')
```

Same clip number, same duration (1.818483), wildly different content. A recursive scan yields
both as `(2025-07-12, HERO13 Black 2, clip 0081, chapter 01)` and may merge the 406x720 proxy in
place of the 4K original — a silently worthless render.

Defences, in order of reliability:

1. **Enumerate at the exact expected depth** (`<root>/<date>/<camera>/<file>`); never recurse.
2. Exclude `edits`, `Proxies`, dotfiles — case-insensitive, configurable.
3. **Hard-fail on a duplicate `(date, camera, clip, chapter)`**, naming both paths. This catches
   the whole class generically rather than depending on someone noticing a folder name.

The same collision arrives by a different route on a card: clip numbers **roll over and repeat**
across `100GOPRO`, `101GOPRO`, … so the containing folder may need to be part of the identity.

Corollary for counting: a recursive walk reports 426 files, a depth-2 glob 397, the correct
depth-restricted enumeration **394**. Any file count quoted without its method is meaningless.

## 15. `-read_intervals START%+DURATION` measures DURATION from the SEEK POINT

Measured on a real 3.3 GiB HERO13 file:

```
-read_intervals "200%+6"        ->  keyframes 199.199 … 204.204   (NOT 206)
-read_intervals "2.903%+0.150"  ->  keyframe  2.002 only
```

ffprobe seeks **backward** to the keyframe at or before START, then reads DURATION from *there*.
So the window ends up to one GOP earlier than the naive reading, and a window requested "just
after t" can contain **no keyframe after t at all**.

The failure this causes is nasty and quiet: a snap-up lookup concludes "no keyframe after t" when
it simply never read that far, and the cut silently lands somewhere else.

**Rule:** never record window coverage as `[START, START+DURATION]`. Record it as
`[first packet seen, last packet seen]`, carry an explicit EOF marker, and have lookups scan
forward until the requested time is *genuinely* covered.

This also means §8's ~0.36 s figure is for a window narrower than it appears. Measured range on a
3.3 GiB file is 0.15 s warm to 1.18 s cold.

## 16. A negative-timestamp leak is INVISIBLE in the output

With an unsnapped `inpoint`, the mp4 muxer hides the negative demuxer timeline inside an edit
list. `format.start_time` reads a positive, innocent-looking `+1.150667` — even with
`-avoid_negative_ts disabled`.

So **you cannot verify in-point correctness by probing the output.** Checking `start_time` is a
backstop, nothing more. The real defence is a preflight hard-block on any `inpoint` that was not
resolved from an actual keyframe probe.

To observe the true behaviour, probe the demuxer instead of the muxed file:

```
ffprobe -f concat -safe 0 -i <script> -show_packets
```

That shows `inpoint 2.500` yielding a first packet at **`-0.498000`** and retaining the whole GOP
back to 2.002, while `inpoint 2.002` and `3.003` both start cleanly at `0.000000`.

## 17. Trimming can silently delete the telemetry track entirely

`gpmd` carries roughly **one sample per 1.001 s**. An `outpoint` cutting through a sample drops
it, so every trimmed tail loses up to a second of telemetry — usually irrelevant.

The degenerate case is not irrelevant: **a kept span shorter than one telemetry sample
contributes no gpmd packets at all, and the muxer then omits the track entirely.** The result is
a valid-looking MP4 with no telemetry and no error anywhere. Reproduced on a 0.6 s render.

Make this a preflight **hard block**, with a warning for short trimmed segments — catching it
after a 30-minute render is too late.

## 18. Output stream count is not `len(map_args) / 2`

The mov muxer adds its own regenerated `tmcd` (see §1). A real 3-stream map produces a 4-stream
output: `('hvc1','mp4a','gpmd','tmcd')`. Verify stream **identities**, never the count, and allow
the muxer its own `tmcd`.

## 19. Windows paths inside FILTER arguments have their backslashes eaten — silently

Same class as §5, but worse, because it fails without an error. Measured:

```
-af "ametadata=mode=print:file=\\wsl.localhost\Ubuntu-22.04\tmp\o2kf2.vklC\m.txt"
```

writes a file literally named `wsl.localhostUbuntu-22.04tmpo2kf2.vklCm.txt` **in the process's
current working directory**. Every backslash is consumed as a filtergraph escape, the path
collapses to a relative filename, and ffmpeg exits 0.

A Windows path is doubly hostile inside a filtergraph: `\` escapes, and `:` separates options, so
even the drive letter in `D:\...` breaks the parse.

**Rules:**
- Never interpolate a `.win` path into a filter argument. If a filter must name a file, use
  forward slashes — which at least fails loudly (`Could not open ...`) rather than silently — and
  prefer a drive-letter path over UNC.
- Better: avoid file-writing filters altogether and parse the data off stdout/stderr.
- If you see an unexplained file appear in the CWD, this is almost certainly the cause.

Note this is specifically about *filter* arguments. Ordinary input/output path arguments are fine
with backslashes, and UNC output paths work correctly — both verified.

---

# yt-dlp invariants

Measured against the user's own channel with `yt-dlp 2026.08.19`. These are numbered from 20
to continue the ffmpeg series above, which ends at 19.

## 20. The obvious "max quality" selector resolves to HLS, and HLS + `--download-sections` HANGS

YouTube advertises the same 2160p60 VP9 encode **twice**: as a range-addressable `https` URL
(itag 315, tbr 18477) and through an HLS manifest (itag 628, manifest tbr 28621). Sorting with
`-S "...,br,..."` ranks the inflated manifest bitrate first:

```
-f "bv*+ba/b" -S "res,fps,hdr:12,vcodec,br,acodec,asr"   ->  628+140  proto=m3u8_native
-f "bv*[protocol^=https]+ba[protocol^=https]/b[...]"     ->  315+140  proto=https+https
```

Feeding the HLS format to `--download-sections` puts ffmpeg's hls demuxer into an endless loop
(`keepalive request failed`, `Cannot reuse HTTP connection for different host`): **0 bytes in
180 s, never exits**, and it orphans Windows processes.

So the protocol pin is not an optimisation, it is what makes the feature work at all. There is
**no HLS fallback** — a fallback that hangs is worse than a refusal — and preflight hard-blocks
any section download whose resolved format is m3u8.

**`protocol^=http_dash` matches nothing on this channel.** The advertised protocols are
`['https', 'm3u8_native', 'mhtml']`; yt-dlp reports YouTube's range-addressable DASH
representations as plain `https`. Verified: that selector errors with "Requested format is not
available".

## 21. Range downloads really do transfer only their own bytes

Measured end to end on a 2 h 19 m, 19.26 GB 4K60 upload, pulling 15 s:

```
40,909,130 bytes written   =  0.21 % of the file   in 13.6 s
```

and at the socket level, `bytes=9790004365-` — one seek straight into the section, 3 connections,
1 redirect. Confirmed independently with curl: `206 Partial Content`, exact `Content-Range`.

For comparison the full file at the measured 4.19 MB/s single-connection rate would be **77
minutes**. This is the entire point of the feature.

## 22. `--download-sections` padding is head-only, real, and variable

You get *more* than you asked for, at the front, because the demuxer seeks back:

```
asked 01:00:00.000-01:00:15.000 (15.000s)
got   17.428s starting at 00:59:57.572  (-2.428s)
```

Measured 2.412-2.428 s at 2160p (stable to one frame across requests) but **9.991 s** on a 20 s
request at 480p, where the container starts at the *audio* seek point and the first video packet
sits 4.266 s later. The two tracks seek independently, so report container start and video start
separately. Always tell the user the offset they actually got.

**`--force-keyframes-at-cuts` stays off** — it forces a full re-encode.

## 23. The GoPro snap-UP rule inverts here

Invariant #3 snaps an `inpoint` **up** because the user is deleting dead time and overshoot is
free. Downloading a section is the opposite: the user is targeting a moment, so overshoot
*loses* it. Measured on a 4K section with keyframes at 0.000 and 6.006, a requested start of
2.428 snapped up would begin **3.578 s late** — past the thing you wanted.

So head-trimming defaults to off, and `--trim keyframe` **refuses** above 1.5 s rather than
cutting past the action.

## 24. `--print` silently destroys non-ASCII

```
--print title  ->  SWS Sprints @ KIP Palmela |  +  =  in Final B and P17 to
```

Every emoji gone, exit 0, no warning. `PYTHONIOENCODING=utf-8` and `PYTHONUTF8=1` do not help.
Use `--print-to-file` (correct UTF-8, CRLF line endings) or `--dump-single-json` (safe because it
is ASCII-escaped). The on-disk filenames are fine — `｜` and emoji survive — so only the
*reporting* channel is lossy, which is exactly how a 19 GB file gets renamed wrongly.

## 25. Three environment traps

- **yt-dlp finds the wrong ffmpeg.** Left alone it resolves `ffmpeg` off `PATH` and picks up
  chocolatey's **7.1.1**, not the scoop **9.0.1** every measurement here was taken against.
  Always pass `--ffmpeg-location`.
- **`--cookies-from-browser edge` effectively never works on this machine.** It fails with
  `Could not copy Chrome cookie database`, exit 1, extraction aborts entirely. The first
  diagnosis was "Edge is running" — that is **wrong**. Verified with the Edge browser fully
  closed: eight background `msedgewebview2.exe` processes still hold
  `User Data/Default/Network/Cookies` open, and other Windows apps keep those alive. A plain
  `cp` of the file from WSL also fails with `Permission denied` despite mode `-rwxrwxrwx`
  (9p reports a permissive mode; Windows holds the real lock). **Closing Edge does not help.**
  Probe availability offline first, fall back to anonymous, and treat an exported
  `cookies.txt` as the working authentication path rather than the fallback.
- **`--trim-filenames` counts code points; Windows MAX_PATH counts UTF-16 units.** An emoji is
  1 code point but 2 units, so `--trim-filenames 40` produced a 43-unit stem. Derive the budget
  from the actual work directory and truncate with yt-dlp's field slicing so the `[<id>]` always
  survives.

## 26. `q`-cancellation does not reach through yt-dlp

Invariant #10's graceful `q\n` works for a direct ffmpeg child. yt-dlp does **not** forward stdin
to the ffmpeg it spawns: a section download was still running 30 s after `q`. The process tree is
five deep across two shims, and killing only direct children left **four orphans holding a 281 MB
file**.

Cancel by PowerShell tree-kill matched on the work directory — the one string every process in
the tree carries — expanded to all descendants and stopped leaf-first. Measured: **1.1 s, zero
survivors**, `.part` preserved.

## 27. MKV is right here for the opposite reason it is wrong for GoPro

Invariant #2 disqualifies Matroska for GoPro output because it cannot carry `gpmd`. There is no
telemetry in a YouTube download, and YouTube's top tiers are VP9/AV1 + Opus — so **MKV is the
correct default** and forcing MP4 is the mistake.

Note the warning is *not* "MP4 re-encodes": measured on ffmpeg 9.0.1, VP9+Opus remuxes to a
`vp09`/`Opus` MP4 losslessly in 14.5 s. The real cost is that Premiere, QuickTime and Windows
will not open the result.


## 28. YouTube now demands authentication from this machine

An anonymous request for a **public** video on the user's own channel is refused:

```
[youtube] s17lTL-4-nc: Downloading visionos player API JSON
ERROR: Sign in to confirm you're not a bot.
```

This is not permanent-looking and not video-specific: an anonymous 15-second section download of
the same video **succeeded** earlier the same day, and the refusal appeared later. So it is
rate/reputation-based on the egress IP.

Consequences:

- Preflight only hard-blocks on missing cookies when `availability != public`, so a **clean
  preflight can still fail at extraction**. The failure is loud and costs nothing (it happens
  before any bytes move), but it cannot be predicted from metadata.
- Combined with #25, the only reliable authentication route here is an exported `cookies.txt`.
- yt-dlp's own stderr loses non-ASCII on the way back (`you\ufffdre not a bot`), a different
  channel from #24 but the same class of loss.
