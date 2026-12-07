# AV1 transcode: GPU passthrough and the custom-ffmpeg fallback

See the README's "AV1 transcode" section and PLAN.md §19 for what this feature does and its full
list of known constraints. This document covers two things: wiring GPU passthrough into Docker,
and the fallback recipe for a GPU whose driver is too old for the ffmpeg already in the image.

## 1. GPU passthrough

Not part of the base `docker-compose.yml` — it would break `docker compose up` on any machine
without an NVIDIA GPU and the `nvidia-container-toolkit` installed, which is most users. Add it
yourself via `docker-compose.override.yml` (gitignored, same file this project already uses for
other host-specific overrides):

```yaml
services:
  relocarr:
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
    environment:
      - NVIDIA_DRIVER_CAPABILITIES=compute,video,utility
```

Requires [`nvidia-container-toolkit`](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
installed on the host and the `nvidia` runtime registered with Docker (`docker info | grep -i
runtime` should list it). Pick a specific GPU on a multi-GPU host with the standard
`NVIDIA_VISIBLE_DEVICES` environment variable — relocarr doesn't invent its own setting for this,
so it composes with however you already manage multi-GPU Docker hosts.

## 2. Is the bundled ffmpeg good enough?

The image's stock Debian `ffmpeg` has NVENC compiled in and works for the common case — roughly
any driver ≥610. Check inside the running container:

```sh
docker exec relocarr ffmpeg -hide_banner -nostdin -y -f lavfi -i color=c=black:s=64x64:d=0.1 \
  -c:v hevc_nvenc -f null -
```

If that succeeds, you're done — nothing further to configure. If it fails with something like:

```
Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0
The minimum required Nvidia driver for nvenc is 610.00 or newer
```

your driver is reporting an older NVENC API version than this ffmpeg build expects — confirmed
live, 2026-12-06, against a Tesla V100 on driver 580.196.07 (a legacy datacenter GPU stuck on a
frozen driver branch that predates NVIDIA's GSP firmware, so it can never use the `nvidia-open`
kernel modules either — see the note at the end of this doc). The fix is a custom-compiled
ffmpeg, built against an older `nv-codec-headers` tag matching what your driver actually reports.

## 3. Building a matching custom ffmpeg

The error message tells you the exact two numbers you need: `Found: X.Y` is your driver's real
NVENC API version. Pick an [`nv-codec-headers`](https://github.com/FFmpeg/nv-codec-headers) tag
at or below that version (check `git ls-remote --tags` against the repo; tag names directly
encode the SDK version, e.g. `n13.0.19.1` is API 13.0). For `Found: 13.0`, use `n13.0.19.1`.

```sh
mkdir -p ~/build && cd ~/build
git clone --depth 1 --branch <nv-codec-headers tag matching your driver> \
  https://github.com/FFmpeg/nv-codec-headers.git
cd nv-codec-headers && make PREFIX="$HOME/build/nvenc-prefix" install

cd ~/build
git clone --depth 1 --branch <ffmpeg release tag, e.g. matching your distro's ffmpeg version> \
  https://github.com/FFmpeg/FFmpeg.git
cd FFmpeg
export PKG_CONFIG_PATH="$HOME/build/nvenc-prefix/lib/pkgconfig:$PKG_CONFIG_PATH"
./configure \
  --prefix="$HOME/build/ffmpeg-nvenc" \
  --extra-cflags="-I$HOME/build/nvenc-prefix/include" \
  --extra-ldflags="-L$HOME/build/nvenc-prefix/lib" \
  --enable-gpl --enable-version3 --enable-nonfree \
  --enable-nvenc --enable-nvdec --enable-libdav1d \
  --disable-x86asm \
  --disable-doc --disable-htmlpages --disable-manpages --disable-podpages --disable-txtpages
make -j"$(nproc)"
```

`--disable-x86asm` is only needed if `nasm`/`yasm` aren't installed — drop it (and install nasm)
for a faster CPU-side build; it doesn't affect NVENC itself. `--enable-nonfree` means the
resulting binary is **not redistributable** under ffmpeg's own licensing — keep it local, never
push an image containing it to a public registry.

Point relocarr at it: mount the compiled binary into the container (e.g.
`~/build/FFmpeg/ffmpeg:/usr/local/bin/ffmpeg:ro` as an extra volume in your
`docker-compose.override.yml`) so it's found ahead of the stock `/usr/bin/ffmpeg` on `PATH`. This
is a deployment-specific workaround, not something this project's own Dockerfile builds for you —
see PLAN.md §19's known-constraints list for why.

## Why not just switch to a newer/open-source NVIDIA driver instead?

For a GPU this old, the open-source `nvidia-open` kernel modules categorically don't apply,
regardless of version — they depend on GPU System Processor (GSP) firmware, first introduced
with Turing. A pre-Turing GPU (Maxwell/Pascal/Volta) can only ever use the proprietary driver,
and the proprietary branch available for it may itself be capped below the ≥610 this ffmpeg
build's NVENC headers require. Confirm what's actually possible for your specific card before
assuming a driver upgrade is the fix.
