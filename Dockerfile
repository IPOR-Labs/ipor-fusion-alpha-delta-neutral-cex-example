# Images pinned by digest, so a rebuild gets the bytes the code was tested
# with.  python:3.12-slim is Python 3.12.16 as of 2026-11-04.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

COPY --from=ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/usr/local \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so the layer is reused while uv.lock is unchanged.
# `package = false` in pyproject: the lock holds third-party packages only,
# the modules themselves are plain files copied below.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# The modules only: no tests, and never .env (README "Secrets" on why a
# key file must not reach an image; .dockerignore guards it as well).
COPY *.py ./

# Tags every log line (config.py: GIT_SHA). Set by the CI build; empty in
# a local build, which the logger then leaves out.
ARG GIT_SHA=""
ENV GIT_SHA=${GIT_SHA}

# Non-root runtime user. A numeric USER lets an orchestrator verify a
# non-root policy without an override.
RUN groupadd --gid 65532 app \
    && useradd --uid 65532 --gid 65532 --create-home --home-dir /home/app \
       --shell /usr/sbin/nologin app
ENV HOME=/home/app
USER 65532:65532

# One image, three processes: each container picks its role as an argument
# (--role=alpha | proposer | confirmer, see main.py).
ENTRYPOINT ["python", "main.py"]
