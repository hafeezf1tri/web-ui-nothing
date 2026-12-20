"""Generated data for --demo: same shape as real agent samples and API polls.

Edit HOSTS to preview a different homelab. All names here are made up.
"""
import math
import random
import time

KB, MB, GB = 1e3, 1e6, 1024 ** 3

# vmid: (type, name, cores, RAM in GB, behaviour, RAM in use 0..1)
HOSTS = [
    {"id": "host1", "label": "M5", "node": "m5", "cores": 16, "ram": 32, "temp": 46,
     "ip": "192.168.0.10", "cpu": "AMD Ryzen 7 5825U with Radeon Graphics", "guests": {
        "100": ("qemu", "amp-games", 8, 16, "game", 0.62),
        "101": ("lxc", "adguard", 1, 0.5, "idle", 0.31),
        "102": ("lxc", "reverse-proxy", 1, 0.5, "idle", 0.22),
        "103": ("lxc", "homelab-hud", 1, 0.5, "idle", 0.14),
        "104": ("lxc", "uptime-monitor", 1, 1, "idle", 0.27),
        "105": ("lxc", "home-automation", 2, 2, "idle", 0.48),
        "110": ("qemu", "test-vm", 4, 8, "stopped", 0),
    }},
    {"id": "host2", "label": "Media", "node": "media", "cores": 4, "ram": 16, "temp": 41,
     "ip": "192.168.0.11", "cpu": "Intel(R) N100", "guests": {
        "200": ("lxc", "jellyfin", 4, 6, "media", 0.44),
        "201": ("lxc", "file-share", 2, 2, "files", 0.35),
        "202": ("lxc", "downloads", 2, 2, "idle", 0.41),
        "203": ("lxc", "photo-library", 2, 4, "idle", 0.38),
    }},
]


class Guest:
    def __init__(self, vmid, spec, rnd):
        self.vmid, self.rnd = vmid, rnd
        self.type, self.name, self.cores, ram, self.kind, self.mem_level = spec
        self.mem_max = int(ram * GB)
        self.load = 0.0            # decaying CPU burst, in cores
        self.write = self.read = 0.0
        self.players = 5.0
        self.streams = 1
        self.next_event = 0.0
        self.phase = rnd.uniform(0, 60)
        self.uptime = rnd.randint(2, 40) * 86400 + rnd.randint(0, 86000)

    def step(self, t, backup):
        r = self.rnd
        net_in, net_out = r.uniform(.2, 3) * KB, r.uniform(.2, 3) * KB
        self.load *= 0.62
        self.write *= 0.45
        self.read *= 0.45
        if self.kind == "game":
            self.players = min(14, max(1, self.players + r.gauss(0, .12)))
            if r.random() < .07:                 # terrain generation, AI ticks
                self.load += r.uniform(.8, 3.6)
            if t > self.next_event:              # periodic world save
                self.next_event = t + r.uniform(40, 80)
                self.write += r.uniform(60, 190) * MB
                self.load += 1.4
            cpu = .7 + .13 * self.players + .18 * math.sin(t / 7) + abs(r.gauss(0, .22)) + self.load
            net_out = self.players * r.uniform(55, 95) * KB + self.load * 120 * KB
            net_in = self.players * r.uniform(9, 18) * KB
            self.mem_level += (.55 + .015 * self.players - self.mem_level) * .01
        elif self.kind == "media":
            if t > self.next_event:              # viewers come and go
                self.next_event = t + r.uniform(35, 90)
                self.streams = r.choice([0, 1, 1, 2, 3])
            cpu = .04 + abs(r.gauss(0, .02)) + self.load
            for i in range(self.streams):        # players fetch a segment every ~4 s
                if (t + i * 1.7 + self.phase) % 4 < 1.1:
                    net_out += r.uniform(7, 22) * MB
                    net_in += r.uniform(60, 160) * KB
                    self.read += r.uniform(8, 24) * MB
                    self.load += r.uniform(.1, .5)
        elif self.kind == "files":
            if r.random() < .02:
                self.load += r.uniform(.2, .6)
                self.write += r.uniform(10, 60) * MB
                net_in += r.uniform(10, 60) * MB
            cpu = .01 + abs(r.gauss(0, .01)) + self.load
        else:                                    # idle, with a cron-like blip
            if (t + self.phase) % 60 < 1:
                self.load += r.uniform(.05, .3)
                self.write += r.uniform(.1, 2) * MB
                net_in += r.uniform(5, 80) * KB
            cpu = .004 + abs(r.gauss(0, .006)) + self.load
        read = self.read
        if backup:
            read += r.uniform(90, 240) * MB
            cpu += r.uniform(.1, .3)
        return {
            "type": self.type, "cpu": round(min(self.cores, max(0, cpu)), 3),
            "cores": self.cores if self.type == "lxc" else None,
            "mem": int(self.mem_max * min(.97, self.mem_level + r.gauss(0, .0008))),
            "mem_max": self.mem_max if self.type == "lxc" else None,
            "net_in": round(net_in), "net_out": round(net_out),
            "disk_r": round(read), "disk_w": round(self.write + r.uniform(0, 12) * KB),
        }


class DemoHost:
    def __init__(self, spec, now):
        self.spec, self.rnd = spec, random.Random(spec["id"])
        self.guests = {v: Guest(v, g, self.rnd) for v, g in spec["guests"].items()}
        self.temp = spec["temp"]
        self.load = [1.0, 1.0, 1.0]
        self.weights = [self.rnd.uniform(.5, 1.5) for _ in range(spec["cores"])]
        self.born = now - 23.4 * 86400
        self.tasks, self.backup, self.serial = [], None, 0
        self.next_task = now - 240
        running = [v for v, g in self.guests.items() if g.kind != "stopped"]
        for ago, kind, target, secs, status in (
                (300, "vncproxy", running[0], 190, "OK"),
                (5400, "aptupdate", "", 6, "OK"),
                (9000, "vzstart", running[-1], 3, "OK"),
                (9060, "vzshutdown", running[-1], 8, "OK"),
                (64800, "vzdump", running[1], 95, "job errors"),
                (64900, "vzdump", running[0], 312, "OK"),
                (151000, "qmsnapshot" if self.guests[running[0]].type == "qemu" else "vzsnapshot",
                 running[0], 4, "OK")):
            start = now - 300 - ago
            self.add_task(kind, target, start, start + secs, status)

    def add_task(self, kind, target, start, end=None, status=None):
        self.serial += 1
        task = {"id": f"demo:{self.spec['id']}:{self.serial}", "type": kind, "target": target,
                "user": "root@pam", "start": int(start), "end": end and int(end), "status": status}
        self.tasks.append(task)
        return task

    def step(self, t):
        r = self.rnd
        if self.backup and t >= self.backup["until"]:
            fail = r.random() < .15
            self.backup["task"].update(end=int(t), status="job errors" if fail else "OK")
            self.backup = None
        if not self.backup and t >= self.next_task:
            self.next_task = t + r.uniform(50, 130)
            target = r.choice([v for v, g in self.guests.items() if g.kind != "stopped"])
            if r.random() < .5:
                secs = r.uniform(12, 30)
                self.backup = {"target": target, "until": t + secs,
                               "task": self.add_task("vzdump", target, t)}
            else:
                kind, target = r.choice([("vncproxy", target), ("aptupdate", ""), ("srvreload", "pveproxy")])
                self.add_task(kind, target, t, t + r.uniform(1, 5), "OK")
        guests = {v: g.step(t, bool(self.backup) and self.backup["target"] == v)
                  for v, g in self.guests.items() if g.kind != "stopped"}
        total = lambda k: sum(g[k] for g in guests.values())
        used = total("cpu") + .25 + abs(r.gauss(0, .08))
        n = self.spec["cores"]
        self.weights = [min(2.4, max(.15, w + r.gauss(0, .3))) for w in self.weights]
        scale = used / sum(self.weights)
        cores = [round(min(100, 100 * w * scale), 1) for w in self.weights]
        cpu = sum(cores) / n
        self.temp += (self.spec["temp"] + cpu * .42 - self.temp) * .12
        self.load = [a + (used - a) / k for a, k in zip(self.load, (20, 90, 260))]
        ram = self.spec["ram"] * GB
        return {"node": self.spec["node"], "guests": guests, "host": {
            "cpu": round(cpu, 1), "cores": cores, "mem": int(total("mem") + 1.9 * GB), "mem_max": int(ram),
            "load": [round(x, 2) for x in self.load], "temp": round(self.temp, 1),
            "net_in": total("net_in"), "net_out": total("net_out"),
            "disk_r": total("disk_r"), "disk_w": total("disk_w"), "uptime": int(t - self.born)}}

    def api(self, t):
        specs = {"ip": self.spec["ip"], "cpu": self.spec["cpu"], "sockets": 1, "threads": self.spec["cores"],
                 "kernel": "6.8.12-4-pve", "pve": ["8.3.0"], "boot": "efi",
                 "rootfs": [28 * GB, 94 * GB], "swap": [1 * GB, 8 * GB], "ksm": int(2.6 * GB), "iowait": .0005}
        return {"ok": True, "error": None, "specs": specs,
                "guests": {v: {"type": g.type, "name": g.name, "cores": g.cores, "mem_max": g.mem_max,
                               "status": "stopped" if g.kind == "stopped" else "running",
                               "uptime": 0 if g.kind == "stopped" else g.uptime,
                               "disk": (8 if g.type == "lxc" else 120) * GB,
                               "ip": None if g.kind == "stopped" else f"192.168.0.{v}"}
                           for v, g in self.guests.items()},
                "tasks": sorted((dict(x) for x in self.tasks), key=lambda x: -x["start"])[:50]}


def run(hub):
    now = time.time()
    hosts = [DemoHost(spec, now) for spec in HOSTS if spec["id"] in hub.hosts]
    for i in range(305, 0, -1):                  # start with a full history
        for h in hosts:
            hub.sample(h.spec["id"], h.step(now - i), now - i)
    while True:
        now += 1
        time.sleep(max(0, now - time.time()))
        for h in hosts:
            hub.sample(h.spec["id"], h.step(now), now)
            hub.link(h.spec["id"], True)
            hub.meta(h.spec["id"], **h.api(now))
