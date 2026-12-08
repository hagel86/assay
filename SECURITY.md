# Security Policy

## Reporting a vulnerability

Reports go through GitHub's security advisories — private vulnerability reporting: the
**"Report a vulnerability"** button under this repository's Security tab, or directly
at

**https://github.com/hagel86/assay/security/advisories/new**

Private vulnerability reporting is being enabled on the repository. While it is not up
yet, keep every detail out of public issues; you may open an ordinary issue that says
only a report is waiting, without a line of detail, and the details move into a private
advisory once reporting is on.

If a finding needs a credential to show, use a made-up bearer and say so; keep real
tokens out of the report.

No response time has been committed to, so none is promised here. What the mechanism
itself gives: a report made through private vulnerability reporting stays private
until publication is agreed, and the discussion, the fix and the credit are worked out
there.

## In scope

- **Credentials in config and collect.** A config stores the *name* of a credential
  (`token_env`, `token_file`, `token_secret`), never the value; inline secrets are
  refused by the loader; the host-bound helper answers only for the protocol and host
  it was configured for; resolved values are scrubbed from logs, error messages and
  stored review text; a host token reaches only the one private clone that needs it.
- **The token gateway (Docker backend).** It holds a model subscription's token and
  lets an agent reach its model API and nothing else. The agent sees only a
  placeholder, minted per trial; the real token is in no argv, no environment of any
  container, no file, no stored blob, no log line. A request is refused for a path
  that is not the credential's, for a bearer that is not the trial's placeholder, for
  a model the arm did not allow, and `CONNECT` is not tunnelled at all; every refusal
  is kept with its trial as a denial.
- **The trial sandbox (Docker backend).** Each trial runs in a container of its own,
  on an internal network of its own: no route out and no DNS, so an arm without a
  credential has no network at all. The trial's container and its gateway's are
  hardened (`--cap-drop ALL`, no-new-privileges, a fixed uid, a pid limit, no volumes,
  no published ports). Before every run with a credentialed arm, a probe holds a
  listener on every host interface and refuses the run unless a trial's container
  finds it unreachable; there is no override. The design assumes the operator's one
  firewall line on the host, `iptables -A INPUT -i br-+ -j DROP`
  ([docs/DOCKER-EGRESS.md](docs/DOCKER-EGRESS.md)).
- **The OpenShell backend** (`sandbox.backend: openshell`). One sandbox per trial,
  deleted when the trial ends, root read-only, a policy generated from the trial's own
  spec with Landlock a hard requirement; an arm without a credential gets no network
  entry at all. The real credential is held by OpenShell and put only into a request
  matching the credential's host, port, path and header; the backend never reads it.
  What is not yet known about this backend is written down in
  [docs/SPEC.md](docs/SPEC.md), section 13.3: a report against something listed there
  is a known gap, not an undiscovered one, and saying so does not make it less worth
  reporting.
- **Placeholders.** Example tokens in this repository — in docs and tests — are
  placeholders, never real ones. If you believe you have found a real credential
  committed, report it as above.

## Out of scope

- **A test command's own tests.** What runs inside a trial under the task's own
  `test_cmd` — the tested code and its test suite — is the task's environment; its
  vulnerabilities belong to that project.
- **An agent harness bundled by the user.** The harness the user bundles and mounts
  into the trial is that project's software. What assay itself does to contain a
  hostile harness — the gateway's refusals, the sandbox walls, the denials kept with
  the trial — stays in scope.
