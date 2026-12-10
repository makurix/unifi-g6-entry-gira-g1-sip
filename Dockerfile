# syntax=docker/dockerfile:1.7
# -------------------------------------------------------------------
# UniFi G6 Entry -> Gira G1 SIP video bridge
# Stage 1 builds baresip/libre from source, stage 2 is the slim runtime.
# Target: Raspberry Pi 4/5 (linux/arm64), also works on amd64.
# -------------------------------------------------------------------
ARG DEBIAN_RELEASE=trixie

FROM debian:${DEBIAN_RELEASE}-slim AS build
ARG BARESIP_VERSION=v4.13.0
ARG RE_VERSION=v4.13.0
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
 && apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git pkg-config ca-certificates \
        libavcodec-dev libavformat-dev libavutil-dev libswscale-dev \
        libavfilter-dev libavdevice-dev \
        libasound2-dev libv4l-dev libssl-dev zlib1g-dev
WORKDIR /src
RUN git clone --depth 1 --branch "${RE_VERSION}" https://github.com/baresip/re.git \
 && cmake -S re -B re/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr/local \
 && cmake --build re/build -j"$(nproc)" \
 && cmake --install re/build \
 && DESTDIR=/out cmake --install re/build
RUN git clone --depth 1 --branch "${BARESIP_VERSION}" https://github.com/baresip/baresip.git \
 && cmake -S baresip -B baresip/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr/local \
        -DMODULES="account;menu;alsa;v4l2;avcodec;ctrl_tcp;g711" \
 && cmake --build baresip/build -j"$(nproc)" \
 && DESTDIR=/out cmake --install baresip/build \
 # fail the build if a module was silently skipped (avcodec needs avfilter+avdevice)
 && for m in account menu alsa v4l2 avcodec ctrl_tcp g711; do \
        test -f /out/usr/local/lib/baresip/modules/$m.so || { echo "missing baresip module: $m"; exit 1; }; \
    done \
 && rm -rf /out/usr/local/include /out/usr/local/lib/pkgconfig /out/usr/local/lib/cmake \
           /out/usr/local/lib/*.a /out/usr/local/share/applications

FROM debian:${DEBIAN_RELEASE}-slim
ENV DEBIAN_FRONTEND=noninteractive \
    APP_DIR=/app \
    PY=/app/venv/bin/python \
    WEB_PORT=5000 \
    GIRA_CONFIG_FILE=/data/config.env \
    GIRA_LOG_DIR=/run/gira/logs \
    GIRA_FEED_FILE=/run/gira/feed.stats \
    GIRA_SUPERVISOR_SOCK=/run/supervisor/supervisor.sock \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
 && apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg supervisor python3 python3-venv procps curl ca-certificates tzdata \
        libssl3t64 zlib1g libasound2t64 alsa-utils \
 && useradd --system --home-dir /data --shell /usr/sbin/nologin bridge
COPY --from=build /out/usr/local/ /usr/local/
RUN ldconfig \
 && if ldd /usr/local/bin/baresip /usr/local/lib/baresip/modules/*.so | grep -q "not found"; then \
        ldd /usr/local/bin/baresip /usr/local/lib/baresip/modules/*.so | grep "not found"; exit 1; fi \
 && baresip -h 2>&1 | head -1

WORKDIR /app
COPY app/requirements.txt /app/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m venv /app/venv \
 && /app/venv/bin/pip install -r /app/requirements.txt
COPY app/ /app/
COPY scripts/ /app/scripts/
COPY docker/supervisord.conf /etc/supervisor/gira.conf
COPY docker/asound.conf /etc/asound.conf
COPY docker/entrypoint.sh /entrypoint.sh
# Never rely on the file modes of the build context: files copied to the Pi with
# scp/Finder are often 600/700, and the services run as the unprivileged user "bridge".
RUN find /app -path /app/venv -prune -o -exec chmod u=rwX,go=rX {} + \
 && chmod 755 /entrypoint.sh /app/scripts/*.sh \
 && chmod 644 /etc/supervisor/gira.conf /etc/asound.conf

VOLUME ["/data"]
EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${WEB_PORT}/health" || exit 1
STOPSIGNAL SIGTERM
ENTRYPOINT ["/entrypoint.sh"]
