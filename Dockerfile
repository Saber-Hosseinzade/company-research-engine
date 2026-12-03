# The API (app.api) for local Compose and AgentCore Runtime (ARM64, port 8080: AgentCore's contract).
# Ingest, embed and fetch run from the dev container; edgartools is not in the image (spec R2).
# Images pinned by tag and digest, so every build and deploy uses the same image. Dependabot proposes
# python base updates (.github/dependabot.yml, docker); uv is bumped by hand with the dev container toolchain.
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# Dependencies first (cached layer), then the app itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-default-groups --no-install-project
COPY src ./src
# Readable by the non-root user whatever the build machine's file modes (a 600 file broke a deploy, 2026-12-03).
RUN chmod -R a+rX /app/src && uv sync --frozen --no-default-groups

RUN useradd --system --uid 10001 app
USER app

EXPOSE 8080
# No access log: page URLs carry excerpt text (spec R17).
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
