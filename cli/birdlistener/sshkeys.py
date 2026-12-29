"""A dedicated SSH key for the Pis, plus ~/.ssh/config entries, so `ssh birdpi`
works for the person and for any agent helping them, with no passphrase to
type. The public half goes onto each Pi through cloud-init at flash time.
"""
from __future__ import annotations

import getpass
import os
import shlex
import subprocess
from pathlib import Path

from . import site

# BIRDLISTENER_SSH_DIR lets tests (and the --dry-run docs) keep out of ~/.ssh.
SSH_DIR = Path(os.environ.get("BIRDLISTENER_SSH_DIR", Path.home() / ".ssh"))
KEY_FILE = SSH_DIR / "bird-listener_ed25519"
CONFIG_FILE = SSH_DIR / "config"
MARK_BEGIN = "# >>> bird-listener (managed by `birdlistener flash`) >>>"
MARK_END = "# <<< bird-listener <<<"


def ensure_key(key_file: Path = KEY_FILE) -> str:
    """Create the key if missing; return the public key line."""
    pub = key_file.with_suffix(key_file.suffix + ".pub")
    if not key_file.exists():
        SSH_DIR.mkdir(mode=0o700, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "bird-listener",
                        "-f", str(key_file)], check=True)
    return pub.read_text().strip()


def write_config(hosts: dict[str, str], user: str, key_file: Path = KEY_FILE) -> None:
    """hosts: alias -> hostname (e.g. {'birdpi': 'birdpi.local'})."""
    block = [MARK_BEGIN]
    for alias, hostname in hosts.items():
        block += [f"Host {alias} {hostname}",
                  f"    HostName {hostname}",
                  f"    User {user}",
                  f"    IdentityFile {key_file}",
                  "    IdentitiesOnly yes",
                  "    StrictHostKeyChecking accept-new",
                  ""]
    block.append(MARK_END)
    new_block = "\n".join(block) + "\n"

    existing = CONFIG_FILE.read_text() if CONFIG_FILE.exists() else ""
    if MARK_BEGIN in existing and MARK_END in existing:
        pre, rest = existing.split(MARK_BEGIN, 1)
        _, post = rest.split(MARK_END, 1)
        content = pre + new_block.rstrip("\n") + post
    else:
        content = existing.rstrip("\n") + ("\n\n" if existing.strip() else "") + new_block
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    CONFIG_FILE.write_text(content)
    os.chmod(CONFIG_FILE, 0o600)


def ssh_config(host: str) -> dict[str, str]:
    """What ssh would use for `host` after reading ~/.ssh/config (user, hostname, ...)."""
    try:
        r = subprocess.run(["ssh", "-G", host], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return dict(line.split(None, 1) for line in r.stdout.splitlines() if " " in line)


def login(host: str) -> tuple[str, list[str]]:
    """(ssh target, extra ssh options) for a host name, an IP, or user@host.

    The names `flash` puts in ~/.ssh/config bring their own user and key. An IP
    address matches no entry there, so ssh would log in as this computer's user
    with this computer's keys; give it the Pis' user and key instead.
    """
    if "@" not in host:
        if ssh_config(host).get("user", getpass.getuser()) != getpass.getuser():
            return host, []
        host = f"{site.load()['user']}@{host}"
    opts = ["-o", "StrictHostKeyChecking=accept-new"]
    if KEY_FILE.exists():
        opts += ["-i", str(KEY_FILE)]
    return host, opts


def ssh(host: str, command: str, *, timeout: float = 60, tty: bool = False,
        check: bool = False) -> subprocess.CompletedProcess:
    target, opts = login(host)
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + opts
    if tty:
        args += ["-t"]
        return subprocess.run(args + [target, command], timeout=timeout, check=check)
    return subprocess.run(args + [target, command], capture_output=True, text=True,
                          timeout=timeout, check=check)


def rsync_command(host: str, src: str, dest: str, flags: list[str] | None = None) -> list[str]:
    """rsync `src` to `dest` on `host`, logging in the way ssh() does. Only flags
    macOS's built-in rsync knows (no --info)."""
    target, opts = login(host)
    shell = ["-e", shlex.join(["ssh"] + opts)] if opts else []
    return ["rsync", "-az"] + shell + (flags or []) + [src, f"{target}:{dest}"]
