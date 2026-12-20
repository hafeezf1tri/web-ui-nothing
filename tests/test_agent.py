import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "host-agent"))
import host_agent as agent

VM = "sys/fs/cgroup/qemu.slice/100.scope"
CT = "sys/fs/cgroup/lxc/101"


def stat(read_sectors, write_sectors):
    return f"10 0 {read_sectors} 5 20 0 {write_sectors} 5 0 0 0"


def net(**ifaces):
    head = "Inter-|   Receive  |  Transmit\n face |bytes packets |bytes packets\n"
    return head + "".join(f"{n}: {rx} 1 0 0 0 0 0 0 {tx} 1 0 0 0 0 0 0\n" for n, (rx, tx) in ifaces.items())


class AgentTest(unittest.TestCase):
    """Runs the collector against a fake /proc and /sys shaped like PVE 8."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.put("proc/stat", "cpu  100 0 100 800 0 0 0 0 50 0\ncpu0 50 0 50 400 0 0 0 0 0 0\n"
                              "cpu1 50 0 50 400 0 0 0 0 0 0\nintr 1\n")
        self.put("proc/meminfo", "MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 400 kB\n")
        self.put("proc/loadavg", "0.50 0.40 0.30 1/200 999\n")
        self.put("proc/uptime", "12345.6 1.0\n")
        self.put("proc/net/dev", net(nvme=(0, 0), eno1=(1000, 2000), tap100i0=(500, 700),
                                     tap100i1=(0, 0), veth101i0=(10, 20), vmbr0=(9, 9)))
        self.put("sys/class/net/eno1/device/x", "")
        self.put("sys/class/net/vmbr0/x", "")
        self.put("sys/fs/cgroup/cgroup.controllers", "cpu io memory")
        self.put(VM + "/cpu.stat", "usage_usec 1000000\nuser_usec 5\n")
        self.put(VM + "/memory.current", "5000\n")
        self.put(VM + "/memory.stat", "anon 100\ninactive_file 1000\n")
        self.put(VM + "/memory.max", "max\n")
        self.put(CT + "/cpu.stat", "usage_usec 0\n")
        self.put(CT + "/memory.current", "3000\n")
        self.put(CT + "/memory.max", "4096\n")
        self.put(CT + "/cpuset.cpus.effective", "0-1,5\n")
        self.put(CT + "/cpu.max", "max 100000\n")
        self.c = agent.Collector(self.root)

    def put(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", newline="\n") as f:
            f.write(text)

    def test_first_sample_has_no_rates(self):
        s = self.c.sample(now=10)
        self.assertIsNone(s["guests"]["100"]["cpu"])
        self.assertIsNone(s["host"]["cpu"])
        self.assertIsNone(s["host"]["net_in"])

    def test_cpu(self):
        self.c.sample(now=10)
        self.put("proc/stat", "cpu  125 0 125 950 0 0 0 0 90 0\ncpu0 100 0 50 450 0 0 0 0 0 0\n"
                              "cpu1 50 0 50 500 0 0 0 0 0 0\n")
        self.put(VM + "/cpu.stat", "usage_usec 4000000\n")
        s = self.c.sample(now=12)
        self.assertEqual(s["guests"]["100"]["cpu"], 1.5)         # 3 CPU-seconds over 2 s
        self.assertEqual(s["host"]["cpu"], 25.0)
        self.assertEqual(s["host"]["cores"], [50.0, 0.0])

    def test_memory_and_limits(self):
        s = self.c.sample(now=10)
        self.assertEqual(s["guests"]["100"]["mem"], 4000)        # cache excluded
        self.assertIsNone(s["guests"]["100"]["mem_max"])
        self.assertEqual(s["guests"]["101"]["mem_max"], 4096)
        self.assertEqual(s["guests"]["101"]["cores"], 3)
        self.assertEqual(s["host"]["mem"], 600 * 1024)

    def test_fractional_cpu_limit(self):
        self.put(CT + "/cpu.max", "50000 100000\n")
        self.assertEqual(self.c.sample(now=10)["guests"]["101"]["cores"], 0.5)

    def test_network_is_from_the_guests_side_and_sums_nics(self):
        self.c.sample(now=10)
        self.put("proc/net/dev", net(eno1=(1100, 2300), tap100i0=(1500, 702),
                                     tap100i1=(50, 8), veth101i0=(10, 20), vmbr0=(99999, 9)))
        s = self.c.sample(now=11)
        self.assertEqual(s["guests"]["100"]["net_out"], 1050)    # host rx = guest tx
        self.assertEqual(s["guests"]["100"]["net_in"], 10)
        self.assertEqual(s["host"]["net_in"], 100)               # physical NIC only
        self.assertEqual(s["host"]["net_out"], 300)

    def test_vm_disk_without_io_stat(self):
        """PVE 8 does not give VM scopes an io.stat; LVM volumes fill in."""
        for dev, name in (("dm-5", "pve-vm--100--disk--0"), ("dm-6", "pve-vm--100--disk--1"),
                          ("dm-7", "pve-vm--1001--disk--0"), ("dm-8", "pve-root")):
            self.put(f"sys/block/{dev}/dm/name", name + "\n")
            self.put(f"sys/block/{dev}/stat", stat(0, 0))
        self.c.sample(now=10)
        self.put("sys/block/dm-5/stat", stat(2, 4))
        self.put("sys/block/dm-6/stat", stat(2, 0))
        self.put("sys/block/dm-7/stat", stat(900, 900))
        g = self.c.sample(now=11)["guests"]["100"]
        self.assertEqual((g["disk_r"], g["disk_w"]), (4 * 512, 4 * 512))

    def test_stacked_io_stat_is_not_counted_twice(self):
        self.put(CT + "/io.stat", "253:5 rbytes=0 wbytes=0 rios=0\n259:0 rbytes=0 wbytes=0 rios=0\n")
        self.c.sample(now=10)
        self.put(CT + "/io.stat", "253:5 rbytes=100 wbytes=40 rios=1\n259:0 rbytes=100 wbytes=40 rios=1\n")
        g = self.c.sample(now=11)["guests"]["101"]
        self.assertEqual((g["disk_r"], g["disk_w"]), (100, 40))

    def test_zfs_container(self):
        path = "proc/spl/kstat/zfs/rpool/objset-0x36"
        text = "33 1 0x01 7 2160 1 2\nname type data\ndataset_name 7 rpool/data/subvol-101-disk-0\nnwritten 4 {}\nnread 4 {}\n"
        self.put(path, text.format(0, 0))
        self.c.sample(now=10)
        self.put(path, text.format(70, 30))
        g = self.c.sample(now=11)["guests"]["101"]
        self.assertEqual((g["disk_r"], g["disk_w"]), (30, 70))

    def test_guest_restart_and_disappearance(self):
        self.c.sample(now=10)
        self.put(VM + "/cpu.stat", "usage_usec 5\n")             # counter reset
        self.assertIsNone(self.c.sample(now=11)["guests"]["100"]["cpu"])
        for f in os.listdir(os.path.join(self.root, VM)):
            os.remove(os.path.join(self.root, VM, f))
        g = self.c.sample(now=12)["guests"]["100"]               # vanished mid-read
        self.assertIsNone(g["cpu"])
        self.assertIsNone(g["mem"])
        os.rmdir(os.path.join(self.root, VM))
        self.assertNotIn("100", self.c.sample(now=13)["guests"])

    def test_temperature_prefers_the_package_sensor(self):
        self.put("sys/class/hwmon/hwmon0/name", "nvme\n")
        self.put("sys/class/hwmon/hwmon0/temp1_input", "30000\n")
        self.put("sys/class/hwmon/hwmon1/name", "k10temp\n")
        self.put("sys/class/hwmon/hwmon1/temp1_input", "61250\n")
        self.put("sys/class/hwmon/hwmon1/temp1_label", "Tctl\n")
        self.assertEqual(self.c.sample(now=10)["host"]["temp"], 61.25)

    def test_empty_system(self):
        s = agent.Collector(os.path.join(self.root, "nowhere")).sample(now=10)
        self.assertEqual(s["guests"], {})
        self.assertIsNone(s["host"]["temp"])


if __name__ == "__main__":
    unittest.main()
