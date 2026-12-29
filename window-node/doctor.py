#!/usr/bin/env python3
"""Health report for the window node. Text by default, --json for machines.

    python3 doctor.py            # on the Pi (stdlib only)

Every check is independent and never raises. Exit status is 1 if any failed.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import mic

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "birdnet-go" / "config" / "config.yaml"
PASSWD = HERE / "mosquitto" / "passwd"
STALE_HOURS = 24  # a working mic hears something above threshold daily


def _run(cmd: list[str], timeout: float = 15) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def _docker() -> list[str]:
    rc, _ = _run(["docker", "info"], timeout=20)
    return ["docker"] if rc == 0 else ["sudo", "-n", "docker"]


def _read_node_env() -> dict[str, str]:
    env: dict[str, str] = {}
    p = Path("/etc/bird-listener/node.env")
    try:
        for line in p.read_text().splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    except OSError:
        pass
    return env


def check_docker(docker: list[str]) -> dict:
    rc, out = _run(docker + ["info", "--format", "{{.ServerVersion}}"], timeout=20)
    if rc != 0:
        return dict(name="docker", ok=False, detail="docker daemon not reachable; bash window-node/setup.sh")
    return dict(name="docker", ok=True, detail=f"engine {out.splitlines()[-1]}")


def check_containers(docker: list[str]) -> dict:
    problems = []
    for name in ("birdnet-go", "mosquitto"):
        rc, out = _run(docker + ["inspect", name, "--format",
                                 "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}"])
        if rc != 0:
            problems.append(f"{name} not created")
            continue
        status = out.split()
        if status[0] != "running":
            problems.append(f"{name} is {status[0]}")
        elif len(status) > 1 and status[1] not in ("healthy", ""):
            problems.append(f"{name} is {status[1]}")
    if problems:
        return dict(name="containers", ok=False,
                    detail="; ".join(problems) + " (docker compose up -d; docker compose logs)")
    return dict(name="containers", ok=True, detail="birdnet-go and mosquitto running")


def configured_devices() -> list[str]:
    """The devices BirdNET-Go is told to record from (realtime.audio.sources)."""
    try:
        text = CONFIG.read_text()
    except OSError:
        return []
    block = re.search(r"^    audio:\n((?:\s{8,}.*\n)+)", text, re.M)
    if not block:
        return []
    found = re.findall(r"^\s*(?:-\s+)?device:[ \t]*(.*)$", block.group(1), re.M)
    return [d.strip().strip("'\"") for d in found]


def check_mic() -> dict:
    """Is a mic plugged in, and is it the one BirdNET-Go is set to open?"""
    if not Path("/proc/asound/cards").exists():
        return dict(name="mic", ok=True, detail="no ALSA here (laptop dry run)", skipped=True)
    cards = mic.capture_cards()
    names = ", ".join(c["name"] for c in cards.values())
    if not cards:
        return dict(name="mic", ok=False,
                    detail="no mic found; plug it in, check `arecord -l`, then bash window-node/setup.sh")
    for device in configured_devices():
        if mic.pick_device(device, cards):
            return dict(name="mic", ok=False,
                        detail=f"{names} is plugged in, but BirdNET-Go is set to "
                               f"'{mic.shown(device)}'; bash window-node/setup.sh points it at the mic")
    return dict(name="mic", ok=True, detail=names)


def check_mdns() -> dict:
    """The wall node looks for <hostname>.local. After a name conflict avahi
    answers to <hostname>-2.local instead, and the wall node can't connect."""
    if not shutil.which("busctl"):
        return dict(name="mdns", ok=True, detail="no systemd here (laptop dry run)", skipped=True)
    want = f"{socket.gethostname()}.local"
    rc, out = _run(["busctl", "call", "org.freedesktop.Avahi", "/",
                    "org.freedesktop.Avahi.Server", "GetHostNameFqdn"])
    if rc != 0:
        return dict(name="mdns", ok=False,
                    detail=f"avahi isn't running, so {want} won't resolve; sudo systemctl restart avahi-daemon")
    name = out.partition(" ")[2].strip().strip('"')
    if name != want:
        return dict(name="mdns", ok=False,
                    detail=f"on the network as {name}, not {want}, so the wall node can't find it; "
                           "sudo systemctl restart avahi-daemon")
    return dict(name="mdns", ok=True, detail=want)


def _yaml_scalar(text: str, section_indent: int, key: str, after: str | None = None) -> str | None:
    """Tiny targeted lookup so the doctor needs no PyYAML."""
    start = 0
    if after:
        m = re.search(rf"^{re.escape(after)}\s*$", text, re.M)
        if not m:
            return None
        start = m.end()
    m = re.search(rf"^ {{{section_indent}}}{re.escape(key)}:\s*(.*)$", text[start:], re.M)
    return m.group(1).strip().strip("'\"") if m else None


def check_config() -> dict:
    if not CONFIG.exists():
        return dict(name="config", ok=False, detail=f"{CONFIG} missing; start BirdNET-Go once")
    text = CONFIG.read_text()
    lat = _yaml_scalar(text, 4, "latitude")
    lon = _yaml_scalar(text, 4, "longitude")
    mqtt_block = re.search(r"^    mqtt:\n((?:\s{8}.*\n)+)", text, re.M)
    enabled = broker = topic = user = None
    if mqtt_block:
        b = mqtt_block.group(1)
        enabled = _yaml_scalar(b, 8, "enabled")
        broker = _yaml_scalar(b, 8, "broker")
        topic = _yaml_scalar(b, 8, "topic")
        user = _yaml_scalar(b, 8, "username")
    problems = []
    try:
        if float(lat or 0) == 0.0 and float(lon or 0) == 0.0:
            problems.append("latitude/longitude are 0,0")
    except ValueError:
        problems.append("latitude/longitude unreadable")
    if enabled != "true":
        problems.append("realtime.mqtt.enabled is not true")
    if topic != "birdnet/detection":
        problems.append(f"mqtt topic is {topic!r}")
    if not user:
        problems.append("mqtt username empty")
    if problems:
        return dict(name="config", ok=False,
                    detail="; ".join(problems) + " (python3 window-node/configure_birdnet.py)")
    return dict(name="config", ok=True, detail=f"at {lat},{lon}; mqtt -> {broker} {topic} as {user}")


def check_mqtt(docker: list[str]) -> dict:
    env = _read_node_env()
    user, password = env.get("BL_MQTT_USER", "birds"), env.get("BL_MQTT_PASS", "")
    if not PASSWD.exists():
        return dict(name="mqtt", ok=False, detail=f"{PASSWD} missing; bash window-node/setup.sh")
    if not password:
        try:
            with socket.create_connection(("localhost", 1883), timeout=3):
                pass
            return dict(name="mqtt", ok=True, detail="broker listening (auth untested: no node.env password)")
        except OSError as e:
            return dict(name="mqtt", ok=False, detail=f"broker not listening on 1883 ({e})")
    if shutil.which("mosquitto_sub"):
        cmd = ["mosquitto_sub", "-h", "localhost"]
    else:
        cmd = docker + ["exec", "mosquitto", "mosquitto_sub"]
    rc, out = _run(cmd + ["-C", "1", "-W", "4", "-t", "$SYS/broker/version", "-u", user, "-P", password])
    if rc == 0 and out:
        return dict(name="mqtt", ok=True, detail=f"authenticated as {user}: {out.splitlines()[-1]}")
    if "not authorised" in out.lower() or "not authorized" in out.lower():
        return dict(name="mqtt", ok=False, detail="broker refused the node.env password; re-run setup.sh")
    return dict(name="mqtt", ok=False, detail=f"subscribe failed: {out or 'timeout'}")


def check_detections() -> dict:
    try:
        with urllib.request.urlopen("http://localhost:8080/api/v2/detections/recent?limit=1", timeout=8) as r:
            data = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return dict(name="detections", ok=False, detail=f"BirdNET-Go API not answering on :8080 ({e})")
    if not data:
        return dict(name="detections", ok=True, detail="API up, no detections yet (be patient, or play a bird call)")
    d = data[0]
    when = d.get("timestamp") or f"{d.get('date')} {d.get('time')}"
    detail = f"last: {d.get('commonName')} {d.get('confidence')}"
    try:
        ts = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except ValueError:
        return dict(name="detections", ok=True, detail=detail)
    mins = int((datetime.now(timezone.utc) - ts).total_seconds() // 60)
    detail += f" ({_ago(mins)})"
    # A USB mic can hang (kernel: usb_set_interface failed (-110)) while it
    # still shows in /proc/asound and the container stays healthy; the only
    # symptom is silence.
    if mins > STALE_HOURS * 60:
        return dict(name="detections", ok=False,
                    detail=f"{detail}; nothing for >{STALE_HOURS}h, mic may be hung: "
                           "`journalctl -k | grep usb`, replug it, docker compose restart birdnet-go")
    return dict(name="detections", ok=True, detail=detail)


def check_audio(seconds: float = 6) -> dict:
    """Sample BirdNET-Go's live level meter. The mic can be present and the
    container healthy while capture never started (e.g. the device was busy
    when the container was recreated); then there are no levels, or only 0s."""
    levels: list[int] = []
    deadline = time.monotonic() + seconds
    try:
        with urllib.request.urlopen("http://localhost:8080/api/v2/streams/audio-level", timeout=4) as r:
            while time.monotonic() < deadline:
                line = r.readline()
                if not line:
                    break
                if not line.startswith(b"data:"):
                    continue
                try:
                    msg = json.loads(line[5:])
                except ValueError:
                    continue
                for src in (msg.get("levels") or {}).values():
                    levels.append(int(src.get("level") or 0))
    except TimeoutError:
        pass  # a stream with no events stalls the read; judged below
    except Exception as e:  # noqa: BLE001
        return dict(name="audio", ok=False, detail=f"level stream unavailable ({e})")
    fix = "docker compose restart birdnet-go (replug the mic if that doesn't help)"
    if not levels:
        return dict(name="audio", ok=False, detail=f"BirdNET-Go reports no audio source; {fix}")
    if max(levels) == 0:
        return dict(name="audio", ok=False, detail=f"mic is silent (level 0 for {seconds:.0f}s); {fix}")
    return dict(name="audio", ok=True, detail=f"capturing, level {min(levels)}-{max(levels)}")


def _ago(mins: int) -> str:
    if mins < 120:
        return f"{mins} min ago"
    if mins < 48 * 60:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} days ago"


def check_disk() -> dict:
    free_gb = shutil.disk_usage(HERE).free / 1e9
    return dict(name="disk", ok=free_gb > 1.0, detail=f"{free_gb:.1f} GB free")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    docker = _docker()
    checks = [check_docker(docker), check_containers(docker), check_mic(), check_mdns(), check_config(),
              check_mqtt(docker), check_audio(), check_detections(), check_disk()]
    ok = all(c["ok"] for c in checks)
    report = dict(node="window", host=socket.gethostname(), ok=ok, checks=checks)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"window node on {report['host']}: {'OK' if ok else 'PROBLEMS'}")
        for c in checks:
            mark = "-- " if c.get("skipped") else ("ok " if c["ok"] else "FAIL")
            print(f"  [{mark}] {c['name']:12s} {c['detail']}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
