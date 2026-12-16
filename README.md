# relocarr
Connects Radarr, Sonarr, Transmission, Plex.
Radarr & Sonarr hand over the torrent file to Transmission.
Transmission performs the download.
Radarr / Sonarr perform the renaming. 

Relocarr End to End
1: controlls the transfer to NAS (i.e. Plex) - for movies flat folder structure and series following the series, episode folder structure
2: Cleans up finished downloads from Transmission (deletes finished torrent entries)
3: it can re-downloads a smaller version if you like to improve space on your disk
4: it can delete duplicates from your NAS

See [PLAN.md](PLAN.md) for the full design and the rationale behind it.

relocarr only moves, renames, and cleans up files that your own Radarr/Sonarr setup has already imported -- it contains no media, trackers, or sources of its own, and is meant for content you already have the rights to.


**Status: v1.12.1 — stable, running real production traffic since v0.1.0.** Every core piece
(webhook receiver, job state machine, removal gate, download-client watcher, scheduler, Preflight
page, Docker image) plus the Redownload, Queue, and Library-page tooling built since the initial
release (PLAN.md §19) is implemented, tested, and has handled real imports end to end — see
PLAN.md's "v0.1 implementation status" under §15 and the features added since under §19.

## Screenshots

| Log | App Config |
|---|---|
| ![Transfer log](docs/screenshots/log.png) | ![App configuration](docs/screenshots/app-config.png) |

| Download Clients | System |
|---|---|
| ![Download clients](docs/screenshots/download-clients.png) | ![System status](docs/screenshots/system.png) |

## Install

Requires Docker + the Docker Compose plugin.

```bash
mkdir relocarr && cd relocarr
curl -O https://raw.githubusercontent.com/a000a999a/relocarr/main/install.sh
chmod +x install.sh
./install.sh
```

No `git clone` needed for a normal install -- the script fetches the one file it actually needs
(`docker-compose.yml`) straight from GitHub if it's not already there, so the directory you end up
with is just `docker-compose.yml` + `.env` + `config/`, not a copy of the whole source tree.

The script asks a few questions (your downloads/staging root, your media/target root, optionally
the Docker network your Radarr/Sonarr/Transmission containers are already on, and whether to pass
an NVIDIA GPU through for GPU recode), writes them to `.env`, then pulls the published image
(`ghcr.io/a000a999a/relocarr`, pinned to the latest release) and starts the container --
no local build, no build toolchain needed.

- **Re-run it any time** — with no flags it reuses your existing `.env`, pulls the image again,
  and restarts the container without touching your configured apps or job history.
- `./install.sh --reconfigure` — change the paths, network, port, etc. (backs up the old `.env`
  first).
- `./install.sh --reset-db` — wipe all configured apps/jobs and start over from an empty database
  (backs up the old one first). Useful for a true "configure from scratch."
- `./install.sh --build` — build the image from this checkout's own source instead of pulling it.
  For development only; needs the full repo (`git clone` first), not just `docker-compose.yml` +
  `.env`.

The two root paths **must be the same path your *arr apps themselves use** — relocarr has to see
each file at the exact path the *arr reports it at in the webhook payload. See `.env.example`
for the full list of settings.

## Configure

1. Open the web UI (the install script prints the URL, default `http://<this host>:8686/`) and
   add a Radarr or Sonarr instance through the setup wizard (Add App).
2. On its App Detail page, set the target folder, layout, and a Transmission download client.
3. Check its Preflight page — it audits the *arr's own settings for the things that would let
   two automations fight over the same files (see PLAN.md §10).
4. Add the Webhook connection it shows you to the *arr (Connect → Webhook).
5. Leave **dry run** on (Settings — it's on by default) and watch the logs for what it *would*
   do on a real import before turning it off.

See the in-app **Setup Guide** page for the full Radarr/Sonarr/Transmission checklist.

## Using it

### Jobs

One row per imported file, moving through: `IMPORTED` → `COPYING` → `VERIFIED` → `PUBLISHED` →
`RECONCILED` → `DONE` (see PLAN.md §5 for what each step actually does). A job stuck on a
transient failure retries itself with backoff; one that needs a human shows `NEEDS_ATTENTION`
with **Retry**, **Skip**, or **Abort & Delete**.

Three maintenance tools live on this page, each a safety net for something the automatic
pipeline can miss:

- **Find completed torrents still in Transmission** — a `DONE` job's torrent is normally removed
  automatically once every file sharing that download is reconciled (the removal gate, PLAN.md
  §5), but a stuck sibling or a missing download client can leave it sitting there. Lists every
  torrent that's both finished and backed by a `DONE` job, and mass-deletes the checked ones
  (through Transmission's own API, so it's stopped cleanly first).
- **Find transferred movies on source** — same idea, but for the file itself rather than the
  torrent entry: any `DONE` job whose source file is still physically sitting in staging. Still
  seeding in Transmission → removed through Transmission; otherwise deleted straight off disk.
- **Find & trigger missed transfers to target folder (i.e. your Plex library)** — the whole
  pipeline starts from Radarr's "Download" webhook;
  if that webhook never arrives (confirmed live, 2026-10-25 — a missed delivery during a relocarr
  restart left real imports sitting in staging with no job at all, never copied anywhere) nothing
  else would ever notice. Scans Radarr's own movie list directly for a file with no matching job
  and creates one — from there it's picked up by the normal pipeline like any other import.

### GPU recode (optional, NVIDIA GPU only)

Needs **both** an NVIDIA GPU passed through to the container (`./install.sh`'s GPU prompt, or
`ENABLE_GPU=true` in `.env` + `./install.sh --reconfigure`) **and** the Settings → General "Enable
GPU recode" flag turned on in the UI -- neither alone is enough, and neither is required for
anything else in relocarr. A host with no GPU at all needs no special configuration; GPU
passthrough is entirely opt-in infrastructure, not something every install carries. Nothing is
transcoded automatically --
enabling it adds an "AV1-coded (GPU recode candidates)" filter to the Library page, right next to
the size-based filters, and a "Recode checked files below (GPU)" action on its file table,
alongside Redownload. Check the files you want, submit, and each one is queued and re-encoded to
HEVC via NVIDIA NVENC. The AV1 filter is a shortcut for the original motivating case -- your
playback device can decode HEVC but not AV1 -- but Recode itself isn't limited to AV1 sources:
check any other non-HEVC file from the regular size filters (e.g. an old H.264 rip) and it's
recoded the same way, useful as a GPU-based alternative to Redownload for shrinking a file
without re-downloading it (handy when no smaller release exists to redownload in the first
place). AV1 sources are sized against a bitrate budget so the result never exceeds the original
file's size (a hard, non-configurable check), and **replace the original file in place** once
verified; any other non-HEVC source is sized instead with a constant-quality (CQ) encode,
configurable via Settings → General's "Recode quality," and **written to a new `.mkv` file next
to the untouched original** instead of replacing it -- so you can compare the two yourself before
deciding, then use "Review & delete duplicates" (same filename stem, different extension, so it's
picked up as a pair) to remove whichever one you don't want. Either way, any failure -- no usable
GPU encoder found, the encode itself failing, or a verification mismatch -- leaves the original
file untouched and is reported as failed on the Queue page, never silently dropped.

Jobs show up on the **Queue page** (`/jobs`) alongside Radarr/Sonarr's own pipeline, tagged `GPU`
in the App column rather than the owning Radarr/Sonarr instance's name -- GPU recode is its own
on-demand action, not something either `*arr` app does. Under the hood, the source is staged onto
local disk first (reusing the same rsync/`bwlimit_mbps` throttle the import pipeline uses), encoded
there, then staged back -- the GPU encode itself never reads or writes the NAS directly, so it
can't tie up bandwidth a concurrent stream from the same NAS depends on. The staging folder itself
defaults to `{config dir}/recode-staging` (the same local disk `./config` is mounted from) and can
be pointed at a different local disk instead via Settings → General's "GPU recode staging folder"
-- that path must still be reachable inside the container (mount it as a volume) and on local
disk, not the NAS, or staging loses its whole point.

**Known constraints:** NVIDIA GPU with NVENC HEVC support only (no AMD/Intel/CPU-only encode);
HEVC is the only supported target codec (any other codec is an eligible source); encoder settings
aren't otherwise user-configurable, only the feature flag, AV1's safety margin, non-AV1's CQ value,
and the staging folder are. A reasonably modern driver (roughly ≥610) works with the ffmpeg already bundled in the
image; an older/datacenter GPU on a frozen driver branch may need a custom-compiled ffmpeg instead
— see [`docs/av1-transcode.md`](docs/av1-transcode.md). Full rationale and the complete
constraints list: PLAN.md §19.

### Log

Transfer history, a free-space projection, and a size summary of the movie library actually on
disk (not just relocarr's own job history, which only covers files it personally moved). Clicking
a size bucket lists every file in that range with its poster (from Plex, when configured — see
below), the date it landed (so you can tell a recent redownload from an old file at a glance),
and a **Redownload** action — per file or in bulk — that only ever grabs a release genuinely
smaller than the current one at the same quality (ranked by seeders, then resolution; see
`arr/radarr.py`'s `find_smaller_release`). Nothing downloads if nothing smaller turns up. Once a
smaller file lands, any older/larger file sharing the same title and year is removed
automatically.

### Plex integration

Optional — Settings → Plex, a base URL and an
[X-Plex-Token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).
Once connected, Plex's own metadata (not relocarr's own filename-based guesses) drives three
things:

- **Posters and deep links.** The Library page's size-bucket file list and the duplicate-review
  page both show each file's real poster, pulled from Plex and proxied through relocarr's own
  server (so the Plex token never ends up in page source) — clicking it opens that movie's page
  in Plex Web. Without Plex configured, these slots show a "Plex integration needed" placeholder
  instead of silently falling back to a different poster source.
- **Real quality info.** Duplicate rows on `/log/duplicates` show the actual resolution/codec/
  bitrate Plex sees for each file, instead of relying on filename and size alone.
- **Duplicate grouping.** `/log/duplicates` groups by Plex's own `duplicate=1` library filter —
  the same source its own "Duplicates" view uses — rather than a (title, year) filename regex,
  which catches cases like two different naming conventions for the same release that a regex
  can miss or get wrong.

A background check (10-minute interval, same cadence as the library scan) keeps this cached —
never a live Plex call inside a page request — so a slow or unreachable Plex server can't hang
any page, only leave the cached data stale until the next cycle.

## Security

**The web UI has no login yet** (planned — see PLAN.md's Settings section). Anyone who can reach
port 8686 can see your Radarr/Sonarr API keys and Transmission credentials, change where files
are moved, and trigger Redownloads. So:

- Keep it on your LAN only. **Never forward port 8686 on your router** or expose it to the
  internet. If you need remote access, put it behind a VPN or a reverse proxy that adds its own
  authentication.

Forms in the UI are protected against cross-site request forgery: a state-changing request
whose `Origin`/`Referer` is another site is rejected, so a random web page you open can't
silently change relocarr's settings through your browser. The webhook endpoint is separately
authenticated by its per-app `X-Relocarr-Token` header.

## Development

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pytest
RELOCARR_CONFIG_DIR=./config uvicorn relocarr.main:app --reload --port 8686 --app-dir src
```

## License

MIT
