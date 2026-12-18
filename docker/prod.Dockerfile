# Build-only sources do not remain in the runtime image.
FROM --platform=$BUILDPLATFORM emscripten/emsdk:7.0.5@sha256:b65cf3fb6a6737d45401458342164e1e5a1f20b5917bc4dc6c445bae6a0f10c1 AS voice
WORKDIR /voice
COPY docker/voice/build.sh .
RUN sh build.sh
COPY docker/voice/voice.cpp docker/voice/link.sh ./
RUN sh link.sh

FROM valkey/valkey:9.2.0-trixie@sha256:1c2b25b09f354c66fe994733acdf12fcfd4bdf6f3bd92b88a93a70378d884056 AS valkey_source
FROM ghcr.io/astral-sh/uv:0.13.9-trixie-slim@sha256:9b7790faef7a3f2b9ba8f2f7c48b959c1359fe2bd51c44804b6ca61766fbacdf AS python_builder
ENV UV_PROJECT_ENVIRONMENT="/venv"
WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv python install && uv sync --locked --no-install-project --no-dev --group container --compile-bytecode

FROM debian:13.7-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
ENV PYTHONUNBUFFERED=1
ENV VALKEY_URL="redis://127.0.0.1:6379/0"
ENV DB_PATH="/app_data/data.db"
ENV PATH="/venv/bin:$PATH"
WORKDIR /app

COPY --from=python_builder /root/.local/share/uv/python /root/.local/share/uv/python
COPY --from=python_builder /venv /venv

# Bootstrap Debian HTTPS with the locked certifi bundle before installing system CAs.
# Valkey requires libsystemd and OpenSSL; certificates enable outbound TLS.
# The application does not mount filesystems; do not grant mount helpers setuid privilege.
RUN ca_bundle="$(/venv/bin/python -m certifi)" \
    && test -s "$ca_bundle" \
    && sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources \
    && grep -q '^URIs: https://deb.debian.org/' /etc/apt/sources.list.d/debian.sources \
    && ! grep -q '^URIs:.*http://' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=0 -o "Acquire::https::CAInfo=$ca_bundle" -o APT::Update::Error-Mode=any update \
    && apt-get -o Acquire::Retries=0 -o "Acquire::https::CAInfo=$ca_bundle" upgrade -y \
    && apt-get -o Acquire::Retries=0 -o "Acquire::https::CAInfo=$ca_bundle" install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        libsystemd0 \
    && rm -rf /var/lib/apt/lists/* \
    && chmod u-s /usr/bin/mount /usr/bin/umount

COPY --from=valkey_source /usr/local/bin/valkey-server /usr/local/bin/
COPY --from=valkey_source /usr/local/bin/valkey-cli /usr/local/bin/

RUN mkdir -p /app_data/valkey && \
    mkdir -p /var/log/supervisor

COPY --from=voice /out /opt/voice
COPY static ./static
RUN find static -type f \( -name '*.js' -o -name '*.css' -o -name '*.svg' \) -exec sha256sum {} + > static-assets.sha256 \
    && find static -type f \( -name '*.js' -o -name '*.css' -o -name '*.svg' \) -exec gzip -9nk {} \;
COPY src ./src
COPY migrations ./migrations
COPY alembic.ini .
COPY docker/supervisord.conf /etc/supervisor/conf.d/supervisord.conf

COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8000
VOLUME ["/app_data"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
  CMD ["/venv/bin/python", "-c", "import http.client; c = http.client.HTTPConnection('127.0.0.1', 8000, timeout=5); c.request('GET', '/api/live'); raise SystemExit(c.getresponse().status >= 400)"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["/venv/bin/supervisord", "-c", "/etc/supervisor/conf.d/supervisord.conf"]
