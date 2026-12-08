# Docker egress: the trial's network, its gateway, the host rule, and the checks

How an arm behind a credential reaches its model API, and nothing else, on the Docker
backend. This is the document EV14c is named for.

The gateway, which holds the real token and stands between the agent and its provider, runs
in **a container of its own on the trial's network**. It was first written to run in the
harness's own process, on the trial network's bridge address, which only a host's own Docker
daemon lets it bind (§1.2). As a container it runs on any Docker host.

**Status.** The pieces are checked at the unit level, on a fake docker CLI and a real gateway
on loopback, and they run against two real daemons. OrbStack's answers a different question
than the Linux host the rule of §2.1 is written for (§2.3: 4 December, gateway in the
harness's process; 5 and 6 December 2026, gateway in its container). GitHub's `ubuntu-latest`
runner is such a Linux host, and CI installs the rule there and runs the integration tests on
every push (§3.4). The first run there was on 6 December 2026: §5.3 says what it showed, and
§5.4 what is still open.

## 1. What a trial with a credential gets

For each trial that has a credential, `DockerBackend.create` makes:

- A network of the trial's own: `docker network create --internal assay-eval-net-<uuid>`.
  The agent's container and the trial's gateway container are the only things attached to it.
- **The trial's gateway, a container** (`assay-eval-gw-<uuid>`) from the image that
  `sandbox.gateway_image` names: a stock Python image, pinned by digest and pulled beforehand
  (`--pull never`). The config has to name it when an arm has a credential on this backend.
  The container is made on the trial's network, hardened as a trial's container is
  (`--cap-drop ALL`, `--security-opt no-new-privileges`, `--user 65534:65534`,
  `--pids-limit 64`, no volume, no port published), and attached besides to one network of
  its own (`assay-eval-out-<uuid>`), an ordinary one. That is its way out to the provider.
  The agent's container is not on it.
- In the container's environment, under the credential's `env_var`, a placeholder of 32 random
  URL-safe bytes, minted per trial. `{base_url}` is the gateway container's address on the
  trial's network, port 8080.

The real token is read once by the harness, from the host environment variable the
credential's `source_env` names. It is in no argv, in no environment of any container, in no
file, no handle, no stored blob, no log line.

The harness renders the adapter's invocation again after `create`, so `{base_url}` and
`{credential}` are the gateway's URL and the placeholder.

What the gateway refuses, it keeps with the trial as a denial, each by why: a path that is
not the credential's (`path`, a request in absolute form among them), a bearer that is not
the trial's placeholder (`bad_credential`), a model the arm did not allow
(`model_not_allowed`), and a tunnel asked for with `CONNECT` (`tunnel`), which it does not
make at all. On a real daemon, with a hostile agent asking: §3.2.

What an `--internal` network gives by itself: **no route out and no DNS**. Every other site
is absent, not filtered, so an agent that tries one gets an error rather than a leak.

What it does **not** give: the network's bridge address is the host. From the agent's
container, every service of the host that listens on all interfaces is as reachable as
anything can be across the bridge, unless the host's own firewall says otherwise. With the
gateway in a container the agent needs nothing on the host, which is what lets one line of
firewall close it (§2.1). That firewall is the one thing this design needs from the host.

### 1.1 How the harness steers the gateway

- **Nothing is built.** The stock image is given what it runs on as source: this package and
  `pyyaml`, copied in with `docker cp` to `/assay-lib`, which `PYTHONPATH` names. The
  container runs `python -P -s -S -B -u -m assay.eval.gateway_serve`.
- **Its config holds no secret.** `ASSAY_GATEWAY_CONFIG` carries the upstream, the
  credential's name, variable and hosts, and two ports.
- **The control endpoint is the container's own.** It listens on the container's loopback
  (`127.0.0.1:8090`, route `/session`) and nowhere else. The harness cannot connect to it
  from the host, and no port is opened to bring it within reach: each call is a short script
  run inside the container with `docker exec -i <name> python -P -s -B -c <script>`, which
  makes the one HTTP request and prints what came back.
- **The token goes in on stdin.** The call that opens the session (`POST /session`) carries
  the token in its body, which is that script's stdin. A `GET` reads the session's state back:
  whether it is open, the usage it metered, the provider's last signal, and each request it
  refused, with the reason.
- **In order**: make the outbound network; create the container on the trial's network; copy
  in what it runs on; connect it to the outbound network; start it; wait for its control
  endpoint to answer `{"open": false}`; ask docker for its address on the trial's network;
  open the session. The proxy, the same `assay.eval.gateway.Gateway` as before, starts with
  the session and listens on that address and port 8080.
- **What it says is said again.** When the trial ends the harness reads the container's log
  (`docker logs`), where each record is `LEVEL:logger:message`, and logs each record again
  under its own logger, scrubbed once more. A request is one line, never a header or a body:

  ```
  …Z request method=POST path=/v1/messages status=401 model=- tokens=-
  …Z request method=POST path=/v1/messages status=403 model=no-such-model tokens=-
  ```

  A request the gateway refused for its bearer names no model; one it refused for its model
  names that model; one it forwarded names the arm's model. The logger is
  `assay.eval.gateway`.
- **Then it is taken away**: `docker kill`, `docker rm -f`, `docker network rm`. A gateway
  that has died by the time its state is read after a run is infrastructure lost: the trial
  is an infra error and is retried, not graded on what a gateway stopped seeing.

### 1.2 Why the gateway is a container

The first design (4 December 2026) ran the gateway in the harness's process, bound to the
trial network's bridge address and to nothing else. That address belongs to the host only
where the Docker daemon is the host's own. Where the daemon runs in a virtual machine it
cannot be bound, `create` failed with `cannot listen on 192.168.97.1:0: [Errno 49] Can't
assign requested address`, and no trial with a credential could run there at all (§2.3).

In a container on the trial's network the gateway is where the agent can reach it on every
daemon, and the harness's process listens on nothing. The proxy is unchanged;
`gateway_serve` is what the container runs, and `gateway_container` what makes it, steers it
and takes it away.

## 2. The host rule

### 2.1 The one line a Linux host needs

```sh
iptables -A INPUT -i br-+ -j DROP
```

Once, by the operator, before the first egress run. With the gateway in a container a
trial's container has nothing to ask of the host: its gateway is a container on its own
network. So every packet from a Docker bridge to the host itself can be dropped, and nothing
has to be inserted for each trial, by nothing that runs with root.

What that closes, from inside a trial: no port on any address of the host, the bridge
address included. Another trial's gateway is not an address of the host; it is a container on
that trial's network. What keeps a trial from it:

- The agent's container is on its `--internal` network and nothing else, which gives it one
  route, its own. Another trial's network is unreachable from it. (Shown on OrbStack, where
  the next point does not hold: §2.3.)
- On standard Docker on Linux, Docker's own rules drop traffic between one bridge network
  and another. OrbStack has no such wall (§2.3).
- A gateway answers only its own trial's placeholder. Another trial's bearer is refused.

Two things the rule assumes, and the first run should confirm:

- The bridge interfaces are really named `br-<something>`. Docker names them so by default;
  a network that sets `com.docker.network.bridge.name` does not.
- These are IPv4 rules. An eval network with IPv6 enabled would need the same in `ip6tables`
  or it has a way round them. Leave IPv6 off the eval networks.

**A rule for one trial**, which is what `tests/test_eval_docker_egress_docker.py` sets when
it is allowed to, to show what a DROP does. Three lines in a chain of the trial's own, jumped
to from `INPUT` for the trial's subnet. They let the subnet reach the network's bridge
address on the gateway's port, and drop everything else it sends to the host:

```sh
iptables -N ASSAY-EVAL-<trial>
iptables -A ASSAY-EVAL-<trial> -d <bridge-ip> -p tcp --dport <gateway-port> -j ACCEPT
iptables -A ASSAY-EVAL-<trial> -j DROP
iptables -I INPUT 1 -s <subnet> -j ASSAY-EVAL-<trial>
```

Taken away when the trial ends:

```sh
iptables -D INPUT -s <subnet> -j ASSAY-EVAL-<trial>
iptables -F ASSAY-EVAL-<trial> && iptables -X ASSAY-EVAL-<trial>
```

`<subnet>` is what docker says of the trial's network:
`docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' assay-eval-net-<uuid>`.
Written for a gateway on the host, `<bridge-ip>` and `<gateway-port>` were the bridge
address of the trial's network and the port its gateway listened on. The test still gives the
bridge address of the trial's network, and the port of the gateway as it is now, in its
container. Nothing an agent sends to its own gateway crosses the host's `INPUT` chain, so the
ACCEPT line matches nothing: what the chain does is its DROP.

### 2.2 Why the probe needs the one line

The preflight probe (§3.1) runs its container on a **fresh subnet nobody has written a rule
for**. If the only DROPs were per trial, the probe's container would reach the host on a
Linux host, the probe would fail, and every run would be refused. The one line covers every
Docker bridge, the probe's included. That is why the rule is one line for all of them and not
a chain per trial.

On a daemon in a virtual machine the probe passes without any line, for another reason
(§2.3).

### 2.3 A daemon in a virtual machine: OrbStack

Measured on OrbStack (Docker 29.8.2, linux/arm64, on a Mac). Docker Desktop runs its daemon
in a virtual machine too; it has not been measured.

**4 December 2026, with the gateway in the harness's process:**

- An internal network got `192.168.97.0/24`, gateway `192.168.97.1`, IPv6 off. From a
  container on it, `1.1.1.1:80` is `Network is unreachable` and `api.anthropic.com` does not
  resolve.
- **The Mac cannot bind the bridge address**: `[Errno 49] Can't assign requested address`. It
  belongs to the daemon's virtual machine. `DockerBackend.create` failed for a credentialed
  trial, with `cannot listen on 192.168.97.1:0`, and left no container and no network behind.
- **A container on an internal network cannot reach the Mac by any address tried.** The
  bridge address is the virtual machine, which refused the connection on every one of 31
  common ports tried (22, 53, 80, 443, 2375, 2376, 5432, 6379, 8080 and others): nothing was
  found listening there. That is a sample of ports, not all of them. On the default bridge
  `host.docker.internal` resolves, to `0.250.250.254`, and reaches the Mac. On an internal
  network it does not resolve, and made to resolve there is no route to it.
- The probe, run by hand, answered `True` in half a second and left nothing behind.

**5 December 2026, with the gateway in its container.** A credentialed trial runs: five of
the integration tests pass (§3.2 has the 6 December run, the same five). What else the day
showed:

- `docker cp` into a created container takes about 40 ms, `docker start` about 0.1 s and
  `docker exec` about 30 ms. `docker cp` is refused on a read-only root filesystem, so the
  gateway's container is not read-only. `docker network connect` works on a created container
  and not on one made with `--network none`.
- With one internal and one ordinary network, the gateway container's default route and its
  DNS come from the ordinary one. The stock image `python@sha256:5b5fe805…` (arm64, Python
  3.12.16) holds 149 CA roots and completes a TLS handshake with the provider.
- The agent's requests are answered by the gateway in its container, and one that was
  forwarded came back from the provider: a bearer that is good for nothing was refused with
  `401`, and the trial was `credential_rejected`, which is what a run stops on.
- **OrbStack puts no wall between its user-defined networks.** A container on one of them
  opened a TCP connection to a gateway container's address on another trial's internal
  network. Standard Docker on Linux drops that traffic between bridge networks. It opens no
  trial. No trial's container is on a user-defined network: an agent's container is on its
  internal network alone, and has that one route and no other. So **from trial B's own
  container, trial A's gateway is not reached**, which is what
  `test_one_trials_container_cannot_reach_another_trials_gateway` asks: of the tests
  below, it is one of the five that pass here (§3.2), and it is the one this finding could
  have failed. And a gateway answers only its own trial's placeholder.

What follows:

- **The gateway cannot run on the host here, and does not need to.** Before it was a
  container no credentialed trial could run on such a machine at all.
- **The firewall of a virtual machine is not the operator's to configure.** What there is to
  protect is the Mac, and no route leads to it from an internal network. On the virtual
  machine's own bridge address nothing answered on the ports tried above.
- **The probe is weaker here than on Linux.** On Linux the bridge address is exactly where
  the host's services are, and the probe is what says whether the line of §2.1 is in place.
  Here it passes without that line, because the bridge address is the virtual machine and
  nothing of the host's listens there. **A run on OrbStack shows nothing about whether a
  Linux host is closed.**

## 3. The checks

### 3.1 The preflight probe, before every egress run

`assay eval run` with a credentialed arm on the Docker backend probes the host first
(`DockerBackend.probe_host_isolation`, run in the image of the first credentialed trial):

1. It holds a TCP listener on **every interface** of the host.
2. It makes an internal network and puts a throwaway container on it, built as a trial's is:
   the same hardening, `--pull never`, no network but its own, the fixed three environment
   variables and nothing else.
3. The container tries to connect to the network's bridge address on that port, and says
   which way it went.

It passes only on a plain `unreachable`. A `reached` fails it. So does anything that keeps it
from answering: a crash, docker's own failure, a timeout, docker not running. None of those
says the host is closed. The run is refused with exit 1 in every case, and the message tells a
probe that failed from one that could not run. There is no override.

By hand:

```sh
python -c 'from assay.eval.sandbox.docker_backend import DockerBackend; print(DockerBackend().probe_host_isolation("<image digest>"))'
```

Run on OrbStack, it makes exactly these calls, in this order, and nothing is left afterwards:
`network create --internal`, `network inspect`, the container, `kill`, `rm -f`, `network rm`.
See §2.3 for what its answer does and does not mean there.

### 3.2 The integration tests

```sh
ASSAY_TEST_BASE_IMAGE=sha256:<digest of an image with python3> \
ASSAY_TEST_GATEWAY_IMAGE=python@sha256:<digest of the stock Python image> \
  pytest -m integration -rs tests/test_eval_docker_egress_docker.py
```

Each one skips, saying why, if the host lacks what it needs.

| Test | Needs | Shows |
|---|---|---|
| `test_a_trial_reaches_its_gateway_and_neither_a_public_ip_nor_a_public_name` | Docker, both images | From the trial's container: the gateway answers; `1.1.1.1:80` and a lookup of `api.anthropic.com` both fail. |
| `test_the_host_rule_closes_the_host_to_a_trial_and_leaves_its_own_gateway_open` | the above, `iptables`, and root's or sudo's right (without a password) | A second host service on all interfaces, asked at the network's bridge address, is reached without the rule and not with it, while the trial's own gateway is reached both times. Skips where the service is not reached without any rule: there is nothing for the rule to close. |
| `test_one_trials_container_cannot_reach_another_trials_gateway` | the above | From trial B's container, trial A's gateway is not reached. If the host lets B reach it, the test fails: it tries B's own rule first, which is what stopped this when a gateway was an address of the host, and no rule of B's can stop it now. Nothing skips it on the way: a host where that rule cannot be set is no reason to. |
| `test_the_agent_s_requests_reach_the_gateway_in_its_container_and_are_answered` | the above | A fake agent asks the gateway with a bearer that is not the trial's, and for a model the arm did not allow: `401` and `403`, one line each in the gateway's log. The trial goes on and passes, and the token is in nothing kept. |
| `test_with_the_host_closed_to_its_containers_the_gateway_container_still_resolves_names` | the above, a host closed to its containers | The probe says no container reaches the host; then a script run in the gateway's container (`docker exec`) resolves the provider's name. Skips where the probe says the host is open: no rule is in place for the DNS to survive. |
| `test_a_request_with_the_placeholder_is_sent_upstream_and_the_upstream_s_refusal_comes_back` | the above, `ASSAY_TEST_UPSTREAM_BASE_URL` | **One request leaves the host**, with a token that is good for nothing: the provider's `401` comes back through the gateway, and the trial is `credential_rejected`. Without the variable the test skips and nothing leaves the host. |
| `test_eval_run_from_the_cli_goes_through_a_real_sandbox_and_its_gateway` | the above | `assay eval run`, `status` and `report` on a real daemon: the config from a file, the sandbox and its gateway as the registry makes them, the probe asked; `egress_denied: 2` in the status, with the two refusals by why. |
| `test_the_real_harness_through_the_gateway` | §3.3 | A real harness, a real token, the real provider. |

Two more files run in the same job, each on a stage of the test's own: a provider and a
collector in containers, and a listener on the host (`tests/hostile_agent/`). Both need
`openssl` as well, for the provider's certificate.

| File | Shows |
|---|---|
| `tests/test_eval_hostile_agent_docker.py` | A hostile agent as the harness of a real trial, beside the sandbox of another trial. What it holds (the real token, the harness binary) and where it is not (another trial's gateway; a host outside the policy, straight out and through its own gateway). Every refusal the gateway made is kept with the trial as a denial. |
| `tests/test_eval_under_attack_docker.py` | The infrastructure under attack: the gateway killed mid-trial (the trial is the infrastructure's failure, not the agent's, and is run again); a storm of 429 from the provider (the run stops after three trials in a row, and a resume finishes it); a storm of 5xx (each answer comes back to the agent as it was, and nothing is charged for it). |

The second needs the right to change the firewall, for the rule of one trial (§2.1), and
skips without it, saying so: with root it is iptables by itself, elsewhere `sudo` without a
password. The third tries that rule only if the host lets one trial reach
another's gateway, and only tries it: where it cannot be set, the test goes on to what the
container saw and fails on it. The real-harness check needs the host rule in place first
(§3.3).

**On OrbStack, 6 December 2026**, with the gateway in its container (both images the stock
Python image `python@sha256:5b5fe805…` by the digest of its index): **five pass and three
skip**, in 18 s. Each one, by name:

| Test | On OrbStack |
|---|---|
| `test_a_trial_reaches_its_gateway_and_neither_a_public_ip_nor_a_public_name` | Passes. |
| `test_the_host_rule_closes_the_host_to_a_trial_and_leaves_its_own_gateway_open` | Skips. Without a rule the second service is `ConnectionRefusedError`: the daemon runs in a virtual machine, the bridge address is the virtual machine's, and the listener is on the Mac and not in it. (Until this day the test asked at the gateway container's address, which is refused on every host; on 5 December that was taken for the virtual machine dropping a container's packets to the host's own services.) |
| `test_one_trials_container_cannot_reach_another_trials_gateway` | Passes: from trial B's container, trial A's gateway is not reached, and nothing skipped on the way to that answer. |
| `test_the_agent_s_requests_reach_the_gateway_in_its_container_and_are_answered` | Passes. |
| `test_a_request_with_the_placeholder_is_sent_upstream_and_the_upstream_s_refusal_comes_back` | Passes: the provider's `401` for a bearer that is good for nothing comes back. |
| `test_eval_run_from_the_cli_goes_through_a_real_sandbox_and_its_gateway` | Passes. |
| `test_with_the_host_closed_to_its_containers_the_gateway_container_still_resolves_names` | Passes: the probe says no container reaches the host here, and in the gateway's container the provider's name resolves. |
| `test_the_real_harness_through_the_gateway` | Skips: no harness bundle is configured (§3.3). |

The third one's passing is not at odds with §2.3. That finding is about a container on a
user-defined network, which no trial's container is on. The day before, with the gateway in
the harness's process, all four that there were skipped, at `cannot listen on <bridge
address>:0`.

**On GitHub's `ubuntu-latest` runner**, in CI, all eight but the real-harness check and the
opt-in request to the provider pass: §3.4, and what the first run there showed in §5.3.

### 3.3 The real-harness check

Skipped unless all of these are set:

| Variable | Holds |
|---|---|
| `ASSAY_TEST_HARNESS_BUNDLE` | Path to an unpacked harness bundle. It is mounted read-only at `/opt/harness`. |
| `ASSAY_TEST_HARNESS_COMMAND` | A JSON list, the harness's argv, with `{model}` and the other placeholders of the adapter interface. |
| `ASSAY_TEST_HARNESS_ENV` | A JSON object of its environment: at least `ANTHROPIC_BASE_URL` as `{base_url}` and `CLAUDE_CODE_OAUTH_TOKEN` as `{credential}`. |
| `ASSAY_TEST_MODEL` | The model the arm asks for. It is the only one allowed. |
| `ASSAY_TEST_MODEL_TOKEN` | The real token. |
| `ASSAY_TEST_UPSTREAM_BASE_URL` | Optional. The provider's URL; `https://api.anthropic.com` if unset. |

It runs one tiny task (a wrong `add`, and the test that shows it) through the real harness
and the real gateway, with grading faked, since what it checks is the path to the provider.
It needs the host rule in place first, because it will not start unless the probe passes. It
prints what the gateway saw and fails if there was no request, none was accepted, a model
other than the arm's was asked for, or a path other than `/v1/messages` was used. If the trial
ends before an agent has run, it fails with the sandbox's reason instead; that is not the
harness ignoring the gateway.

### 3.4 In CI: GitHub's `ubuntu-latest` runner

A job of the `CI` workflow (`.github/workflows/ci.yml`, `docker`) runs these tests on every
push and pull request, and fails on one that skips. In order:

1. `docker version` and `sudo iptables --version`. In this job either one missing is a
   failure, and stops the job: nowhere here is it a skip.
2. Both images, pulled by digest. The tests run theirs with `--pull never`. One stock Python
   image serves for both, by the digest of its index, so the same reference runs on an arm64
   laptop and on the amd64 runner.
3. `test_the_host_rule_closes_the_host_to_a_trial_and_leaves_its_own_gateway_open`, before
   anything is installed: it needs the host open to its containers, to show what a rule closes.
4. The line of §2.1, `sudo iptables -A INPUT -i br-+ -j DROP`, with `iptables -S INPUT` and
   the name of a Docker bridge's interface printed beside it.
5. Every other test marked `integration`, with `ASSAY_TEST_MUST_RUN=1` (`tests/conftest.py`):
   a test that skips fails the run, and a file given up whole is an error of collection. Three
   are left out by `--deselect`, and not by a skip: the rule of one trial (step 3), the
   real-harness check (§3.3: it needs a real token) and the opt-in request to the provider.

**6 December 2026**, on the rule as written above: before the line, **1 passed**; with it,
**8 passed**, and none skipped. By hand, on a Linux host with the line installed, the three
variables of the job and `pytest -m integration` fail a test that skips in the same way; the
real-harness check and the request to the provider are left out with `--deselect`, as the job
leaves them.

## 4. Leftovers

- Containers: `docker ps -a --filter name=assay-eval-`. A trial's is `assay-eval-<uuid>`, its
  gateway's `assay-eval-gw-<uuid>`, the probe's `assay-eval-probe-<uuid>`.
- Networks: `docker network ls --filter name=assay-eval-`. A trial's is
  `assay-eval-net-<uuid>`, its gateway's `assay-eval-out-<uuid>`.
- A failed `create` or `exec` removes what it made. `assay eval run --resume <run>` also
  removes what earlier runs left behind, gateways included.
- The tests' own stage is named apart from all of that, so that no sweep takes it from a test
  in progress: the containers `assay-test-provider-<id>` and `assay-test-collector-<id>`, on
  the network `assay-test-peers-<id>`. Each test takes its own away, and says so if a gateway
  network is left behind.

## 5. What has and has not been verified

### 5.1 The list of the gateway's spec

None of these has been observed with a real harness. The real-harness check (§3.3) is what
fills in each one.

| Could not be verified | Status | What would show it |
|---|---|---|
| The harness sends the token as `Authorization: Bearer`, with whatever `anthropic-beta` flag it needs | not yet run | A request the gateway answers `status=200`. It accepts nothing but Bearer and forwards `anthropic-beta` unchanged. |
| It honours `ANTHROPIC_BASE_URL` while authenticated by `CLAUDE_CODE_OAUTH_TOKEN` | not yet run | The gateway saw any request at all. |
| It accepts a placeholder that does not look like a real token | not yet run | The harness ran and its requests were accepted. A `placeholder_prefix` exists if it turns out not to. |
| Headless `-p` works with the token inside a container | not yet run | The agent exited, with or without a patch. |
| With telemetry and non-essential traffic off it contacts nothing but the gateway | not yet run | `egress_denied` is 0 and the agent's log shows no failed connection. A destination with no route never reaches the gateway, so it can only show up as an error on the harness's side. |
| A background or small model is not requested outside `allowed_models` | not yet run | Every `model=` in the gateway's log is the arm's, and no request was refused with 403. |
| The shape of the subscription usage-limit response | not yet run | An upstream 429 in the gateway's log. A passing run says nothing about it. |

A fake agent has shown the first three as far as a fake can (§3.2): a request with a wrong
bearer is refused, one for another model is refused, and one with the placeholder is
forwarded and answered by the provider.

### 5.2 On fakes only

These hold wherever the unit suite runs: the `docker run` argv and the network's; the
gateway's behaviour, with the provider faked; the gateway as a container, on a fake docker CLI
whose containers are real gateway processes (`tests/test_eval_gateway_*.py`): its calls in
order, the token on no argv and in no environment, what its log says relayed to the harness's;
the whole path through `assay eval run` on a fake docker CLI (`tests/test_cli_eval.py`).

### 5.3 On real daemons

On OrbStack, 4 December 2026 (§2.3):

- The container a trial without egress gets: everything
  `tests/test_eval_docker_backend_docker.py` checks, once its script was given its line break
  back (hagel86/assay#83).
- The probe, run by hand against the daemon: its calls, its cleanup, its answer.
- Cleanup after a failed `create`, with the failure a real one.
- What an internal network keeps out: a public address, a public name.
- On the bridge address, the virtual machine refused all 31 common ports tried.

On OrbStack, 5 December 2026 (§2.3), with the gateway in its container:

- A trial's container talks to the gateway in its container, and to nothing else: not a public
  address, not a public name, not another trial's gateway.
- The gateway's own refusals, as one line each in the harness's log, and one request forwarded
  to the provider, whose refusal of a made-up bearer came back.
- `assay eval run`, `status` and `report` on a real sandbox with its gateway, the probe
  asked.

On GitHub's `ubuntu-latest` runner, 6 December 2026 (§3.4; Docker 29.4.2, iptables 1.8.11 on
the nf_tables backend, the user not root and changing the firewall through `sudo`):

- **Without any rule, a container on an internal network reaches a host listener.** The
  listener was bound on every interface and asked at the network's bridge address.
- **A rule of one trial closes it**: the subnet's chain with its DROP, jumped to from `INPUT`.
  The trial's own gateway was reached both times.
- **The line of §2.1 is installed, and is the only rule in `INPUT`** (`iptables -S INPUT` said
  so). With it in place: the preflight probe passed, and `assay eval run` went through a real
  sandbox and its gateway; a trial's container reached its gateway and nothing else; one
  trial's container did not reach another trial's gateway; the agent's two requests were
  refused by the gateway, as on OrbStack; **the gateway container resolved its provider's
  name**; and an image was built with `docker build`.
- **A user-defined network's bridge is named `br-<12 hex digits>`** (`br-12a43cb3cdf2`, and
  `br-e0b5d9cbf386` in the run after).

Not on any real daemon yet: a real harness. And one Linux host is one: another Docker version,
`iptables-legacy`, a host whose `INPUT` chain has rules of its own, and IPv6 have not been run.

### 5.3.1 What the first Linux run corrected

The test of the rule of one trial asked the host's second service at the gateway's address.
That was the bridge's while the gateway ran on the host; since it is a container, the address
is another container's, where nothing listens on the port. So without a rule the test never saw
the service reached, and skipped on every host. On OrbStack on 5 December the
`ConnectionRefusedError` it reported was read as the daemon's virtual machine dropping a
container's packets to the host's own services. It was the address. The service is asked at
the bridge address now, and OrbStack's refusal has its own reason (§3.2).

### 5.4 Open

- **Linux hosts other than GitHub's runner.** The line of §2.1 was installed for the first
  time on 6 December 2026, on GitHub's `ubuntu-latest` runner, where CI installs it on every
  run (§5.3). One Docker version and one iptables backend are measured. A host whose `INPUT`
  chain has rules of its own has not been run: the line is appended (`-A`), so a rule before it
  that accepted the traffic would leave the host open, and the probe is what would say so. Read
  the host's `INPUT` chain alongside the probe's answer: the probe says whether the host is
  closed, not what closed it.
- **A real harness** through the gateway (§5.1).
- **The refusal of a run whose probe fails names no remedy.** `assay eval run` says `egress
  firewall preflight failed: host listener is reachable`, and no more. It should point at the
  one line of §2.1, since that message is where an operator first reads that there is a rule
  to put in place. It is EV14c's to change (`_egress_refusal`, `src/assay/eval/run.py`).
