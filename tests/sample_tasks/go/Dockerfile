# The Go sample task's image. The toolchain is pinned by digest, gotestsum (the
# JUnit XML reporter around `go test`) is pinned by version and checksum, and the
# project's one module dependency is baked into a cache outside /root and /work,
# world-readable. A grading container runs the tree at /work with --network none,
# no HOME, and the host's uid: every module the tests need must already be in the
# cache, and every writable path the tests use must be /tmp.
FROM golang@sha256:8bee1901f1e530bfb4a7850aa7a479d17ae3a18beb6e09064ed54cfd245b7191

ARG TARGETARCH

# gotestsum v1.13.0, from its release tarball for this architecture, verified
# against the sha256 its release published (checksums.txt, checked 2026-12-08),
# installed where any user can run it. Nothing is installed at test time.
RUN case "$TARGETARCH" in \
      amd64) digest='11ccddeaf708ef228889f9fe2f68291a75b27013ddfc3b18156e094f5f40e8ee' ;; \
      arm64) digest='7644a4c5cd1bb978d56245aeab25a586ac5ac62adebed20a399548867c13499d' ;; \
      *) echo "no gotestsum checksum pinned for TARGETARCH=$TARGETARCH" >&2; exit 1 ;; \
    esac \
    && wget -q -O /tmp/gotestsum.tar.gz \
      "https://github.com/gotestyourself/gotestsum/releases/download/v1.13.0/gotestsum_1.13.0_linux_${TARGETARCH}.tar.gz" \
    && echo "$digest  /tmp/gotestsum.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/gotestsum.tar.gz -C /tmp \
    && mv /tmp/gotestsum /usr/local/bin/gotestsum \
    && chmod 0755 /usr/local/bin/gotestsum \
    && rm -f /tmp/gotestsum.tar.gz /tmp/LICENSE

# The module cache: the project's go.mod and go.sum, one build that downloads every
# module and unzips it into the cache, then world-readable permissions, so a
# test-time compile under --network none may only read.
ENV GOMODCACHE=/opt/gomodcache
WORKDIR /opt/sample
COPY project/go.mod project/go.sum ./
RUN printf 'package main\n\nimport (\n\t"fmt"\n\n\t"github.com/google/go-cmp/cmp"\n)\n\nfunc main() { fmt.Println(cmp.Diff("x", "y")) }\n' > main.go \
    && go build -p 2 -o /dev/null . \
    && rm -f main.go \
    && chmod -R a+rX /opt/gomodcache
