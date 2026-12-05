# Docker egress: the trial's network, the host rule, and the checks

How an arm behind a credential reaches its model API, and nothing else, on the Docker
backend. This is the document EV14c is named for.

**Status.** The pieces are checked at the unit level, on a fake docker CLI and a real gateway
on loopback. They have also been run against one real daemon, OrbStack's, which answers a
different question than the Linux host they are meant for: §2.3 says what it showed. **Nothing
in here has been run on a Linux host.** Section 5 lists what the first run there has to
establish, and its result goes there.

## 1. What a trial with a credential gets

For each trial that has a credential, `DockerBackend.create` makes:

- A network of the trial's own: `docker network create --internal assay-eval-net-<uuid>`.
  Only the agent's container is ever attached to it.
- A gateway process on the host (`assay.eval.gateway`), bound to **that network's bridge
  address and nothing else**: the first `IPAM` gateway that `docker network inspect` reports
  for the network. Never `0.0.0.0`. Its port is chosen when it starts.
- In the container's environment, under the credential's `env_var`, a placeholder of 32 random
  URL-safe bytes, minted per trial. The real token is read by the gateway from the host
  environment variable the credential's `source_env` names. It is in no argv, no handle, no
  stored blob, no log line.

The harness renders the adapter's invocation again after `create`, so `{base_url}` and
`{credential}` are the gateway's URL and the placeholder.

What an `--internal` network gives by itself: **no route out and no DNS**. Every other site
is absent, not filtered, so an agent that tries one gets an error rather than a leak.

What it does **not** give: the network's bridge address is the host. From the container, every
service of the host that listens on all interfaces is as reachable as the gateway is, unless
the host's own firewall says otherwise. That firewall is the one thing this design needs from
the host.

## 2. The host rule

### 2.1 For one trial

Three lines in a chain of the trial's own, jumped to from `INPUT` for the trial's subnet. They
let the subnet reach its own gateway, and drop everything else it sends to the host.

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

- `<subnet>` is what docker says of the trial's network:
  `docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' assay-eval-net-<uuid>`.
- `<bridge-ip>` and `<gateway-port>` are the host and the port of the trial's `base_url`.

With them in place, from inside the trial: its own gateway answers; no other port on any
address of the host does; **nor does another trial's gateway**, because that is another
address of the host. This is the rule `tests/test_eval_docker_egress_docker.py` sets when it
is allowed to.

### 2.2 Why the probe needs more than that

The preflight probe (§3.1) runs its container on a **fresh subnet nobody has written a rule
for**. If the only DROPs are the per-trial ones, the probe's container reaches the host, the
probe fails, and every run is refused. So the DROP has to cover every Docker bridge, not one
subnet at a time. There are two coherent ways to get there, and **which one this project uses
on the Linux host is not decided yet**. On a daemon in a virtual machine there is no choice:
see §2.3.

**A. One DROP for all Docker bridges, one ACCEPT per trial.**

```sh
iptables -A INPUT -i br-+ -j DROP                       # once, by the operator
iptables -I INPUT 1 -s <subnet> -j ASSAY-EVAL-<trial>   # per trial, by something with root
```

The gateway stays where it is, on the host. The probe passes, because its subnet has no
ACCEPT. But every trial needs its three lines inserted before its first request and removed
at the end, and subnets and ports change on every run. That is automation with root, which
EV14c puts out of scope. Nothing installs these per trial today.

**B. The gateway as a container on the trial's network.** This is the fallback 5.3 names. The
agent reaches its gateway across the bridge, never through the host's `INPUT` chain, so the
single static line is the whole setup:

```sh
iptables -A INPUT -i br-+ -j DROP
```

Cross-trial traffic between containers on different bridges is stopped by Docker's own
inter-network isolation. Another trial's bridge *address* is the host, so the DROP covers it.

Two things both ways assume, and the first run should confirm:

- The bridge interfaces are really named `br-<something>`. Docker names them so by default;
  a network that sets `com.docker.network.bridge.name` does not.
- These are IPv4 rules. An eval network with IPv6 enabled would need the same in `ip6tables`
  or it has a way round them. Leave IPv6 off the eval networks.

### 2.3 A daemon in a virtual machine: OrbStack

Measured on OrbStack (Docker 29.8.2, linux/arm64, on a Mac), 4 December 2026. Docker Desktop
runs its daemon in a virtual machine too; it has not been measured.

- An internal network got `192.168.97.0/24`, gateway `192.168.97.1`, IPv6 off. From a container
  on it, `1.1.1.1:80` is `Network is unreachable` and `api.anthropic.com` does not resolve.
- **The Mac cannot bind the bridge address**: `[Errno 49] Can't assign requested address`. It
  belongs to the daemon's virtual machine. So `DockerBackend.create` fails for a credentialed
  trial, with `cannot listen on 192.168.97.1:0`, and leaves no container and no network behind.
- **A container on an internal network cannot reach the Mac by any address tried.** The bridge
  address is the virtual machine, which refused the connection on every one of 31 common ports
  tried (22, 53, 80, 443, 2375, 2376, 5432, 6379, 8080 and others): nothing was found listening
  there. That is a sample of ports, not all of them. On the default bridge
  `host.docker.internal` resolves, to `0.250.250.254`, and reaches the Mac. On an internal
  network it does not resolve, and made to resolve there is no route to it.
- The probe, run by hand, answers `True` in half a second and leaves nothing behind. That is
  the right answer here, but it is not evidence about the Mac: the probe tries the bridge
  address, and the Mac is unreachable for a different reason.

What follows:

- **The gateway cannot run on the host.** For an egress trial to run on such a machine at
  all, the gateway has to be a container on the trial's network (option B). By the reasoning of
  §2.2 the same design works on the Linux host, with the one static rule. That has not been
  measured.
- **The firewall of a virtual machine is not the operator's to configure.** What there is to
  protect is the Mac, and no route leads to it from an internal network. On the virtual
  machine's own bridge address nothing answered on the ports tried above.
- **The probe is weaker here than on Linux.** On Linux the bridge address is exactly where the
  host's services are. Here it is not.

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
ASSAY_TEST_BASE_IMAGE=<digest-pinned image with python3> \
  pytest -m integration -rs tests/test_eval_docker_egress_docker.py
```

Each one skips, saying why, if the host lacks what it needs.

| Test | Needs | Shows |
|---|---|---|
| `test_a_trial_reaches_its_gateway_and_neither_a_public_ip_nor_a_public_name` | Docker, the image | From the trial's container: the gateway answers; `1.1.1.1:80` and a lookup of `api.anthropic.com` both fail. |
| `test_the_host_rule_closes_the_host_to_a_trial_and_leaves_its_own_gateway_open` | the above, `iptables`, root | A second host service on all interfaces is reached without the rule and not with it, while the trial's own gateway is reached both times. Skips if the host already drops it. |
| `test_one_trials_container_cannot_reach_another_trials_gateway` | the above | From trial B's container, trial A's gateway is not reached. If B reaches it as the host stands, the test sets B's rule and shows that it stops. |
| `test_the_real_harness_through_the_gateway` | §3.3 | A real harness, a real token, the real provider. |

Run them as root (or with the right to change the firewall) for the middle two; without it
they skip and say so, and nothing else is affected.

They are written for a Linux host. On OrbStack all four skip, saying why (§2.3): the first three
in `_trial`, because `create` fails there with `cannot listen on <bridge address>:0: [Errno 49]
Can't assign requested address`; the last because its one trial ends that way too. Before they
skipped, the first three failed at that call and left nothing behind. That is the host saying it
cannot run the gateway, not a finding about the isolation.

### 3.3 The real-harness check

Skipped unless all of these are set:

| Variable | Holds |
|---|---|
| `ASSAY_TEST_HARNESS_BUNDLE` | Path to an unpacked harness bundle. It is mounted read-only at `/opt/harness`. |
| `ASSAY_TEST_HARNESS_COMMAND` | A JSON list, the harness's argv, with `{model}` and the other placeholders of 4.2. |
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

## 4. Leftovers

- Networks: `docker network ls --filter name=assay-eval-`.
- Containers: `docker ps -a --filter name=assay-eval-`.
- A failed `create` or `exec` removes what it made. `assay eval run --resume <run>` also
  removes what earlier runs left behind.
- The gateways are processes of the run and its listeners die with it.

## 5. What has and has not been verified

### 5.1 The list of 5.3.1

None of these has been observed yet. The real-harness check (§3.3) is what fills in each one.

| Could not be verified | Status | What would show it |
|---|---|---|
| The harness sends the token as `Authorization: Bearer`, with whatever `anthropic-beta` flag it needs | not yet run | A request the gateway answers `status=200`. It accepts nothing but Bearer and forwards `anthropic-beta` unchanged. |
| It honours `ANTHROPIC_BASE_URL` while authenticated by `CLAUDE_CODE_OAUTH_TOKEN` | not yet run | The gateway saw any request at all. |
| It accepts a placeholder that does not look like a real token | not yet run | The harness ran and its requests were accepted. A `placeholder_prefix` exists if it turns out not to. |
| Headless `-p` works with the token inside a container | not yet run | The agent exited, with or without a patch. |
| With telemetry and non-essential traffic off it contacts nothing but the gateway | not yet run | `egress_denied` is 0 and the agent's log shows no failed connection. A destination with no route never reaches the gateway, so it can only show up as an error on the harness's side. |
| A background or small model is not requested outside `allowed_models` | not yet run | Every `model=` in the gateway's log is the arm's, and no request was refused with 403. |
| The shape of the subscription usage-limit response | not yet run | An upstream 429 in the gateway's log. A passing run says nothing about it. |

### 5.2 On fakes only

These hold wherever the unit suite runs: the `docker run` argv and the network's; the gateway
bound to the address it is given and to nothing else; cleanup after a failed `exec`; the
gateway's behaviour, with the provider faked; the whole path through `assay eval run` on a fake
docker CLI (`tests/test_cli_eval.py`).

### 5.3 On one real daemon

On OrbStack, 4 December 2026 (§2.3):

- The container a trial without egress gets: everything
  `tests/test_eval_docker_backend_docker.py` checks, once its script was given its line break
  back (hagel86/assay#83).
- The probe, run by hand against the daemon: its calls, its cleanup, its answer.
- Cleanup after a failed `create`, with the failure a real one.
- What an internal network keeps out: a public address, a public name.
- On the bridge address, the virtual machine refused all 31 common ports tried.

Not on any real daemon yet: a gateway with a trial's container talking to it; anything about
`iptables`; a real harness.

### 5.4 Open

- **A or B** (§2.2). The first run's probe result decides nothing by itself: it says whether
  the host is closed, not which rule closed it. Read the host's `INPUT` chain alongside it.
- Whether a container on an internal network reaches a host listener on the Linux host at
  all, without any rule. The rule test skips if it does not, and says so.
- Whether the bridge interfaces on that host are named `br-*`.
