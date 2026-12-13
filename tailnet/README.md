# Inbound Tailscale SSH to a locked-down microVM via DERP over HTTP/2

This directory holds the pieces behind inbound SSH to an ephemeral Cloud
Hypervisor microVM (Google's task sandbox) over a personal tailnet. It is
written for that one setup. Nothing here is a general Tailscale feature, and
the patch is against a pre-release base (see `BASE.txt`), so expect it to
need rebasing.

Limitations first, because they shape everything below:

- Connectivity is only live while a sandbox turn is active. The VM freezes
  when idle; the watchdog restores the stream on wake, it does not keep the
  VM reachable between turns.
- Cold-initiating from the VM only works to peers homed on the custom DERP
  region. To a peer homed on a stock DERP it fails until that peer connects
  first. The patch fixes replies, not cold initiation to absent peers.
- `/home` in the sandbox expires 63 days after last access, taking the node
  identity and binaries with it. Treat the node as disposable.

## Why stock Tailscale fails here

Three independent blockers:

- No `/dev/net/tun`, and no root usable for networking.
- No outbound UDP at all.
- The egress proxy returns 502 on HTTP Upgrade, so stock DERP over 443
  never completes its handshake.

On top of that, the VM freezes when idle. On resume, `CLOCK_REALTIME`
jumps forward while `CLOCK_MONOTONIC` stays frozen, leaving long-lived
TCP/H2 streams half-open until something kicks them.

## What works

### DERP over split-stream HTTP/2

A self-hosted `derper` runs behind Caddy on a small cloud VM and is added
to the tailnet ACL as derpMap Region 900 with `OmitDefaultRegions: false`,
so every other device keeps the stock DERPs. The relay is split into
paired GET/POST streams over plain HTTP/2 (`/derp/h2`), which passes the
egress proxy without HTTP Upgrade.

### A STUN responder is not optional

This was half the battle. `netcheck` measures DERP latency via STUN. With
`STUNPort: -1` in the derpMap, stock nodes measure blank latency for
Region 900 and refuse to home there even when it is preferred.
`stun-responder.py` is a minimal STUN responder listening on UDP 3478 on
the same cloud VM; set `STUNPort: 3478` in the derpMap node entry and
stock nodes home on Region 900 normally.

### The tailscaled patch

`tailscale-h2.patch` (285 lines, base in `BASE.txt`) touches four files,
also included verbatim under `files/`:

- `derp/derphttp/derph2.go` (new) and `derp/derphttp/derphttp_client.go`:
  select the split-stream H2 transport for Region 900.
- `wgengine/magicsock/derp.go`: clamp this node's home DERP to Region 900
  and redirect outbound writes for peers homed on stock DERPs through
  Region 900. Keeping the clamp local to the sandbox node avoids disabling
  stock DERPs tailnet-wide and hurting latency for other machines.
- `net/netcheck/netcheck.go`: skip latency probes for non-900 regions,
  which this node cannot reach anyway.

Filtering the derpMap alone does not achieve this; the redirect in
magicsock is what makes replies to stock-homed peers work.

### Userspace networking, Tailscale SSH, watchdog

The node runs with `--tun=userspace-networking` and
`tailscale set --ssh=true`. `tailscaled-ws-watchdog.py` wraps the daemon
(`PR_SET_CHILD_SUBREAPER` + `flock`), watches for `CLOCK_REALTIME`
drifting ahead of `CLOCK_MONOTONIC` after a freeze, and bounces the
stream so SSH recovers in about a second. `spark-session-init.sh` is the
session-start entry point that brings the node up and waits for the
Region 900 home.

Note: the watchdog checks for the sandbox node by tailnet IP (line 172,
redacted to `100.x.y.z` here). Set it to your node's address, or
parameterize it, before reusing the script.

### ACL

SSH access is scoped, not open. The relevant rule accepts SSH from the
owner's devices and a tagged home server to the tagged sandbox node, as
the sandbox user only:

```json
{
  "action": "accept",
  "src": ["tag:pi", "autogroup:member"],
  "dst": ["tag:ace"],
  "users": ["spark"]
}
```

## Measured behaviour

RTT through Region 900 is around 290 ms, down from roughly 834 ms over an
earlier tailcat-based path. Inbound SSH from a laptop homed on a stock
DERP works (the laptop initiates; replies return via Region 900), and SSH
is bidirectional with devices homed on Region 900.
