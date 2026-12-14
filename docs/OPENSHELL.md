# OpenShell: what the spike has shown

The ten assumptions the OpenShell backend (EV19 to EV21) rests on, each checked against a real
OpenShell by `tests/test_openshell_spike.py`. This is the document EV18 is named for. What the
OpenShell documentation says, and what it leaves unsaid, is in `docs/SPEC.md` section 13.

**Status.** Run on 4 Dec 2026, on Sheldon's Mac. **It has not been run on the Linux mini PC.**
Section 4 says what was found, section 5 what EV19 to EV21 take from it, and section 6 what
the backend, now written, reads from this file and what is still open.

## 1. The gate

EV19 does not start until section 4 says `pass`, for items 1, 2, 3, 4, 5 and 9. A skipped test is
not a pass. If one of the six comes out `fail` or `not supported`, EV19 to EV21 are re-planned in
a docs PR before any backend code is written.

**Where the passes come from.** The gate was written for a run on the mini PC. The passes in
section 4 are from a run on the Mac, where OpenShell 0.1.11 was installed on 4 Dec 2026 and
Sheldon asked that evening for the spike to be run there and for EV19 to EV21 to go ahead on it.
The Mac is not a trial host (D8, spec 13): its Docker is OrbStack's, a daemon in a virtual
machine. The mini PC has still to run the spike, and its first run belongs in section 4 too.

## 2. Running it

On a checkout that has the test:

1. Install OpenShell, which brings its CLI, its prover and a local gateway. With Homebrew the
   gateway's config is `/opt/homebrew/var/openshell/gateway.toml` and it is restarted with
   `brew services restart openshell`. `openshell status` has to say `Connected`, and
   `openshell --version` says which (the documentation gives no version command; the CLI has one).
2. Name a task image, pinned: `export ASSAY_TEST_OPENSHELL_IMAGE=<name>@sha256:<digest>`. It has
   to be an image the Docker behind the gateway knows. Write under "Run on" what it is: the run
   below used the stock Python image, not one the collector built.
3. `pytest -m openshell -rA tests/test_openshell_spike.py`
4. Each item prints lines that start `item N:`. Copy them into its row in section 4, set the
   result, and fill in "Run on".

Without OpenShell the items skip, each saying which of the three it lacked. The one test in the
file that needs no OpenShell, of the filter files copied out of a sandbox are unpacked with,
runs in CI like any other. Nothing else in the file runs there.

For item 2 to reach its echo over HTTPS, the gateway has to trust the echo's certificate, since
it reads the traffic. Without that item 2 still runs, over HTTP only, and says so. To have it:

- Make a certificate for `host.openshell.internal`: `openssl req -x509 -newkey rsa:2048 -nodes
  -keyout key.pem -out cert.pem -days 2 -subj "/CN=host.openshell.internal" -addext
  "subjectAltName=DNS:host.openshell.internal"`.
- Add to the gateway's config, and restart the gateway:
  `additional_ca_bundle = "<a regular file holding cert.pem on its own>"` under
  `[openshell.supervisor.network]`.
- `export ASSAY_TEST_OPENSHELL_ECHO_TLS=<the directory holding cert.pem and key.pem>`.
- **Take the line out again afterwards.** Until it is, the gateway trusts that certificate for
  every destination of every sandbox it runs.

`ASSAY_TEST_OPENSHELL_INCLUDE_WORKDIR=1` makes the sandbox's own working directory writable as
well. Set it only if item 1 will not start without it. The result is then not the strict policy
the spec names, and the row has to say so.

Item 9 needs the policy advisor's approval to stay manual, as it is by default.

## 3. What the run does on the host

So that nothing in it comes as a surprise:

- It makes sandboxes named `aspk-…`, at most 19 characters, which is the most a gateway takes,
  and deletes each when its item ends. It also deletes any sandbox still named that way from an
  earlier run.
- It makes a provider and a profile named `assay-spike-echo`. The provider holds a value the test
  made up, which is good for nothing. Both are deleted at the end of item 2.
- Item 2 starts up to three echo servers on the host, on every interface, for as long as that
  item takes. They answer any request with the same body and keep the headers they were shown.
  The backend, as the spec has it, mints its own placeholder and passes it in with `--env`. The
  item tries that first. If no echo the credential is bound to is shown the real value that way,
  it runs once more leaving the variable to OpenShell. Whichever way worked is the one EV19
  uses, and the row says which.
- Item 4 starts a listener in one sandbox, for as long as the item takes.
- Item 5 makes one sandbox it knows a create will fail on, and deletes it.
- Item 7 starts 1, 2, 4 and 8 sandboxes at once, and stops at the first count that fails.
- Item 8 gives one sandbox `--cpu 1 --memory 128Mi`, and has a command in it try to hold
  256 MiB.
- Item 9 runs `policy update` and then `policy set` from the host, on its own sandbox, to find
  out whether anything refuses them. Nothing else on the gateway is changed.

## 4. Results

Run on: Sheldon's Mac, macOS 27.3.0 on Apple Silicon, 4 Dec 2026 · OpenShell 0.1.11 (Homebrew),
gateway and prover both · the sandboxes ran on OrbStack's Linux 7.2.12, aarch64, Docker 29.8.2 ·
image `python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`, the stock
Python 3.12 image, which is not a task image the collector built.

| # | Assumption | Result | What was found |
|---|---|---|---|
| 1 | A sandbox made from a real task image starts under the strict policy | pass | Landlock ABI 10 · user 1000:1000 · HOME `/sandbox`, and a command starts there · `/work` in the image: none, and `/` cannot be written, so no command and no upload can make it · `/tmp` and HOME writable, `/usr` and `/etc` not · `ls /` itself is refused: only the paths the policy lists can be read. |
| 2 | The credential is a placeholder inside the sandbox, and the real value reaches only its endpoint | pass | OpenShell replaces a placeholder passed with `--env` by one of its own (it starts `openshell:resolve:env:`, 66 characters). Inside, the variable is that, never the real value. The real value reached the bound echo over HTTP and, once the gateway trusted its certificate, over HTTPS, and nothing else: the same host on another port and another host both answered 403 `credential_endpoint_mismatch`, and a host in no policy was refused (`Permission denied`). It was in none of the sandbox's environment, files or logs. |
| 3 | A connection to a host the policy does not name is denied, and the denial is logged | pass | The sandbox cannot connect (`PermissionError`). In `openshell logs <sandbox> --source sandbox`: `[OCSF ] [ocsf] NET:OPEN [MED] DENIED /usr/local/bin/python3.12(80) -> example.com:443 [reason:transparent_tcp_policy_denied]`. A name in no policy is refused earlier, as `NET:REFUSE [MED] DENIED httpbin.org [reason:policy_dns_ineligible]`. |
| 4 | Two sandboxes at once cannot reach each other or see each other's files | pass | The second got through to the first's listener at none of six names and addresses: the gateway's own host, `host.docker.internal`, the first's name, the same under `.openshell.internal`, the Docker bridge, and the first's own address. Each sandbox is given its own address (`198.18.0.2` in both). Neither found a file of the other's, by a search of `/tmp`, HOME, `/sandbox` and `/work`; each first found the file it had written itself, in `/tmp` and in its HOME. (Run again 5 Dec 2026. Until then the search had walked from `/`, which cannot be listed there, and had found nothing at all.) |
| 5 | An upload at create appears; what `exec` writes comes back byte for byte, after a timeout too | pass | A directory uploaded lands under its own name at the destination (`<destination>/<directory>`); one tar uploaded and unpacked puts a tree's contents where they belong, byte for byte, modes kept, owned by the workload user. `sandbox download` works only under `/sandbox`, so a tree at any other path comes back as a tar stream over `exec`. What `exec` wrote came back byte for byte. After a timeout the command goes on writing (item 6); once what it left is killed, the tree comes back the same twice over. |
| 6 | `exec` honors stdin (and its 4 MiB limit), a timeout, a working directory, environment overrides and the exit code; a timed-out command leaves nothing running | pass, once the harness kills what is left | stdin arrives byte for byte, NULs and CR-LF too; one byte over 4 MiB is refused (exit 1). `--timeout 10` came back after 10.0 s with exit 124, **and the command and its child went on running**: `--timeout` ends the wait, not the command, and nothing reaps them. `--workdir`, `--env` and the exit code are honored. Every `exec` runs in a process group of its own, so the harness kills each process outside the sandbox's own groups, by pid: a kill by group is refused in a sandbox. After that none is left, and the sandbox answers on. |
| 7 | 1, 2, 4 and 8 sandboxes at once: the most that worked, and how it failed beyond | recorded | most at once: 8, all started (in 2.7 s) and all answered an exec; nothing beyond was tried · a sandbox is two containers, its workload and its supervisor. |
| 8 | Resource limits (CPU, memory, pids) per sandbox: whether they are enforced | recorded | CPU: `--cpu 1` enforced, two busy threads got 1.98 s of CPU in 2.01 s · memory: `--memory 128Mi` enforced, 256 MiB was killed (exit 137) · pids: no flag for it; the sandbox's cgroup says 2048, and 300 processes started at once without error. |
| 9 | Nothing in the configuration lets a denied request be approved during the run | pass | advisor: its API, asked from inside, answers 404 `feature_disabled`, and no guide is offered. Even so a proposal appeared in the inbox within 15 s, and nothing approved it: 15 s on the connection was still denied. settings: `agent_policy_proposals_enabled` and `proposal_approval_mode` unset, which is manual · `policy update` and `policy set` from the host: both accepted, and they take effect at once, so the backend must never issue them · global policy: none. |
| 10 | The standalone `openshell-prover` check passes a generated policy and fails a widened one | pass | The generated policy against its boundary: `within_boundary`, exit 0. One more host: `exceeds_boundary`, exit 1, with a counterexample. Any widened filesystem (`/etc` writable, a new path, a subpath of a writable one): `unsupported`, exit 3, `unresolved_filesystem_path`. A write path is contained only where the boundary has that same path writable. |

A result is one of `pass`, `fail`, `not supported`. The gate's six pass. Each pass that needed
something of the harness says so in its row.

## 5. What EV19 to EV21 take from it

Checked by hand on the same host, outside the spike's items, where the item alone did not say
enough:

- **The image has to carry `/work`, `/assay/in` and `/opt/harness`.** The Docker backend gets
  them from its mounts; a sandbox has no mounts, and the strict policy keeps `/` read-only. An
  image derived from the task image in one layer, which makes the three directories, was tried:
  a sandbox made from it starts under the strict policy and takes an upload into `/work`. The
  layer was built on the Docker the gateway uses, in under two seconds, and pinned by digest.
- **A path the policy lists as read-only cannot be uploaded into.** The upload runs inside the
  sandbox, under its policy (`/assay/in` and `/opt/harness` in `read_only`: `tar: … Cannot
  mkdir`). So on this backend the inputs and the bundle are writable by the agent, where the
  Docker backend mounts them read-only.
- **A writable `/opt/harness` voids the binding of the network policy to a binary.** The
  strict policy lets a connection to a credential's host through only from the executable it
  names, by the path the kernel runs: the harness's command, which for a harness kept under
  `/opt/harness` is in there. An executable at that path is admitted whoever owns it, and here
  the agent writes `/opt/harness`. So one that puts its own executable where the entry looks,
  or replaces the harness's, is let through as the harness would be. The binding keeps the
  agent's own processes from the credential's hosts; it is no bar to one that rewrites the
  harness first. On the Docker backend the bundle is mounted read-only, and the binary is the
  operator's. (`src/assay/eval/sandbox/openshell_policy.py` says how the binary is identified.)
- **Docker bind mounts are no way round it.** The Docker driver takes them, but only with
  `enable_bind_mounts` and resource admission turned off, which the documentation says bypasses
  the filesystem policy.
- **A policy with no `process` section is accepted**, and the workload runs as 1000:1000, the
  image's own user when it declares one, and never root.
- **HTTPS from a stock image works.** OpenShell sets `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`,
  `CURL_CA_BUNDLE`, `REQUESTS_CA_BUNDLE`, `GIT_SSL_CAINFO` and `DENO_CERT` to its own
  certificate, and a request to a public site from the image answered 200.
- **A create that fails after it provisioned leaves its sandbox**, until something deletes it.
- **An exec whose command leaves a child holding the output pipes** may come back with `openshell:
  exec output could not be delivered intact` (exit 74), with the command's own exit code lost.
- A sandbox name is at most 19 characters. The Docker backend's `assay-eval-<uuid>` is 46.

## 6. What the backend takes from this, and what is still open

EV19 to EV21 were written on the passes above (5 Dec 2026). What they take as given:

- **A run reads section 4 before it starts** (`assay.eval.sandbox.openshell_gate`), from the
  `docs/OPENSHELL.md` of the checkout it is started in. Items 1, 2, 3, 4, 5 and 9 have to say
  `pass`. One that says otherwise, one only `recorded`, one with no row, or a file that cannot
  be read, and the run exits 1 before any sandbox is made, saying which.
- **Item 2's way is the backend's.** It passes a placeholder of its own with `--env` and reads
  the variable back; OpenShell's is what the agent sees.
- **Item 9's two commands are never issued.** The backend asks the CLI for `create`, `upload`,
  `exec`, `delete`, `list` and `logs`, and for nothing else.
- **Items 5 and 6** are why the tree goes in as one archive and comes back as one, and why the
  agent's command says what it has to say into files, printed once it has ended, after which
  the backend kills what it left running.
- **Item 10 is a job in CI** (`.github/workflows/openshell-prover.yml`), on every pull
  request, with the prover that `policies/openshell-prover.lock` pins.

Checked on the same gateway on 5 Dec 2026, outside the spike's items:

- **What a network entry's binary is.** OpenShell names the process behind a connection by the
  executable the kernel runs, every link in its path resolved (`/usr/local/bin/python3` is
  `python3.12`), and lets the connection through only when the entry names that path. So the
  harness's binary must be the executable file itself, not a link to it. An executable at the
  named path is admitted whoever owns it, and `/opt/harness` is the agent's to write: the
  binding keeps an agent's own processes from the credential's hosts, and is no bar to one
  that replaces the harness first.
- **One refused attempt is two lines** in a sandbox's log: the name refused
  (`policy_dns_ineligible`, port 0) and then the connection (`transparent_tcp_policy_denied`,
  with the executable). A report's count of denials is of lines.
- **The same fake agent on both backends leaves the same patch and the same grade**, on the
  stock Python image (`tests/test_eval_openshell_docker_equivalence.py`, which also holds the
  first of these three on the real gateway).

Still open:

- **The mini PC's run.** Until section 4 has its results, the passes a run reads are a Mac's.
- **A real harness and a real provider through OpenShell.** The spike's item 2 reached an echo
  server, and the backend's tests on the real gateway give a shell command for an agent.
- **`/assay/in` and `/opt/harness` are writable** on this backend (section 5), where the
  Docker backend mounts them read-only.
- **Beyond 8 sandboxes at once** nothing was tried. The backend's default limit is 8
  (`sandbox.openshell.max_parallel`), the most that was measured; a config may raise it.
