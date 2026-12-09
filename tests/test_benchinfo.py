"""benchinfo: salud de la máquina (con /proc y /sys falsos) y actividad por hora desde events.jsonl."""
import asyncio
import json
import os
import pathlib
import sys
import time
import types

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from server import api, benchinfo, events, paths, runstate
from server.device_registry import DeviceRegistry

MAC = "AA:BB:CC:DD:EE:FF"
NOW = time.mktime((2026, 10, 6, 12, 0, 0, 0, 0, -1))


def fake_root(tmp_path):
    r = tmp_path / "root"
    files = {
        "sys/class/thermal/thermal_zone0/temp": "68421\n",
        "proc/meminfo": "MemTotal:        3884324 kB\nMemFree:  100 kB\nMemAvailable:    2913243 kB\n",
        "proc/uptime": "533040.12 2000000.00\n",
        "proc/loadavg": "0.42 0.30 0.25 1/300 1234\n",
        "proc/device-tree/model": "Raspberry Pi 4 Model B Rev 1.4\x00",
    }
    for rel, text in files.items():
        f = r / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    return r


def test_health_from_proc_and_sys(tmp_path):
    h = benchinfo.health(str(fake_root(tmp_path)), disk_path=str(tmp_path))
    assert h["temp_c"] == 68.4 and h["model"] == "Raspberry Pi 4 Model B Rev 1.4"
    assert h["ram"] == {"total_mb": 3793, "used_pct": 25}
    assert h["load"]["1m"] == 0.42 and h["load"]["cpus"] >= 1
    assert h["uptime_s"] == 533040
    assert 0 <= h["disk"]["used_pct"] <= 100 and h["disk"]["total_gb"] > 0
    assert h["hostname"]


def test_health_without_proc_is_all_none(tmp_path):
    h = benchinfo.health(str(tmp_path / "nada"), disk_path=str(tmp_path / "no-existe"))
    assert h["temp_c"] is None and h["ram"] is None and h["load"] is None and h["uptime_s"] is None
    assert h["disk"] is None and h["model"] is None and h["power"] is None


def test_health_pi_power_from_vcgencmd(tmp_path):
    r = fake_root(tmp_path)
    h = lambda v: benchinfo.health(str(r), disk_path=str(tmp_path), throttled_reader=lambda: v)["power"]
    assert benchinfo.health(str(r), disk_path=str(tmp_path))["power"] is None    # sin vcgencmd ni hwmon: None
    assert h(0) == {"throttled": "0x0", "undervoltage_now": False, "undervoltage_since_boot": False,
                    "throttled_now": False, "throttled_since_boot": False}
    p = h(0x50000)                                   # hubo undervoltage y throttling, ahora no
    assert p["throttled"] == "0x50000" and not p["undervoltage_now"] and p["undervoltage_since_boot"]
    assert not p["throttled_now"] and p["throttled_since_boot"]
    p = h(0x50005)
    assert p["undervoltage_now"] and p["throttled_now"]


def test_health_pi_power_from_hwmon_without_vcgencmd(tmp_path):
    r = write_tree(fake_root(tmp_path), {"sys/class/hwmon/hwmon2/name": "rpi_volt\n",
                                         "sys/class/hwmon/hwmon2/in0_lcrit_alarm": "1\n"})
    p = benchinfo.health(str(r), disk_path=str(tmp_path), throttled_reader=lambda: None)["power"]
    assert p["undervoltage_now"] is True and p["undervoltage_since_boot"] is None and p["throttled"] is None
    write_tree(r, {"sys/class/hwmon/hwmon2/in0_lcrit_alarm": "0\n"})
    assert benchinfo.health(str(r), disk_path=str(tmp_path))["power"]["undervoltage_now"] is False


def test_vcgencmd_output_parsing(monkeypatch):
    out = {"stdout": "throttled=0x50005\n", "returncode": 0}
    monkeypatch.setattr(benchinfo.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stderr="", **out))
    assert benchinfo._vcgencmd_throttled() == 0x50005
    out.update(stdout="VCHI initialization failed\n", returncode=255)
    assert benchinfo._vcgencmd_throttled() is None

    def missing(*a, **k):
        raise FileNotFoundError("vcgencmd")
    monkeypatch.setattr(benchinfo.subprocess, "run", missing)
    assert benchinfo._vcgencmd_throttled() is None


def write_tree(root, files):
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    return root


def test_health_pc_intel_cpu_temp_and_board_model(tmp_path):
    # La sensibox: thermal_zone0 es acpitz (27,8 fijo), la CPU está en x86_pkg_temp; mother MSI armado.
    r = write_tree(tmp_path / "root", {
        "sys/class/thermal/thermal_zone0/type": "acpitz\n",
        "sys/class/thermal/thermal_zone0/temp": "27800\n",
        "sys/class/thermal/thermal_zone1/type": "pch_cannonlake\n",
        "sys/class/thermal/thermal_zone1/temp": "39000\n",
        "sys/class/thermal/thermal_zone2/type": "x86_pkg_temp\n",
        "sys/class/thermal/thermal_zone2/temp": "38000\n",
        "sys/class/dmi/id/product_name": "MS-7B29\n",
        "sys/class/dmi/id/board_name": "H310M PRO-VDH (MS-7B29)\n",
    })
    h = benchinfo.health(str(r), disk_path=str(tmp_path))
    assert h["temp_c"] == 38.0
    assert h["model"] == "H310M PRO-VDH (MS-7B29)"


def test_health_pc_amd_temp_from_hwmon(tmp_path):
    # AMD: sin thermal zone de la CPU, k10temp por hwmon (temp1 = Tctl).
    r = write_tree(tmp_path / "root", {
        "sys/class/thermal/thermal_zone0/type": "acpitz\n",
        "sys/class/thermal/thermal_zone0/temp": "16800\n",
        "sys/class/hwmon/hwmon0/name": "acpitz\n",
        "sys/class/hwmon/hwmon0/temp1_input": "16800\n",
        "sys/class/hwmon/hwmon1/name": "k10temp\n",
        "sys/class/hwmon/hwmon1/temp1_input": "45125\n",
    })
    assert benchinfo.health(str(r), disk_path=str(tmp_path))["temp_c"] == 45.1


def test_health_pc_branded_model_and_placeholders(tmp_path):
    dell = write_tree(tmp_path / "dell", {
        "sys/class/dmi/id/product_name": "OptiPlex 7050\n",
        "sys/class/dmi/id/board_name": "0NW6H5\n",
    })
    assert benchinfo.health(str(dell), disk_path=str(tmp_path))["model"] == "OptiPlex 7050"
    generic = write_tree(tmp_path / "generic", {
        "sys/class/dmi/id/product_name": "To be filled by O.E.M.\n",
        "sys/class/dmi/id/board_name": "B450M DS3H\n",
    })
    assert benchinfo.health(str(generic), disk_path=str(tmp_path))["model"] == "B450M DS3H"
    blank = write_tree(tmp_path / "blank", {
        "sys/class/dmi/id/product_name": "System Product Name\n",
        "sys/class/dmi/id/board_name": "Default string\n",
    })
    assert benchinfo.health(str(blank), disk_path=str(tmp_path))["model"] is None


def test_health_pi_reads_cpu_thermal_zone(tmp_path):
    # Pi con el type de la zona: cpu-thermal, aunque no sea la zona 0.
    r = write_tree(tmp_path / "root", {
        "sys/class/thermal/thermal_zone0/type": "rp1_adc\n",
        "sys/class/thermal/thermal_zone0/temp": "1000\n",
        "sys/class/thermal/thermal_zone1/type": "cpu-thermal\n",
        "sys/class/thermal/thermal_zone1/temp": "52350\n",
        "proc/device-tree/model": "Raspberry Pi 5 Model B Rev 1.0\x00",
        "sys/class/dmi/id/product_name": "no deberia usarse\n",
    })
    h = benchinfo.health(str(r), disk_path=str(tmp_path))
    assert h["temp_c"] == 52.4 and h["model"] == "Raspberry Pi 5 Model B Rev 1.0"


def ev(type_, hours_ago, **detail):
    return events.make(type_, "c:20261006_000000_1:0", detail, ts=NOW - hours_ago * 3600)


def write_events(evs, mac=MAC):
    for e in evs:
        events.append(paths.device_events_file(mac), e)


def test_activity_buckets_by_hour():
    write_events([
        ev("boot", 30),                       # fuera de la ventana
        ev("boot", 23.5), ev("flash", 23.4), ev("boot", 23.3),
        ev("reserve", 10),
        ev("boot_loop", 5, phase="start"), ev("boot_loop", 4.9, phase="end"),
        ev("panic", 0.5, kind="guru"), ev("boot", 0.49),
        ev("send", 0.2),                      # no se cuenta
    ])
    a = benchinfo.device_activity(paths.device_events_file(MAC), 24, NOW)
    b = a["buckets"]
    assert len(b) == 24
    assert b[0] == {"boot": 2, "panic": 0, "flash": 1, "boot_loop": 0, "reserve": 0, **dict.fromkeys(benchinfo.TEST_KEYS, 0)}
    assert b[14]["reserve"] == 1
    assert b[19]["boot_loop"] == 1 and sum(x["boot_loop"] for x in b) == 1    # solo el inicio
    assert b[23]["panic"] == 1 and b[23]["boot"] == 1
    assert sum(x["boot"] for x in b) == 3
    assert [e["type"] for e in a["recent"]] == ["panic", "boot_loop", "flash"]     # más nuevo primero
    assert a["recent"][0]["detail"] == {"kind": "guru"}
    assert a["recent"][0]["cursor"] == "c:20261006_000000_1:0"     # el master abre el monitor en el evento


def test_activity_without_events_file():
    a = benchinfo.device_activity(paths.device_events_file(MAC), 24, NOW)
    assert a["recent"] == [] and all(sum(x.values()) == 0 for x in a["buckets"])


def test_activity_per_device_skips_unknown_mac():
    write_events([ev("panic", 1)])
    out = benchinfo.activity([{"tty_name": "ttyUSB0", "mac": MAC, "device_key": "medidor"},
                              {"tty_name": "ttyUSB1", "mac": None}], hours=24, now=NOW)
    assert list(out["devices"]) == ["ttyUSB0"]
    assert out["devices"]["ttyUSB0"]["key"] == "medidor" and out["hours"] == 24
    assert out["devices"]["ttyUSB0"]["buckets"][23]["panic"] == 1


def test_activity_totals_count_only_after_the_ack():
    write_events([ev("boot", 10), ev("panic", 5, kind="guru"), ev("boot", 4.9),
                  ev("panic", 0.5, kind="abort"), ev("boot", 0.4)])
    a = benchinfo.device_activity(paths.device_events_file(MAC), 24, NOW)
    assert a["acked"] == 0 and (a["totals"]["boot"], a["totals"]["panic"]) == (3, 2)   # sin ACK: todo
    a = benchinfo.device_activity(paths.device_events_file(MAC), 24, NOW, ack=NOW - 2.5 * 3600)
    assert (a["totals"]["boot"], a["totals"]["panic"]) == (1, 1)
    assert a["acked"] == 22                                  # 0..20 antes y la 21 (la del ACK) sin nada después
    assert sum(b["panic"] for b in a["buckets"]) == 2        # las barras siguen mostrando la historia
    a = benchinfo.device_activity(paths.device_events_file(MAC), 24, NOW, ack=NOW - 0.45 * 3600)
    assert a["acked"] == 23 and a["totals"]["boot"] == 1     # la hora del ACK tuvo un boot después: no se atenúa
    out = benchinfo.activity([{"tty_name": "ttyUSB0", "mac": MAC,
                               "ack_at": events.iso_ms(NOW - 2.5 * 3600)}], hours=24, now=NOW)
    assert out["devices"]["ttyUSB0"]["totals"]["panic"] == 1


def test_api_endpoints(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    dev.mkdir()
    (dev / "ttyUSB0").touch()
    monkeypatch.setattr(api, "registry", DeviceRegistry(dev_dir=str(dev)))
    log = paths.device_output_log(MAC)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("hola\n")
    os.utime(log, (NOW, NOW))
    runstate.write("ttyUSB0", {"mac": MAC, "state": "monitoring", "log_path": str(log), "pid": os.getpid()})
    write_events([events.make("panic", None, {"kind": "guru"})])

    act = asyncio.run(api.bench_activity(hours=500))
    assert act["hours"] == 168 and act["devices"]["ttyUSB0"]["buckets"][-1]["panic"] == 1
    devices = asyncio.run(api.get_devices())
    assert devices[0]["last_log_epoch"] == NOW
    h = asyncio.run(api.bench_health())
    assert set(h) >= {"temp_c", "ram", "disk", "load", "uptime_s", "hostname"}


def test_last_log_epoch_none_without_log(tmp_path):
    dev = tmp_path / "dev"
    dev.mkdir()
    (dev / "ttyUSB0").touch()
    runstate.write("ttyUSB0", {"mac": MAC, "state": "monitoring", "log_path": str(tmp_path / "no.log")})
    assert DeviceRegistry(dev_dir=str(dev)).list_devices()[0].last_log_epoch is None


def net_root(tmp_path, ifaces):
    r = tmp_path / "netroot"
    for name, mac in ifaces.items():
        d = r / "sys/class/net" / name
        d.mkdir(parents=True)
        (d / "address").write_text(mac + "\n")
    return str(r)


def test_host_id_prefers_physical_interface(tmp_path):
    root = net_root(tmp_path, {"lo": "00:00:00:00:00:00", "tailscale0": "", "docker0": "02:42:aa:bb:cc:dd",
                               "wlan0": "DC:A6:32:00:00:02", "eth0": "DC:A6:32:00:00:01"})
    assert benchinfo.host_id(root) == "dc:a6:32:00:00:01"


def test_host_id_wlan_only_and_none(tmp_path):
    assert benchinfo.host_id(net_root(tmp_path, {"lo": "00:00:00:00:00:00", "wlan0": "dc:a6:32:00:00:02"})) == "dc:a6:32:00:00:02"
    assert benchinfo.host_id(str(tmp_path / "vacio")) is None
