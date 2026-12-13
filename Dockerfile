# Generic image for running the MCP server over streamable-http (remote deploy).
# Secrets (Yandex cookies, OAuth config) are injected at runtime via env vars —
# never baked into the image. See README "Remote deploy".
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app

ARG SERVER_LOGIN=0
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/lavka-browsers

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN set -eu; \
    set -- --extra server; \
    if [ "$SERVER_LOGIN" = 1 ]; then set -- "$@" --extra server-login; fi; \
    uv export --frozen --no-dev --no-emit-project "$@" --format requirements-txt -o /tmp/requirements.txt; \
    uv pip install --system --no-cache -r /tmp/requirements.txt; \
    rm -f /tmp/requirements.txt

RUN useradd --create-home --uid 10001 app
RUN if [ "$SERVER_LOGIN" = 1 ]; then \
        set -eu; \
        apt-get update; \
        apt-get install -y --no-install-recommends libatomic1 tigervnc-standalone-server fonts-dejavu-core; \
        python -m playwright install --with-deps firefox; \
        apt-get clean; \
        install -d -o app -g app -m 0700 /var/lib/lavka/session /run/lavka-viewer; \
    fi

COPY src ./src
RUN uv pip install --system --no-cache --no-deps .
USER app

# Defaults to stdio, so a bare `docker run -i` (and MCP introspection tools) get
# a working server. For a remote deploy, set
# YANDEX_LAVKA_MCP_TRANSPORT=streamable-http (+ OAuth env) — see README.
ENV YANDEX_LAVKA_MCP_HOST=0.0.0.0 \
    YANDEX_LAVKA_MCP_PORT=8000

EXPOSE 8000
CMD ["yandex-lavka-mcp"]
