# OpenShell: what the spike has shown

The ten assumptions the OpenShell backend (EV19 to EV21) rests on, each checked against a real
OpenShell by `tests/test_openshell_spike.py`. This is the document EV18 is named for. What the
OpenShell documentation says, and what it leaves unsaid, is in `docs/SPEC.md` section 13.

**Status.** Written on 4 Dec 2026 from the documentation only. **Nothing in here has been
run**, on any host. Every row in section 4 says so.

## 1. The gate

EV19 does not start until section 4 says `pass`, for items 1, 2, 3, 4, 5 and 9, **from a run on
the Linux mini PC**. A skipped test is not a pass. If one of the six comes out `fail` or
`not supported`, EV19 to EV21 are re-planned in a docs PR before any backend code is written.
The other four items are recorded, and their results shape the tests of EV19 to EV21.

## 2. Running it

On the mini PC, on a checkout that has the test:

1. Install OpenShell, which brings its CLI, its prover and a local gateway:
   `curl -LsSf https://raw.githubusercontent.com/ai-openshell/openshell/main/install.sh | sh`.
   `openshell status` has to say `Connected`. The documentation gives no command that prints
   the version, so pin one with `OPENSHELL_VERSION=<release tag>` on that line, and write that
   tag under "Run on".
2. Name a real task image, pinned: `export ASSAY_TEST_OPENSHELL_IMAGE=<name>@sha256:<digest>`.
   It has to be an image the Docker behind the gateway knows.
3. `pytest -m openshell -rA tests/test_openshell_spike.py`
4. Each item prints lines that start `item N:`. Copy them into its row in section 4, set the
   result, and fill in "Run on".

Without OpenShell the items skip, each saying which of the three it lacked. The one test in the
file that needs no OpenShell, of the filter files copied out of a sandbox are unpacked with,
runs in CI like any other. Nothing else in the file runs there.

Two settings are optional, one for each case a run may show:

- **HTTPS for item 2.** The gateway trusts no certificate of the test's making, so the echo is
  reached over HTTPS only if the gateway is told to trust one. Make a certificate for
  `host.openshell.internal` (`openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out
  cert.pem -days 2 -subj "/CN=host.openshell.internal" -addext
  "subjectAltName=DNS:host.openshell.internal"`), point `additional_ca_bundle` under
  `[openshell.supervisor.network]` in `~/.config/openshell/gateway.toml` at a copy of
  `cert.pem` on its own, certificate only, and restart the gateway. Then
  `export ASSAY_TEST_OPENSHELL_ECHO_TLS=<the directory holding cert.pem and key.pem>`. The
  gateway now trusts that CA for every destination of every sandbox it runs, so take the line
  out again afterwards. Without this item 2 still runs, and says whether HTTPS carried the value
  or only HTTP did.
- **`ASSAY_TEST_OPENSHELL_INCLUDE_WORKDIR=1`** makes the sandbox's own working directory
  writable as well. Set it only if item 1 will not start without it. The result is then not the
  strict policy the spec names, and the row has to say so.

Item 9 needs the policy advisor off, as it is by default. With it on, the item fails, saying so:
an agent in the sandbox could then propose rules, and would be given a guide and an API to do
it with.

## 3. What the run does on the host

So that nothing in it comes as a surprise:

- It makes sandboxes named `assay-spike-…`, and deletes each when its item ends. It also deletes
  any sandbox still named that way from an earlier run.
- It makes a provider and a profile named `assay-spike-echo`. The provider holds a value the test
  made up, which is good for nothing. Both are deleted at the end of item 2.
- Item 2 starts up to three echo servers on the mini PC, on every interface, for as long as that
  item takes. They answer any request with the same body and keep the headers they were shown.
  The item runs twice when it has to. The backend, as the spec has it, mints its own placeholder
  and passes it in with `--env`. The item tries that first. If no echo the credential is bound to
  is shown the real value that way, it runs once more leaving the variable to OpenShell.
  Whichever way worked is the one EV19 uses, and the row says which.
- Item 7 starts 1, 2, 4 and 8 sandboxes at once, and stops at the first count that fails.
- Item 8 gives one sandbox `--cpu 1 --memory 128Mi`, and has a command in it try to hold
  256 MiB.
- Item 9 runs `policy update` and then `policy set` from the host, on its own sandbox, to find
  out whether anything refuses them. Nothing else on the gateway is changed.

## 4. Results

Run on: (host) · OpenShell (version) · kernel · Docker

| # | Assumption | Result | What was found |
|---|---|---|---|
| 1 | A sandbox made from a real task image starts under the strict policy | not yet run | Landlock ABI: · user: · HOME: · `/work` in the image: · |
| 2 | The credential is a placeholder inside the sandbox, and the real value reaches only its endpoint | not yet run | |
| 3 | A connection to a host the policy does not name is denied, and the denial is logged | not yet run | |
| 4 | Two sandboxes at once cannot reach each other or see each other's files | not yet run | |
| 5 | An upload at create appears; what `exec` writes comes back byte for byte, after a timeout too | not yet run | `sandbox download`: · tar stream: |
| 6 | `exec` honors stdin (and its 4 MiB limit), a timeout, a working directory, environment overrides and the exit code; a timed-out command leaves nothing running | not yet run | |
| 7 | 1, 2, 4 and 8 sandboxes at once: the most that worked, and how it failed beyond | not yet run | most at once: · |
| 8 | Resource limits (CPU, memory, pids) per sandbox: whether they are enforced | not yet run | CPU: · memory: · pids: |
| 9 | Nothing in the configuration lets a denied request be approved during a run | not yet run | advisor: · settings: · `policy update`: · `policy set`: · global policy: |
| 10 | The standalone `openshell-prover` check passes a generated policy and fails a widened one | not yet run | |

A result is one of `pass`, `fail`, `not supported`. What each test takes for granted, beyond
what the documentation states, goes into its row the first time a run disagrees with it.
