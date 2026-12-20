import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hud-server"))
import demo
import hud_server as hud

SAMPLE = {"node": "pve", "host": {"cpu": 1.0, "cores": [1.0]}, "guests": {}}


class FakeAPI:
    def get(self, path):
        if path == "/cluster/resources":
            return [
                {"type": "node", "node": "pve"},
                {"type": "qemu", "node": "pve", "vmid": 100, "name": "games", "status": "running",
                 "maxcpu": 8, "maxmem": 100, "uptime": 5, "template": 0},
                {"type": "qemu", "node": "pve", "vmid": 900, "name": "tpl", "template": 1},
                {"type": "lxc", "node": "other", "vmid": 101, "name": "elsewhere"},
                {"type": "storage", "node": "pve"}]
        assert path == "/nodes/pve/tasks?source=all&limit=50", path
        return [{"upid": "a", "type": "vzdump", "id": "100", "user": "root@pam", "starttime": 1, "endtime": 2, "status": "OK"},
                {"upid": "b", "type": "qmstart", "id": "100", "user": "root@pam", "starttime": 9}]


class ServerTest(unittest.TestCase):
    def test_poll(self):
        guests, tasks = hud.poll_once(FakeAPI(), None)
        self.assertEqual(list(guests), ["100"])
        self.assertEqual(guests["100"]["cores"], 8)
        self.assertEqual([t["id"] for t in tasks], ["b", "a"])
        self.assertIsNone(tasks[0]["end"])

    def test_host_configs(self):
        env = {"HOST1_AGENT": "http://a", "HOST2_AGENT": "http://b", "HOST2_LABEL": "Two", "HOST4_AGENT": "x"}
        self.assertEqual([(c["id"], c["label"]) for c in hud.host_configs(env)],
                         [("host1", "Host 1"), ("host2", "Two")])

    def test_token_is_only_sent_over_https(self):
        with self.assertRaises(ValueError):
            hud.ProxmoxAPI("http://192.168.0.10:8006", "t")

    def test_hello_then_live_without_gap_or_repeat(self):
        hub = hud.Hub([hud.Host("host1", "One")])
        hub.sample("host1", SAMPLE, t=1)
        q, hello = hub.subscribe()
        hub.sample("host1", SAMPLE, t=2)
        first = json.loads(hello.split(b"data: ", 1)[1])
        self.assertEqual([s["t"] for s in first["hosts"][0]["history"]], [1000])
        self.assertIn(b'"t":2000', q.get_nowait())
        self.assertTrue(q.empty())

    def test_stalled_browser_is_dropped(self):
        hub = hud.Hub([hud.Host("host1", "One")])
        q, _ = hub.subscribe()
        for i in range(300):
            hub.sample("host1", SAMPLE, t=i + 1)
        self.assertNotIn(q, hub.clients)

    def serve(self, allow):
        hub = hud.Hub([hud.Host("host1", "One")])
        server = hud.Server(("127.0.0.1", 0), hub, [ipaddress.ip_network(allow)])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)

    def get(self, path):
        conn = self.serve("127.0.0.0/8")
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read()

    def test_static_files_only(self):
        self.assertEqual(self.get("/")[0], 200)
        for path in ("/../hud_server.py", "/static/../hud_server.py", "/demo.py", "/%2e%2e/demo.py"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_outsiders_are_refused(self):
        conn = self.serve("10.9.9.0/24")
        with self.assertRaises((http.client.HTTPException, OSError)):
            conn.request("GET", "/snapshot")
            conn.getresponse()

    def test_demo_matches_the_agent_format(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "host-agent"))
        import host_agent
        real = host_agent.Collector("/nonexistent").sample(now=1)
        guest = host_agent.Collector("/nonexistent").guest("1", "lxc", "x", [])
        for spec in demo.HOSTS:
            fake = demo.DemoHost(spec, 1000).step(1000)
            self.assertEqual(fake["host"].keys(), real["host"].keys())
            for g in fake["guests"].values():
                self.assertEqual(g.keys(), guest.keys())


if __name__ == "__main__":
    unittest.main()
