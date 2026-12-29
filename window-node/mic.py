"""Find the USB mic and name it the way BirdNET-Go can always find it again.

BirdNET-Go's stock config says `device: sysdefault`. On a Pi that is card 0
(HDMI, no input), and inside the container nothing by that name exists, so
capture never starts. Card numbers (":2,0") work until a reboot renumbers the
cards. `usb-id:<vendor>:<product>:<serial>` keeps matching across reboots and
USB ports, and BirdNET-Go can resolve it from inside Docker.

Stdlib only: shared by configure_birdnet.py and doctor.py.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

SYSFS = Path("/sys")
UNSET = {"", "sysdefault", "default"}
# ":2,0", "hw:2,0", "plughw:2", "2,0": an ALSA card number.
CARD_NUMBER = re.compile(r"^(?:plug)?(?:hw)?:?(\d+)(?:,\d+)*$")


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _usb_node(card_dir: Path, sysfs: Path) -> Path | None:
    """The USB device a sound card belongs to: the first parent with an idVendor."""
    root = Path(os.path.realpath(sysfs))
    node = Path(os.path.realpath(card_dir))
    while root in node.parents:
        if (node / "idVendor").exists():
            return node
        node = node.parent
    return None


def capture_cards(sysfs: Path = SYSFS) -> dict[int, dict]:
    """Every sound card that can record: {number: {name, token}}. `token` is the
    usb-id BirdNET-Go matches on, or None for a card that isn't USB."""
    cards: dict[int, dict] = {}
    sound = sysfs / "class" / "sound"
    for card_dir in sorted(sound.glob("card[0-9]*"), key=lambda p: int(p.name[4:])):
        n = int(card_dir.name[4:])
        if not list(sound.glob(f"pcmC{n}D*c")):
            continue  # output only: HDMI, speakers
        node = _usb_node(card_dir, sysfs)
        token = None
        if node:
            token = f"usb-id:{_read(node / 'idVendor')}:{_read(node / 'idProduct')}:{_read(node / 'serial')}"
        cards[n] = dict(name=_read(card_dir / "id") or card_dir.name, token=token)
    return cards


def pick_device(current: str, cards: dict[int, dict]) -> str | None:
    """What BirdNET-Go's `device` should become, or None to leave it alone.

    Only replaces settings that can't work or won't last: the stock default, a
    card number, or the id of a USB mic that is no longer plugged in. A name
    someone chose ("LavMicro-U") and a non-USB card are left as they are.
    """
    current = (current or "").strip()
    mics = [c["token"] for c in cards.values() if c["token"]]
    if not mics:
        return None
    if current in UNSET:
        return mics[0]
    m = CARD_NUMBER.match(current)
    if m:
        card = cards.get(int(m.group(1)))
        return (card["token"] if card else mics[0])
    if current.startswith("usb-id:") and current not in mics:
        return mics[0]
    return None


def shown(device: str) -> str:
    """`device` without the mic's serial number, for logs and reports."""
    parts = device.split(":", 3)
    if parts[0] == "usb-id" and len(parts) == 4 and parts[3]:
        parts[3] = "<serial>"
    return ":".join(parts)
