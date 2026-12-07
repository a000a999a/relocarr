FROM python:3.12-slim

# ffmpeg here is Debian's stock package -- compiled with NVENC support, which
# works out of the box for the common case: any reasonably modern NVIDIA
# driver (roughly >=610) paired with --gpus/nvidia-container-toolkit
# passthrough. It does NOT help an older/datacenter GPU stuck on a frozen
# driver branch that reports an older NVENC API version than this ffmpeg
# build expects (confirmed live, 2026-12-06, against a Tesla V100 on driver
# 580.196.07: "Driver does not support the required nvenc API version").
# That specific case needs a custom-compiled ffmpeg pinned to a matching
# nv-codec-headers tag -- see docs/av1-transcode.md for the recipe; it is
# deliberately NOT baked into this image, since it only helps a narrow case
# and would otherwise be dead weight (and an unredistributable-license
# surprise) for every other user.
RUN apt-get update \
    && apt-get install -y --no-install-recommends rsync gosu ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

VOLUME /config
EXPOSE 8686
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import httpx; httpx.get('http://localhost:8686/')" || exit 1

ENV RELOCARR_CONFIG_DIR=/config
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["uvicorn", "relocarr.main:app", "--host", "0.0.0.0", "--port", "8686", "--app-dir", "src"]
