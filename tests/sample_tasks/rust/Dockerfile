# The sample's task image: Rust 1.86 on Debian bookworm-slim, pinned by the digest of its
# multi-arch index (linux/amd64 and linux/arm64 both published). cargo-nextest arrives
# prebuilt and verified by sha256 per TARGETARCH, never compiled with cargo install.
# The project and the task's tests are never baked in: the grader mounts them at /work.
FROM rust@sha256:57d415bbd61ce11e2d5f73de068103c7bd9f3188dc132c97cef4a8f62989e944

ARG TARGETARCH

# The certificates curl verifies the nextest download with, fetched over https: the
# recipe's apt sources are rewritten to https before apt runs, because the plain-http
# ones answer 400 to some proxies. Nothing else is installed, and the lists are dropped
# so the layer carries only what the image uses.
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# cargo-nextest 0.9.152, prebuilt for the image's architecture and its glibc
# (-gnu on -slim bookworm), verified against the release's published sha256, installed
# into /usr/local/bin where PATH already finds it.
RUN case "$TARGETARCH" in \
        amd64) \
            url="https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-0.9.152/cargo-nextest-0.9.152-x86_64-unknown-linux-gnu.tar.gz"; \
            sha256="d039b43c3e0958441b6ad0a39c8884d018b3d2e8fb9928f209074b1100b5e17a";; \
        arm64) \
            url="https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-0.9.152/cargo-nextest-0.9.152-aarch64-unknown-linux-gnu.tar.gz"; \
            sha256="ca1f81a5b86533eb45ab97e0064aa88e925e53aab9a698ca6331a7cad1f85f07";; \
        *) echo "unsupported TARGETARCH: $TARGETARCH" >&2; exit 1;; \
    esac \
    && curl -fsSL "$url" -o /tmp/cargo-nextest.tar.gz \
    && echo "$sha256  /tmp/cargo-nextest.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/cargo-nextest.tar.gz -C /usr/local/bin \
    && chmod 0755 /usr/local/bin/cargo-nextest \
    && rm -f /tmp/cargo-nextest.tar.gz \
    && cargo-nextest --version

# Cargo's home outside /root: the grading container runs as the host's uid, which cannot
# read /root, and cargo takes its package lock in CARGO_HOME, so the directory must be
# writable by anyone.
RUN mkdir -p /opt/cargo && chmod -R a+rwX /opt/cargo
