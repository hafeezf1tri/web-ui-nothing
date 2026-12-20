#!/usr/bin/env python3
"""homelab-hud server: merges host agents and the Proxmox API into one stream.

  GET /           the dashboard
  GET /events     one merged Server-Sent Events stream
  GET /snapshot   current state as JSON (no history)

`--demo` runs on generated data, with no agents and no Proxmox needed.
Standard library only. Configuration: see hud-server.env.example.
"""
import argparse
import collections
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

HISTORY = 310            # samples kept per host: 5 minutes plus a margin
AGENT_TIMEOUT = 5        # seconds of silence before an agent counts as lost
MAX_CLIENTS = 16
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/style.css": ("style.css", "text/css; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8")}


def build_id():
    """Changes when the frontend does, so open pages know to reload."""
    h = hashlib.sha256()
    for name, _ in FILES.values():
        with open(os.path.join(STATIC, name), "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:12]


def dumps(x):
    return json.dumps(x, separators=(",", ":"))


class Host:
    def __init__(self, hid, label):
        self.id, self.label = hid, label
        self.history = collections.deque(maxlen=HISTORY)   # sample JSON strings
        self.link = {"ok": False, "error": "waiting for first sample"}
        self.node = None         # Proxmox node name, reported by the agent
        # ok is None until the API has been tried.
        self.meta = {"ok": None, "error": None, "guests": {}, "tasks": [], "specs": {}}


class Hub:
    """Shared state plus the connected browsers. One lock covers both, so a new
    browser gets its history and then every later event, with no gap or repeat."""

    def __init__(self, hosts, demo=False):
        self.hosts = {h.id: h for h in hosts}
        self.demo = demo
        self.build = build_id()
        self.lock = threading.Lock()
        self.clients = set()

    def _publish(self, event, text):
        message = f"event: {event}\ndata: {text}\n\n".encode()
        for q in list(self.clients):
            try:
                q.put_nowait(message)
            except queue.Full:               # stalled browser: it will reconnect
                self.clients.discard(q)

    def sample(self, hid, data, t=None):
        host = self.hosts[hid]
        # Stamped on arrival, so the two nodes' clocks need not agree.
        t = int((t or time.time()) * 1000)
        text = dumps({"h": hid, "t": t, "host": data["host"], "guests": data["guests"]})
        with self.lock:
            host.node = data.get("node") or host.node
            host.history.append(text)
            self._publish("sample", text)

    def link(self, hid, ok, error=None):
        with self.lock:
            new = {"ok": ok, "error": error}
            if self.hosts[hid].link != new:
                self.hosts[hid].link = new
                self._publish("link", dumps({"h": hid, **new}))

    def meta(self, hid, **changes):
        with self.lock:
            host = self.hosts[hid]
            new = {**host.meta, **changes}
            if new != host.meta:
                host.meta = new
                self._publish("meta", dumps({"h": hid, **new}))

    def subscribe(self):
        """(queue, hello message), or None when full."""
        with self.lock:
            if len(self.clients) >= MAX_CLIENTS:
                return None
            hosts = ",".join(
                '{"id":%s,"label":%s,"link":%s,"meta":%s,"history":[%s]}' % (
                    dumps(h.id), dumps(h.label), dumps(h.link), dumps(h.meta),
                    ",".join(h.history)) for h in self.hosts.values())
            hello = 'event: hello\ndata: {"now":%d,"build":%s,"demo":%s,"hosts":[%s]}\n\n' % (
                time.time() * 1000, dumps(self.build), dumps(self.demo), hosts)
            q = queue.Queue(maxsize=240)
            self.clients.add(q)
            return q, hello.encode()

    def unsubscribe(self, q):
        with self.lock:
            self.clients.discard(q)

    def snapshot(self):
        with self.lock:
            return dumps({"demo": self.demo, "hosts": [
                {"id": h.id, "label": h.label, "node": h.node, "link": h.link, "meta": h.meta,
                 "sample": json.loads(h.history[-1]) if h.history else None}
                for h in self.hosts.values()]})


# -- inputs ---------------------------------------------------------------------

def reason(e):
    """A short explanation of a connection problem, for the status bar."""
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, Exception):
        e = e.reason
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"certificate not trusted ({e.verify_message})"
    for kind, message in ((ConnectionRefusedError, "connection refused"),
                          (ConnectionResetError, "connection dropped, check the allow list"),
                          (TimeoutError, "no reply"), (socket.gaierror, "host name not found")):
        if isinstance(e, kind):
            return message
    return getattr(e, "strerror", None) or str(e) or type(e).__name__


def follow_agent(hub, hid, url):
    """Read one agent's stream for ever, reconnecting when it drops."""
    u = urlsplit(url)
    while True:
        conn = http.client.HTTPConnection(u.hostname, u.port or 9101, timeout=AGENT_TIMEOUT)
        try:
            conn.request("GET", "/stream")
            r = conn.getresponse()
            if r.status != 200:
                raise OSError(f"HTTP {r.status}")
            while True:
                line = r.readline()
                if not line:
                    raise OSError("stream closed")
                if line.startswith(b"data: "):
                    hub.sample(hid, json.loads(line[6:]))
                    hub.link(hid, True)
        except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
            hub.link(hid, False, reason(e))
        finally:
            conn.close()
        time.sleep(2)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):      # never carry the token elsewhere
        return None


class ProxmoxAPI:
    def __init__(self, base, token, ca=None):
        if urlsplit(base).scheme != "https":
            raise ValueError("the API URL must start with https://")
        self.base, self.token = base.rstrip("/"), token
        ctx = ssl.create_default_context(cafile=ca or None)
        # Python 3.13+ turns on strict X.509 checks that some private CAs fail.
        # The chain and the host name are still verified.
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect, urllib.request.HTTPSHandler(context=ctx))

    def get(self, path):
        req = urllib.request.Request(f"{self.base}/api2/json{path}",
                                     headers={"Authorization": f"PVEAPIToken={self.token}"})
        with self.opener.open(req, timeout=10) as r:
            return json.load(r)["data"]


def host_specs(status):
    """The parts of /nodes/<node>/status worth showing."""
    cpu = status.get("cpuinfo") or {}
    pair = lambda k: [status[k].get("used"), status[k].get("total")] if status.get(k) else None
    return {"cpu": cpu.get("model"), "sockets": cpu.get("sockets"), "threads": cpu.get("cpus"),
            "kernel": (status.get("current-kernel") or {}).get("release"),
            "pve": (status.get("pveversion") or "").split("/")[1:2],
            "boot": (status.get("boot-info") or {}).get("mode"),
            "rootfs": pair("rootfs"), "swap": pair("swap"),
            "ksm": (status.get("ksm") or {}).get("shared"), "iowait": status.get("wait")}


def container_ip(api, node, vmid):
    for nic in api.get(f"/nodes/{node}/lxc/{vmid}/interfaces") or []:
        if nic.get("name") != "lo" and nic.get("inet"):
            return nic["inet"].split("/")[0]
    return None


def poll_once(api, node, ips=None):
    """(guests, tasks, specs) for one node. `node` may be None on a standalone
    host. `ips` are addresses given in the settings, by guest ID."""
    resources = api.get("/cluster/resources")
    if not node:
        node = next((r["node"] for r in resources if r.get("type") == "node"), None)
    if not node:
        raise ValueError("token sees no node: check the PVEAuditor permission on /")
    guests = {
        str(r["vmid"]): {"type": r["type"], "name": r.get("name") or str(r["vmid"]),
                         "status": r.get("status", "unknown"), "uptime": r.get("uptime", 0),
                         "cores": r.get("maxcpu"), "mem_max": r.get("maxmem"),
                         "disk": r.get("maxdisk"), "ip": (ips or {}).get(str(r["vmid"]))}
        for r in resources
        if r.get("type") in ("qemu", "lxc") and r.get("node") == node and not r.get("template")}
    path = quote(node, safe="")
    for vmid, g in guests.items():
        # Proxmox shows a VM's address only to tokens that can do more than read.
        if g["type"] == "lxc" and g["status"] == "running" and not g["ip"]:
            try:
                g["ip"] = container_ip(api, path, vmid)
            except urllib.error.HTTPError:
                pass             # stopped since the list was made
    try:
        specs = host_specs(api.get(f"/nodes/{path}/status"))
    except urllib.error.HTTPError:
        specs = {}
    tasks = [{"id": t["upid"], "type": t["type"], "target": t.get("id") or "", "user": t.get("user", ""),
              "start": t["starttime"], "end": t.get("endtime"), "status": t.get("status")}
             for t in api.get(f"/nodes/{path}/tasks?source=all&limit=50")]
    tasks.sort(key=lambda t: -t["start"])
    return guests, tasks, specs


def follow_api(hub, hid, api, node, ips, interval):
    while True:
        try:
            guests, tasks, specs = poll_once(api, node or hub.hosts[hid].node, ips)
            hub.meta(hid, ok=True, error=None, guests=guests, tasks=tasks,
                     specs={**hub.hosts[hid].meta["specs"], **specs})
        except urllib.error.HTTPError as e:
            hub.meta(hid, ok=False, error=f"HTTP {e.code}" + (
                " (token rejected)" if e.code == 401 else " (no permission)" if e.code == 403 else ""))
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                http.client.HTTPException) as e:
            hub.meta(hid, ok=False, error=reason(e))
        time.sleep(interval)


# -- web server -------------------------------------------------------------------

class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, hub, allow):
        self.hub, self.allow = hub, allow
        super().__init__(addr, Handler)

    def verify_request(self, request, client_address):
        ip = ipaddress.ip_address(client_address[0])
        return any(ip in net for net in self.allow)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):     # OSError: browser left
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    timeout = 20
    server_version = "homelab-hud"
    sys_version = ""

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/events":
            self.events()
        elif path == "/snapshot":
            self.reply(200, self.server.hub.snapshot().encode(), "application/json")
        elif path in FILES:       # a fixed list, so no request can reach other files
            name, kind = FILES[path]
            with open(os.path.join(STATIC, name), "rb") as f:
                self.reply(200, f.read(), kind)
        else:
            self.reply(404, b"not found\n", "text/plain")

    def reply(self, code, body, kind):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def events(self):
        sub = self.server.hub.subscribe()
        if sub is None:
            return self.reply(503, b"too many viewers\n", "text/plain")
        q, hello = sub
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(hello)
            while q in self.server.hub.clients:
                try:
                    self.wfile.write(q.get(timeout=10))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
        finally:
            self.server.hub.unsubscribe(q)

    def log_message(self, *args):
        pass


# -- configuration --------------------------------------------------------------------

def load_env_file(path):
    """For running by hand; under systemd, EnvironmentFile= does this."""
    if os.name == "posix" and os.stat(path).st_mode & 0o077:
        sys.exit(f"{path} holds API tokens: run chmod 600 on it first")
    with open(path, encoding="utf-8") as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def parse_ips(text):
    """'100=192.168.0.20, 103=192.168.0.21' -> {'100': '192.168.0.20', ...}"""
    pairs = (p.split("=", 1) for p in text.split(",") if "=" in p)
    return {vmid.strip(): ip.strip() for vmid, ip in pairs}


def host_configs(env):
    """HOST1_*, HOST2_*, ... up to the first number without an AGENT."""
    n = 1
    while env.get(f"HOST{n}_AGENT"):
        get = lambda k: env.get(f"HOST{n}_{k}", "").strip()
        yield {"id": f"host{n}", "label": get("LABEL") or f"Host {n}", "agent": get("AGENT"),
               "api": get("API"), "token": get("TOKEN"), "ca": get("CA"), "node": get("NODE"),
               "ips": parse_ips(get("GUEST_IPS"))}
        n += 1


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--demo", nargs="?", const=2, type=int, choices=(1, 2), metavar="HOSTS",
                   help="show generated data for 1 or 2 hosts (default 2)")
    p.add_argument("--env", metavar="FILE", help="read settings from this file")
    p.add_argument("--listen", metavar="ADDR:PORT")
    a = p.parse_args()
    if a.env:
        load_env_file(a.env)
    env = os.environ
    listen = a.listen or env.get("HUD_LISTEN") or ("127.0.0.1:8080" if a.demo else "0.0.0.0:8080")
    allow = [ipaddress.ip_network(n.strip())
             for n in env.get("HUD_ALLOW", "127.0.0.0/8,192.168.0.0/24").split(",") if n.strip()]
    threads = []

    if a.demo:
        import demo
        hub = Hub([Host(h["id"], h["label"]) for h in demo.HOSTS[:a.demo]], demo=True)
        threads.append((demo.run, (hub,)))
    else:
        configs = list(host_configs(env))
        if not configs:
            sys.exit("No hosts configured. Set HOST1_AGENT (see hud-server.env.example) or use --demo.")
        hub = Hub([Host(c["id"], c["label"]) for c in configs])
        interval = min(300.0, max(5.0, float(env.get("HUD_API_INTERVAL") or 20)))
        for c in configs:
            hub.meta(c["id"], specs={"ip": urlsplit(c["agent"]).hostname})
            threads.append((follow_agent, (hub, c["id"], c["agent"])))
            if c["api"] and c["token"]:
                try:
                    api = ProxmoxAPI(c["api"], c["token"], c["ca"])
                except (OSError, ValueError) as e:
                    sys.exit(f"{c['label']}: cannot set up the API client ({c['ca'] or c['api']}): {e}")
                threads.append((follow_api, (hub, c["id"], api, c["node"], c["ips"], interval)))
            else:
                hub.meta(c["id"], ok=False, error="not configured")

    host, _, port = listen.rpartition(":")
    server = Server((host, int(port)), hub, allow)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    for target, args in threads:
        threading.Thread(target=target, args=args, daemon=True).start()
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0", "") else host
    print(f"homelab-hud{' (demo)' if a.demo else ''} on http://{shown}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
