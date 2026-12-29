"""Fast, offline tests for the laptop CLI:  python3 -m unittest discover cli/tests"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["BIRDLISTENER_NONINTERACTIVE"] = "1"

from birdlistener import cloudinit, doctor, geocode, prompts, site, sshkeys  # noqa: E402


def plan(node="wall") -> cloudinit.NodePlan:
    return cloudinit.NodePlan(
        node=node, hostname="birdwall" if node == "wall" else "birdpi", user="pi", password="pw",
        ssh_pubkey="ssh-ed25519 AAAA test", timezone="America/Los_Angeles", wifi_ssid='My "Net"',
        wifi_password="p@ss: word", country="US",
        node_env={"BL_NODE": node, "BL_MQTT_PASS": "abc"}, repo_url="https://x/y.git", repo_ref="main")


class CloudInit(unittest.TestCase):
    def test_user_data_shape(self):
        ud = cloudinit.render_user_data(plan("wall"))
        self.assertTrue(ud.startswith("#cloud-config\n"))
        self.assertIn('hostname: "birdwall"', ud)
        self.assertIn("    spi: true", ud)
        self.assertIn("path: /etc/bird-listener/node.env", ud)
        self.assertIn("      BL_MQTT_PASS=abc", ud)
        self.assertIn("install.sh", ud)
        self.assertIn("ssh_pwauth: false", ud)

    def test_window_has_no_spi(self):
        ud = cloudinit.render_user_data(plan("window"))
        self.assertNotIn("spi: true", ud)

    def test_docker_group_from_first_login_on_window_only(self):
        self.assertIn(",sudo,docker\n", cloudinit.render_user_data(plan("window")))
        self.assertNotIn("docker", cloudinit.render_user_data(plan("wall")))

    def test_network_config_quotes_awkward_strings(self):
        nc = cloudinit.render_network_config(plan())
        self.assertIn('"My \\"Net\\"":', nc)
        self.assertIn('password: "p@ss: word"', nc)
        self.assertIn('regulatory-domain: "US"', nc)

    def test_yaml_parses_if_pyyaml_available(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("no pyyaml")
        doc = yaml.safe_load(cloudinit.render_user_data(plan()))
        self.assertEqual(doc["users"][0]["name"], "pi")
        self.assertEqual(doc["rpi"]["interfaces"]["spi"], True)
        self.assertIn("BL_MQTT_PASS=abc", doc["write_files"][0]["content"])
        net = yaml.safe_load(cloudinit.render_network_config(plan()))
        self.assertEqual(net["network"]["wifis"]["wlan0"]["access-points"]['My "Net"']["password"], "p@ss: word")


class Geocode(unittest.TestCase):
    def test_parse_coords(self):
        self.assertEqual(geocode.parse_coords("45.52, -122.68"), (45.52, -122.68))
        self.assertEqual(geocode.parse_coords("45.5152;-122.6784"), (45.5152, -122.6784))
        self.assertIsNone(geocode.parse_coords("Oakland, CA"))
        self.assertIsNone(geocode.parse_coords("95, 200"))


class Town(unittest.TestCase):
    def test_short_name_for_the_frame(self):
        from birdlistener.flash import town
        self.assertEqual(town("Oakland, Alameda County, California, United States"), "Oakland")
        self.assertEqual(town("97201, Portland, Oregon, United States"), "Portland")
        self.assertEqual(town("45.52, -122.68"), "")


class Common(unittest.TestCase):
    def test_likeliest_species_in_order(self):
        import json
        from birdlistener import art
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "wall-node" / "cutouts").mkdir(parents=True)
            src = repo / "range.json"
            src.write_text(json.dumps({"species": [
                {"scientificName": f"Genus sp{i}", "commonName": f"Bird {i}"} for i in range(60)]}))
            art.write_common(src, repo)
            out = json.loads((repo / "wall-node" / "cutouts" / "common.json").read_text())
        self.assertEqual(len(out), art.COMMON_COUNT)
        self.assertEqual(out[0], {"scientific": "Genus sp0", "common": "Bird 0"})


class Prompts(unittest.TestCase):
    def test_flag_value_wins(self):
        self.assertEqual(prompts.ask("x", flag="--x", value="v", default="d"), "v")

    def test_default_used_when_noninteractive(self):
        self.assertEqual(prompts.ask("x", flag="--x", value=None, default="d"), "d")

    def test_missing_names_the_flag(self):
        with self.assertRaises(SystemExit) as cm:
            prompts.ask("WiFi name", flag="--wifi-ssid", value=None)
        self.assertIn("--wifi-ssid", str(cm.exception))

    def test_confirm_noninteractive_uses_default(self):
        self.assertFalse(prompts.confirm("erase?", default=False))
        self.assertTrue(prompts.confirm("erase?", yes=True))


class Site(unittest.TestCase):
    def test_roundtrip_and_redaction(self):
        with tempfile.TemporaryDirectory() as d:
            site.SITE_DIR = Path(d)
            site.SITE_FILE = Path(d) / "site.json"
            data = site.load()
            data["mqtt_pass"] = "secret"
            data["wifi_ssid"] = "net"
            path = site.save(data)
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            again = site.load()
            self.assertEqual(again["mqtt_pass"], "secret")
            self.assertEqual(site.redacted(again)["mqtt_pass"], "<set>")
            self.assertEqual(site.redacted(again)["wifi_ssid"], "net")


class Doctor(unittest.TestCase):
    def reach_with(self, ssh_host, resolvable):
        from unittest import mock

        def fake_getaddrinfo(name, port):
            if name not in resolvable:
                raise doctor.socket.gaierror(name)
            return []
        with mock.patch.object(doctor, "ssh_hostname", return_value=ssh_host), \
                mock.patch.object(doctor.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            return doctor.reach("birdwall")

    def test_ssh_config_ip_used_without_mdns(self):
        self.assertIsNone(self.reach_with("192.168.4.108", {"192.168.4.108"}))

    def test_mdns_used_when_ssh_config_has_none(self):
        self.assertIsNone(self.reach_with(None, {"birdwall.local"}))

    def test_nothing_resolves(self):
        self.assertIn("not found on the network", self.reach_with("birdwall", set()))


class Login(unittest.TestCase):
    """Which user and key ssh/rsync get, with ssh's own config faked."""

    def login(self, host, ssh_user, *, key=True):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            key_file = Path(d) / "k"
            if key:
                key_file.touch()
            with mock.patch.object(sshkeys, "ssh_config", return_value={"user": ssh_user}), \
                    mock.patch.object(sshkeys.getpass, "getuser", return_value="maclogin"), \
                    mock.patch.object(sshkeys, "KEY_FILE", key_file), \
                    mock.patch.object(sshkeys.site, "load", return_value={"user": "pi"}):
                target, opts = sshkeys.login(host)
                return target, opts, str(key_file), sshkeys.rsync_command(host, "a/", "b/")

    def test_name_from_flash_is_left_to_ssh_config(self):
        target, opts, _, cmd = self.login("birdwall", "pi")
        self.assertEqual((target, opts), ("birdwall", []))
        self.assertEqual(cmd, ["rsync", "-az", "a/", "birdwall:b/"])

    def test_bare_ip_gets_the_pi_user_and_key(self):
        target, opts, key, cmd = self.login("10.0.0.5", "maclogin")
        self.assertEqual(target, "pi@10.0.0.5")
        self.assertEqual(opts[-2:], ["-i", key])
        self.assertEqual(cmd[-1], "pi@10.0.0.5:b/")
        self.assertIn(key, cmd[cmd.index("-e") + 1])

    def test_explicit_user_wins(self):
        self.assertEqual(self.login("me@10.0.0.5", "me", key=False)[0], "me@10.0.0.5")

    def test_rsync_flags_work_with_macos_rsync(self):
        self.assertFalse([a for a in self.login("10.0.0.5", "maclogin")[3] if a.startswith("--info")])


class Parser(unittest.TestCase):
    def test_every_command_has_help(self):
        from birdlistener.cli import build_parser
        ap = build_parser()
        for cmd in ("flash", "geocode", "art", "doctor", "update", "site"):
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    ap.parse_args([cmd, "--help"])
            self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
