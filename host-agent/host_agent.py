#!/usr/bin/env python3
"""homelab-hud host agent: streams per-second Proxmox host and guest metrics.

Read-only by construction: it opens files under /proc, /sys and /dev/zvol for
reading and serves the result over HTTP. It runs no commands and writes nothing.
Standard library only; needs no root.

  GET /stream     Server-Sent Events, one JSON sample per interval
  GET /snapshot   the latest sample as JSON

Run `host_agent.py --check` first: it reports which counters exist on this host.
"""
import argparse
import ipaddress
import json
import os
import re
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CGROUP = "sys/fs/cgroup"
SECTOR = 512          # /sys/block/*/stat is always in 512-byte sectors
MAP_REFRESH = 15.0    # seconds between rescans of which volume belongs to whom
MAX_STREAMS = 8

# LVM escapes "-" in LV names as "--", so vm-101-disk-0 in VG "pve" is
# "pve-vm--101--disk--0". Anchoring the end skips "-cow"/"-real" helpers.
DM_NAME = re.compile(r"-(?:vm|base)--(\d+)--disk--\d+$")
ZVOL_NAME = re.compile(r"^(?:vm|base)-(\d+)-disk-\d+$")
ZFS_DATASET = re.compile(r"/(?:subvol|basevol)-(\d+)-disk-\d+$")
GUEST_NIC = re.compile(r"^(?:tap|veth)(\d+)i\d+$")
QEMU_SCOPE = re.compile(r"^(\d+)\.scope$")


def parse_kv(text):
    """Parse 'key value' lines, as in cpu.stat and memory.stat."""
    out = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def count_cpus(cpuset):
    """Count CPUs in a list such as '0-3,8'."""
    total = 0
    for part in (cpuset or "").strip().split(","):
        lo, _, hi = part.partition("-")
        if lo.isdigit():
            total += int(hi) - int(lo) + 1 if hi.isdigit() else 1
    return total


def add(values):
    """Sum, ignoring None; None when there is nothing to sum."""
    values = [v for v in values if v is not None]
    return sum(values) if values else None


class Collector:
    """Turns kernel counters into rates. `root` is overridable for tests."""

    def __init__(self, root="/"):
        self.root = root
        self.prev = {}
        self.cur = {}
        self.now = 0.0
        self.volumes = {}      # vmid -> block device names (LVM, zvol)
        self.datasets = {}     # vmid -> ZFS kstat files (container subvols)
        self.disks = []        # physical disks
        self.nics = set()      # physical network interfaces
        self.mapped_at = None
        self.temp_path = None

    # -- file access: anything missing or unreadable is None / [] -------------
    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def read(self, *parts):
        try:
            with open(self.path(*parts), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return None

    def read_int(self, *parts):
        text = (self.read(*parts) or "").strip()
        return int(text) if text.isdigit() else None

    def ls(self, *parts):
        try:
            return os.listdir(self.path(*parts))
        except OSError:
            return []

    # -- rates ----------------------------------------------------------------
    def rate(self, key, value):
        """Per-second change since the last sample.

        None on first sight, or when a counter went backwards (guest restarted).
        """
        if value is None:
            return None
        self.cur[key] = (self.now, value)
        before = self.prev.get(key)
        if before is None or value < before[1] or self.now <= before[0]:
            return None
        return (value - before[1]) / (self.now - before[0])

    # -- slow-changing topology -------------------------------------------------
    def refresh_map(self):
        volumes, datasets, disks = {}, {}, []
        for dev in self.ls("sys/block"):
            if dev.startswith("dm-"):
                m = DM_NAME.search((self.read("sys/block", dev, "dm/name") or "").strip())
                if m:
                    volumes.setdefault(m.group(1), []).append(dev)
            elif os.path.exists(self.path("sys/block", dev, "device")) \
                    and not re.match(r"nvme\d+c\d+", dev):     # hidden multipath legs
                disks.append(dev)
        for folder, _, names in os.walk(self.path("dev/zvol")):
            for name in names:
                m = ZVOL_NAME.match(name)
                if m:
                    real = os.path.realpath(os.path.join(folder, name))
                    volumes.setdefault(m.group(1), []).append(os.path.basename(real))
        for pool in self.ls("proc/spl/kstat/zfs"):
            for name in self.ls("proc/spl/kstat/zfs", pool):
                if name.startswith("objset-"):
                    rel = os.path.join("proc/spl/kstat/zfs", pool, name)
                    m = ZFS_DATASET.search(self.objset(rel).get("dataset_name", ""))
                    if m:
                        datasets.setdefault(m.group(1), []).append(rel)
        self.volumes, self.datasets, self.disks = volumes, datasets, sorted(disks)
        self.nics = {n for n in self.ls("sys/class/net")
                     if os.path.exists(self.path("sys/class/net", n, "device"))}
        self.temp_path = self.find_temp()
        self.mapped_at = self.now

    def objset(self, rel):
        rows = (line.split() for line in (self.read(rel) or "").splitlines())
        return {r[0]: r[2] for r in rows if len(r) == 3}

    def find_temp(self):
        """CPU package sensor: k10temp/zenpower on AMD, coretemp on Intel."""
        best = None
        for hw in self.ls("sys/class/hwmon"):
            base = os.path.join("sys/class/hwmon", hw)
            chip = (self.read(base, "name") or "").strip()
            if chip not in ("k10temp", "zenpower", "coretemp"):
                continue
            for f in sorted(self.ls(base)):
                if re.match(r"temp\d+_input$", f):
                    label = (self.read(base, f.replace("_input", "_label")) or "").strip()
                    score = 2 if label in ("Tctl", "Tdie", "Package id 0") else 1
                    if best is None or score > best[0]:
                        best = (score, os.path.join(base, f))
        return best and best[1]

    # -- disk sources ------------------------------------------------------------
    def block_rates(self, dev, key):
        f = (self.read("sys/block", dev, "stat") or "").split()
        if len(f) < 7:
            return None, None
        return (self.rate((key, dev, "r"), int(f[2]) * SECTOR),
                self.rate((key, dev, "w"), int(f[6]) * SECTOR))

    def guest_disk(self, vmid, cgroup):
        """Best available (read, write) bytes/s for one guest.

        Three sources can each see a guest's I/O, or miss it, depending on PVE
        version and storage type. Each is converted to a rate separately and the
        largest wins, so a blind source never hides a working one and nothing is
        counted twice.
        """
        found = []
        # 1. The guest's own volumes: exact, for LVM, LVM-thin and ZFS zvols.
        vols = [self.block_rates(d, "vol") for d in self.volumes.get(vmid, [])]
        if vols:
            found.append((add(v[0] for v in vols), add(v[1] for v in vols)))
        # 2. ZFS datasets: container subvols, which have no block device.
        sets = []
        for rel in self.datasets.get(vmid, []):
            o = self.objset(rel)
            if o.get("nread", "").isdigit() and o.get("nwritten", "").isdigit():
                sets.append((self.rate((rel, "r"), int(o["nread"])),
                             self.rate((rel, "w"), int(o["nwritten"]))))
        if sets:
            found.append((add(s[0] for s in sets), add(s[1] for s in sets)))
        # 3. cgroup io.stat. A stacked device (LVM on a disk) can list the same
        #    bytes once per layer, so take the busiest device, not the sum.
        devs = []
        for line in (self.read(cgroup, "io.stat") or "").splitlines():
            dev, *pairs = line.split()
            kv = dict(p.split("=", 1) for p in pairs if "=" in p)
            if kv.get("rbytes", "").isdigit() and kv.get("wbytes", "").isdigit():
                devs.append((self.rate((vmid, "io", dev, "r"), int(kv["rbytes"])),
                             self.rate((vmid, "io", dev, "w"), int(kv["wbytes"]))))
        if devs:
            found.append(tuple(max((d[i] for d in devs if d[i] is not None), default=None)
                               for i in (0, 1)))
        return tuple(max((f[i] for f in found if f[i] is not None), default=None)
                     for i in (0, 1))

    # -- guests --------------------------------------------------------------------
    def guest_dirs(self):
        for name in self.ls(CGROUP, "qemu.slice"):
            m = QEMU_SCOPE.match(name)
            if m:
                yield m.group(1), "qemu", f"{CGROUP}/qemu.slice/{name}"
        for name in self.ls(CGROUP, "lxc"):
            if name.isdigit():
                yield name, "lxc", f"{CGROUP}/lxc/{name}"

    def guest(self, vmid, kind, cg, nics):
        usec = parse_kv(self.read(cg, "cpu.stat")).get("usage_usec")
        cpu = self.rate((vmid, "cpu"), usec)
        mem = self.read_int(cg, "memory.current")
        if mem is not None:
            # Reclaimable page cache is not really "used".
            cache = parse_kv(self.read(cg, "memory.stat")).get("inactive_file", 0)
            mem = max(0, mem - cache)
        cores = None
        if kind == "lxc":   # a VM's core count is not in its cgroup; the API has it
            cores = count_cpus(self.read(cg, "cpuset.cpus.effective")) or None
            quota = (self.read(cg, "cpu.max") or "").split()
            if len(quota) == 2 and quota[0].isdigit():
                limit = int(quota[0]) / int(quota[1])
                cores = min(cores, limit) if cores else limit
        read, write = self.guest_disk(vmid, cg)
        return {
            "type": kind,
            "cpu": None if cpu is None else cpu / 1e6,      # cores in use
            "cores": cores,
            "mem": mem,
            "mem_max": self.read_int(cg, "memory.max"),     # None when "max"
            # The host's side of the cable is mirrored: what the host transmits
            # into tap/veth is what the guest receives.
            "net_in": add(n["tx"] for n in nics),
            "net_out": add(n["rx"] for n in nics),
            "disk_r": read,
            "disk_w": write,
        }

    # -- host ------------------------------------------------------------------------
    def cpu_percent(self):
        """{'cpu': %, 'cpu0': %, ...} from /proc/stat."""
        out = {}
        for line in (self.read("proc/stat") or "").splitlines():
            if not line.startswith("cpu"):
                break
            name, *vals = line.split()
            # user nice system idle iowait irq softirq steal; the guest fields
            # after these are already included in user and nice.
            vals = [int(v) for v in vals[:8]]
            total, idle = sum(vals), vals[3] + vals[4]
            self.cur[("stat", name)] = (total, idle)
            before = self.prev.get(("stat", name))
            if before and total > before[0]:
                busy = 1 - (idle - before[1]) / (total - before[0])
                out[name] = round(min(1, max(0, busy)) * 100, 1)
        return out

    def net_rates(self):
        out = {}
        for line in (self.read("proc/net/dev") or "").splitlines():
            name, sep, rest = line.partition(":")
            f = rest.split()
            if sep and len(f) >= 9:
                name = name.strip()
                out[name] = {"rx": self.rate(("net", name, "rx"), int(f[0])),
                             "tx": self.rate(("net", name, "tx"), int(f[8]))}
        return out

    def sample(self, now=None):
        self.now = time.monotonic() if now is None else now
        self.cur = {}
        if self.mapped_at is None or self.now - self.mapped_at >= MAP_REFRESH:
            self.refresh_map()

        cpu = self.cpu_percent()
        net = self.net_rates()
        mem = parse_kv((self.read("proc/meminfo") or "").replace(":", "").replace(" kB", ""))
        load = (self.read("proc/loadavg") or "").split()[:3]
        disks = [self.block_rates(d, "disk") for d in self.disks]
        temp = self.read_int(self.temp_path) if self.temp_path else None
        uptime = (self.read("proc/uptime") or "0").split()[0]
        total = mem.get("MemTotal", 0) * 1024

        nics = {}
        for name, r in net.items():
            m = GUEST_NIC.match(name)
            if m:
                nics.setdefault(m.group(1), []).append(r)

        out = {
            "node": socket.gethostname().split(".")[0],
            "host": {
                "cpu": cpu.pop("cpu", None),
                "cores": [cpu[k] for k in sorted(cpu, key=lambda k: int(k[3:]))],
                "mem": total - mem.get("MemAvailable", 0) * 1024,
                "mem_max": total,
                "load": [float(x) for x in load],
                "temp": None if temp is None else temp / 1000,
                "net_in": add(net[n]["rx"] for n in self.nics if n in net),
                "net_out": add(net[n]["tx"] for n in self.nics if n in net),
                "disk_r": add(d[0] for d in disks),
                "disk_w": add(d[1] for d in disks),
                "uptime": int(float(uptime)),
            },
            "guests": {vmid: self.guest(vmid, kind, cg, nics.get(vmid, []))
                       for vmid, kind, cg in self.guest_dirs()},
        }
        self.prev = self.cur
        return rounded(out)


def rounded(x):
    if isinstance(x, float):
        return round(x, 3) if abs(x) < 1000 else round(x)
    if isinstance(x, dict):
        return {k: rounded(v) for k, v in x.items()}
    if isinstance(x, list):
        return [rounded(v) for v in x]
    return x


class Feed:
    """Holds the latest sample and wakes every waiting stream."""

    def __init__(self):
        self.cond = threading.Condition()
        self.seq = 0
        self.data = None

    def publish(self, data):
        with self.cond:
            self.seq, self.data = self.seq + 1, data
            self.cond.notify_all()

    def wait(self, seen, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.seq != seen, timeout)
            return self.seq, self.data


def run_sampler(collector, feed, interval):
    due = time.monotonic()
    while True:
        try:
            feed.publish(json.dumps(collector.sample(), separators=(",", ":")))
        except Exception as e:     # one odd file must not stop the stream
            print(f"sample failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        due += interval
        delay = due - time.monotonic()
        if delay < 0:              # fell behind (host suspended): do not catch up
            due, delay = time.monotonic(), 0
        time.sleep(delay)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, feed, allow):
        self.feed, self.allow = feed, allow
        self.slots = threading.BoundedSemaphore(MAX_STREAMS)
        super().__init__(addr, Handler)

    def verify_request(self, request, client_address):
        ip = ipaddress.ip_address(client_address[0])
        return any(ip in net for net in self.allow)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):     # OSError: client left
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = "homelab-hud-agent"
    sys_version = ""

    def do_GET(self):
        if self.path == "/snapshot":
            _, data = self.server.feed.wait(0, 3)
            self.reply(200 if data else 503, data or '{"error":"no sample yet"}')
        elif self.path == "/stream":
            if not self.server.slots.acquire(blocking=False):
                return self.reply(503, '{"error":"too many streams"}')
            try:
                self.stream()
            finally:
                self.server.slots.release()
        else:
            self.reply(404, '{"error":"try /stream or /snapshot"}')

    def reply(self, code, body):
        body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def stream(self):
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        seen = 0
        while True:
            seq, data = self.server.feed.wait(seen, 10)
            self.wfile.write(b": ping\n\n" if seq == seen else f"data: {data}\n\n".encode())
            seen = seq

    def log_message(self, *args):
        pass


def check(c):
    """Print what this host exposes. Returns an exit code."""
    def line(ok, what, note=""):
        mark = {True: "ok  ", False: "FAIL", None: "--  "}[ok]
        print(f"[{mark}] {what}{': ' + note if note else ''}")

    v2 = c.read(CGROUP, "cgroup.controllers") is not None
    line(v2, "cgroup v2 at /sys/fs/cgroup",
         "" if v2 else "not found; cgroup v1 hosts are not supported")
    for f in ("stat", "meminfo", "loadavg", "net/dev"):
        line(c.read("proc", f) is not None, f"/proc/{f}")
    c.sample()
    time.sleep(1)
    s = c.sample()
    line(bool(c.nics) or None, "physical NICs", ", ".join(sorted(c.nics)) or "none found")
    line(bool(c.disks) or None, "physical disks", ", ".join(c.disks) or "none found")
    line(bool(c.temp_path) or None, "CPU temperature",
         f"{s['host']['temp']} C" if c.temp_path else "no k10temp/zenpower/coretemp sensor (optional)")
    dirs = sorted(c.guest_dirs(), key=lambda g: int(g[0]))
    line(bool(dirs) or None, "running guests", str(len(dirs)))
    ok = v2
    nics = c.net_rates()
    for vmid, kind, cg in dirs:
        missing = [f for f in ("cpu.stat", "memory.current") if c.read(cg, f) is None]
        ok = ok and not missing
        ports = [n for n in nics if (m := GUEST_NIC.match(n)) and m.group(1) == vmid]
        disk = [n for n, has in (("volumes " + "+".join(c.volumes.get(vmid, [])), vmid in c.volumes),
                                 ("ZFS dataset", vmid in c.datasets),
                                 ("io.stat", bool(c.read(cg, "io.stat")))) if has]
        line(not missing, f"{'VM' if kind == 'qemu' else 'CT'} {vmid}  /{cg}",
             ("missing " + ", ".join(missing) + "; " if missing else "")
             + f"net {'+'.join(ports) or 'none'}; disk {', '.join(disk) or 'no source, will show as unavailable'}")
    print("\nOK: the agent will work here." if ok else "\nProblems found, see FAIL above.")
    return 0 if ok else 1


def main():
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--check", action="store_true", help="report available counters and exit")
    p.add_argument("--listen", default=env("AGENT_LISTEN", "0.0.0.0:9101"), help="address:port")
    p.add_argument("--allow", default=env("AGENT_ALLOW", "127.0.0.0/8,192.168.0.0/24"),
                   help="comma-separated networks allowed to connect")
    p.add_argument("--interval", type=float, default=float(env("AGENT_INTERVAL", "1")))
    p.add_argument("--root", default="/", help="read /proc and /sys under this path (testing)")
    a = p.parse_args()

    collector = Collector(a.root)
    if a.check:
        sys.exit(check(collector))
    host, _, port = a.listen.rpartition(":")
    allow = [ipaddress.ip_network(n.strip()) for n in a.allow.split(",") if n.strip()]
    interval = min(2.0, max(0.5, a.interval))
    feed = Feed()
    server = Server((host, int(port)), feed, allow)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    threading.Thread(target=run_sampler, args=(collector, feed, interval), daemon=True).start()
    print(f"listening on {a.listen}, every {interval:g}s, allowing {a.allow}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
