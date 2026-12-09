# The TypeScript sample's task image: node pinned by its multi-arch index digest.
FROM node@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb

# The manifest and the lockfile the one install is pinned by, copied first. The
# lockfile is kept on one line: npm reads it the same, and a pretty-printed one
# would put thousands of generated lines into the sample's pull request.
COPY project/package.json project/package-lock.json /deps/

# Bake the dependencies at /node_modules -- the parent of /work, which module
# resolution reaches from any depth of the mounted tree -- and leave them
# world-readable: the grading container runs as the host uid:gid with --network
# none, and /work is overlaid by the run's tree. npm ci rewrites nothing; the
# build may use the network, the graded runs never do.
RUN cd /deps \
 && npm ci --ignore-scripts --no-audit --no-fund --maxsockets 2 \
 && mkdir /node_modules \
 && cp -a /deps/node_modules/. /node_modules/ \
 && chmod -R a+rX /node_modules \
 && rm -rf /deps
