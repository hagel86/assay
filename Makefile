# The unit suite in a Linux container, as CI runs it (tools/test-linux.Dockerfile): for before
# a push from a system that is not Linux. Needs docker, and a checkout rather than a git
# worktree: the tests that run git in the repository read its .git directory, which a worktree
# has as a file naming one outside it. The checkout is mounted read-only; the image is built
# once and kept; uv's cache is kept in a volume of its own.
.PHONY: test-linux
test-linux:
	docker build --quiet --tag assay-test-linux --file tools/test-linux.Dockerfile tools
	docker run --rm --volume "$(CURDIR):/work:ro" --volume assay-uv-cache:/cache assay-test-linux
