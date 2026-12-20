# homelab-hud

A full-screen, per-second dashboard for a Proxmox homelab. Python standard
library and plain HTML/CSS/JS: nothing to install, nothing to build.

```
Proxmox host 1 ── host-agent :9101 ─┐  1 s samples
Proxmox host 2 ── host-agent :9101 ─┼─► hud-server :8080 ──► browser
Proxmox API (both hosts) :8006 ─────┘   (its own LXC)        one live stream
                     names, uptime, tasks every 20 s
```

## See it now: demo mode

No Proxmox needed; works on Windows, macOS or Linux with Python 3.9+:

    python hud-server/hud_server.py --demo

Use `--demo 1` to preview a single host. Open <http://localhost:8080>. Edit the files in `hud-server/static/` and reload
to see changes. The fake guests are listed at the top of `hud-server/demo.py`.

- **Full screen:** F11, or the button. The pointer hides after 4 seconds.
- **History:** 1, 2 or 5 minutes. Five minutes are always kept, so reloading the
  page does not lose them.
- **Look back:** point at a graph, or focus a card and use the arrow keys. The
  card's numbers change to that moment.
- **Colours:** the variables at the top of `style.css`.
- **Weak GPU:** add `?fps=30` to the address.

## Install

You need each Proxmox host's LAN address and a free address for the LXC. The
examples use `192.168.0.10`, `192.168.0.11` and `192.168.0.50`. Run everything
as root.

### 1. Host agent, on each Proxmox host

Get the code and check what the agent can read. The check changes nothing:

    apt install -y git
    git clone https://github.com/hafeezf1tri/web-ui-nothing.git
    cd web-ui-nothing/host-agent
    python3 host_agent.py --check

Each running guest should be listed as `ok`, with its network ports and disk
source. If it ends with `OK`, install it:

    mkdir -p /opt/homelab-hud /etc/homelab-hud
    cp host_agent.py /opt/homelab-hud/
    cp host-agent.env.example /etc/homelab-hud/agent.env
    cp homelab-hud-agent.service /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now homelab-hud-agent

Test it from any machine on the LAN: `curl http://192.168.0.10:9101/snapshot`

### 2. Read-only API token, on each Proxmox host

The hosts are not clustered, so each needs its own:

    pveum user add hud@pve --comment "homelab-hud, read-only"
    pveum acl modify / --users hud@pve --roles PVEAuditor
    pveum user token add hud@pve dash --privsep 0

Save the `value` it prints; it is shown only once. You paste it into the
hud-server's settings in step 3, as `hud@pve!dash=<value>`. `--privsep 0` gives the token
the same rights as `hud@pve`, which has only PVEAuditor and no password.

This step is manual because the agent never changes anything on the host. You can
skip it at first: the graphs work without a token, but guests show as "VM 100"
instead of their names, the activity log is empty, and VM CPU is shown as a share
of the whole host. If you skip it, delete the `API`, `TOKEN` and `CA` lines from
`hud-server.env` in step 3.

### 3. hud-server, in an Ubuntu 24.04 LXC

Create an **unprivileged** container: 1 core, 512 MB RAM, 4 GB disk and a fixed
address. Keep **nesting** enabled (the default); systemd's sandboxing needs it on
Ubuntu 24.04. Then, in the container:

    apt update && apt install -y git
    git clone https://github.com/hafeezf1tri/web-ui-nothing.git
    cd web-ui-nothing/hud-server
    mkdir -p /opt/homelab-hud /etc/homelab-hud
    cp -r hud_server.py demo.py static /opt/homelab-hud/
    install -m 600 hud-server.env.example /etc/homelab-hud/hud-server.env
    cp homelab-hud.service /etc/systemd/system/

Copy `/etc/pve/pve-root-ca.pem` from each Proxmox host to
`/etc/homelab-hud/host1-ca.pem` and `host2-ca.pem` in the container. These are
public certificates, not keys; they let the server verify who it sends the token to.

    chmod 644 /etc/homelab-hud/*-ca.pem
    nano /etc/homelab-hud/hud-server.env      # addresses and tokens (delete HOST lines you don't use)
    systemctl daemon-reload
    systemctl enable --now homelab-hud

Open `http://192.168.0.50:8080` and press F11.

### 4. Tighten access

On each Proxmox host, set `AGENT_ALLOW=127.0.0.0/8,192.168.0.50/32` in
`/etc/homelab-hud/agent.env` and run `systemctl restart homelab-hud-agent`. Only
the hud-server can then read the agent.

The dashboard has no login: anyone on `192.168.0.0/24` can view it. Narrow
`HUD_ALLOW` to change that, and do not forward port 8080 on your router.

**Never put real tokens in this repository.** They belong only in
`/etc/homelab-hud/hud-server.env` in the LXC, which is outside the cloned folder.

## Update

Run `git pull` in the cloned folder, then copy the program files again. Your
settings in `/etc/homelab-hud/` are not touched.

On a Proxmox host, in `host-agent/`:

    cp host_agent.py /opt/homelab-hud/
    systemctl restart homelab-hud-agent

In the LXC, in `hud-server/`:

    cp -r hud_server.py demo.py static /opt/homelab-hud/
    systemctl restart homelab-hud

### Automatic updates for the dashboard (optional)

The LXC can check GitHub every 5 minutes and install what it finds on `main`. If
a new version does not stay running, it goes back to the previous one. Open pages
reload themselves. In the LXC, in `hud-server/auto-update/`:

    install -m 755 homelab-hud-update /usr/local/sbin/
    cp homelab-hud-update.service homelab-hud-update.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now homelab-hud-update.timer

It expects the clone in `/root/web-ui-nothing`. Check on it with
`journalctl -u homelab-hud-update`, update right now with
`systemctl start homelab-hud-update`, or turn it off with
`systemctl disable --now homelab-hud-update.timer`.

Anyone who can push to the repository can then run code in this container, so
protect the GitHub account with two-factor login. Keep updating the Proxmox hosts
by hand for the same reason. Changes to the systemd units also need a manual copy.

## Add a new host

1. Do steps 1 and 2 on the new host.
2. Copy its `pve-root-ca.pem` to the LXC as `/etc/homelab-hud/host3-ca.pem`, and
   `chmod 644` it.
3. Add a `HOST3_...` block to `hud-server.env`, using the next number with no gaps.
4. `systemctl restart homelab-hud`

The layout adjusts itself. Three hosts fit a 1080p screen; with more, it scrolls.

## Reading the numbers

- **Guest CPU** is the share of the cores that guest was given, not of the host.
- **VM RAM** is what the VM occupies on the host. Guests rarely hand memory back,
  so it often sits near the limit and will differ from what the guest reports.
  Container RAM excludes reclaimable file cache.
- **Falling code** shows the host's CPU threads, one numbered lane each. A lane
  fills from the bottom with that thread's load, and busy threads rain faster.
- **Network** is from the guest's point of view: `↑` sent is above the line, `↓`
  received below. For disks, reads are above and writes below. `±` is the scale at
  the graph's edge.
- **Host bars** turn amber above 80% and red above 92%. Container RAM does the same;
  VM RAM does not, because it normally sits near the limit.
- **Addresses:** containers are found automatically. Proxmox does not give a
  read-only token the addresses of VMs, so list those yourself in
  `hud-server.env`: `HOST1_GUEST_IPS=100=192.168.0.20,103=192.168.0.21`
- **Specs** (CPU, versions, swap, root disk, IO delay, KSM) come from the Proxmox
  API, so they refresh every 20 seconds rather than every second.
- **Host network** counts physical ports only, so guest-to-guest traffic is not in it.
- **Containers on ZFS:** disk reads include those served from ZFS's memory cache.

## Where this differs from the original plan

- **VM disk does not rely on `io.stat`.** Proxmox 8 usually does not create that
  file for VMs, and turning it on means changing a host setting. The agent reads
  the counters of the guest's own LVM or ZFS volumes instead, then ZFS dataset
  counters, then `io.stat`. VM disks stored as files (qcow2 on a directory) have
  no such source and show `–`.
- **`io.stat` devices are not added up.** With LVM on a disk, the same bytes can
  be listed for both layers, so the busiest device is used.
- **All of a guest's network ports count**, not only `i0`.
- **The display runs about 1.25 s behind**, so motion is drawn between two real
  samples instead of guessed.

## Troubleshooting

| You see | Check |
|---|---|
| Agent: connection refused | `systemctl status homelab-hud-agent` on that host |
| Agent: connection dropped | `AGENT_ALLOW` must include the LXC's address |
| API: HTTP 401 | The token, including the `hud@pve!dash=` part |
| API: certificate not trusted | The `CA` file is from that host, and `API` uses an address in its certificate |
| API: token sees no node, or an empty activity log | The PVEAuditor role is on `/` |
| Service fails with `226/NAMESPACE` | Enable nesting on the LXC |

Logs: `journalctl -u homelab-hud-agent` or `journalctl -u homelab-hud`.

## Layout

    host-agent/   host_agent.py, systemd unit, example env
    hud-server/   hud_server.py, demo.py, static/, systemd unit, example env
    tests/        python -m unittest discover -s tests
