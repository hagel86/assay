# The unit suite in a Linux container, as CI runs it on ubuntu-latest: `make test-linux`.
#
# Only Python, uv and git, which the tests call. The suite runs as a user that is not root,
# from the repository mounted read-only at /work, and the environment it needs is made outside
# it, at /venv, so nothing of the checkout's own is touched.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Over https: Debian's lists are served so as well as over http, and a proxy on the way may
# take http for something else.
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 tester \
    && mkdir /venv /cache \
    && chown tester /venv /cache

# Root writes through a directory another user could not write, and a test counts on that it
# cannot. The checkout's owner is another user again, which git takes for dubious ownership
# unless told whose it is.
USER tester
ENV UV_PROJECT_ENVIRONMENT=/venv \
    UV_CACHE_DIR=/cache \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1 \
    GIT_CONFIG_COUNT=1 \
    GIT_CONFIG_KEY_0=safe.directory \
    GIT_CONFIG_VALUE_0=*

WORKDIR /work
CMD ["sh", "-c", "uv sync --all-groups --frozen --quiet && uv run --no-sync pytest -q -p no:cacheprovider"]
