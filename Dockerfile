# syntax=docker/dockerfile:1
# ts4k MCP server over streamable HTTP. Hardened defaults:
#   - non-root (uid 10001), runs with a read-only root filesystem
#   - no secrets in the image or in env: the Bearer token, GitHub PAT and
#     WhatsApp bridge token are read from mounted files via *_FILE variables
#   - binds 0.0.0.0 inside the container only, which makes ts4k-mcp refuse to
#     start without a token (fail closed); publish the port on host loopback
# See docs/deploy-plan.md.

FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TS4K_CONFIG_DIR=/config \
    HOME=/tmp
RUN useradd --system --uid 10001 --home-dir /nonexistent --no-create-home \
        --shell /usr/sbin/nologin ts4k \
 && install -d -o 10001 -g 10001 -m 0700 /config
# Wheels are bind-mounted from the build stage, so they never land in a layer.
RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --find-links /wheels ts4k
USER 10001:10001
VOLUME ["/config"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import sys,urllib.request as u; sys.exit(u.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status != 200)"]
ENTRYPOINT ["ts4k-mcp", "--transport", "http", "--port", "8000"]
CMD ["--host", "0.0.0.0"]
