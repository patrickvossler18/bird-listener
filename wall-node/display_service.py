#!/usr/bin/env python3
"""Wall-node display service.

Subscribes to BirdNET-Go detections over MQTT and refreshes the framed e-ink
panel with the birds heard within a rolling window (up to BL_MAX_BIRDS), side by
side. When none has been heard for a while, the last one stays up and the caption
says how long it's been. A BH1750 light sensor blanks the display when the room
is dark.

Usage:
  python display_service.py                       # run the MQTT service loop
  python display_service.py --once "<sci>" [...]  # render given species and exit
  python display_service.py --clear               # clear the panel and exit
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

import panels
from config import CONFIG
from display_driver import get_driver
from light_sensor import LightSensor
from localtime import format_local
from renderer import compose_birds, compose_collage, cutout_for, to_panel


def render_frame(birds):
    """Build the RGB frame for these birds in the configured art mode. The
    collage falls back to the Audubon-plate render if it can't be drawn."""
    if CONFIG.art_mode == "panels":
        if len(birds) == 1:
            other = panels.pick_common(CONFIG.cutouts_dir, {birds[0]["scientific"].lower()})
            if other:
                birds = [*birds, {**other, "caption": panels.common_caption(CONFIG.place)}]
        return panels.compose_panels(
            CONFIG.panel_width, CONFIG.panel_height, birds, CONFIG.cutouts_dir,
            CONFIG.fonts_dir, fly_prob=CONFIG.fly_prob)
    if CONFIG.art_mode == "collage":
        frame = compose_collage(
            CONFIG.panel_width, CONFIG.panel_height, birds, CONFIG.cutouts_dir,
            fly_prob=CONFIG.fly_prob, budget_frac=CONFIG.collage_budget_frac,
            recency_decay=CONFIG.collage_recency_decay,
            min_area_frac=CONFIG.collage_min_area_frac,
            ellipse_bias=CONFIG.collage_ellipse_bias, pad=CONFIG.collage_pad,
            grid_stride=CONFIG.collage_grid_stride,
            fonts_dir=CONFIG.fonts_dir, show_names=CONFIG.collage_names,
            caption_scale=CONFIG.caption_scale,
        )
        if frame is not None:
            return frame
        print("[render] collage unavailable (no numpy or no cutouts) -> plates")
    return compose_birds(
        CONFIG.panel_width, CONFIG.panel_height, birds, CONFIG.fonts_dir,
        trim=CONFIG.plate_trim, caption_scale=CONFIG.caption_scale)


def load_species_map(path: Path) -> dict:
    if not path.exists():
        print(f"[map] {path} not found; all detections will use the fallback card")
        return {}
    with path.open() as f:
        return json.load(f)


def resolve_plate(species_map: dict, scientific_name: str) -> Path | None:
    """Look up the image path for a scientific name (case-insensitive)."""
    by_lower = {k.lower(): v for k, v in species_map.items()}
    filename = by_lower.get(scientific_name.strip().lower())
    if not filename:
        return None
    path = CONFIG.images_dir / filename
    return path if path.exists() else None


class RecentBirds:
    """Tracks recently-heard species within a rolling window, deduped by species
    (latest wins), most-recent first, capped at `max_birds`."""

    def __init__(self, window_seconds: float, max_birds: int):
        self.window = window_seconds
        self.max_birds = max_birds
        self._by_species: dict[str, dict] = {}  # scientific(lower) -> entry

    def add(self, *, scientific, common, when, now) -> None:
        # A visit starts when a bird is first heard and lasts while it keeps
        # being heard within the window.
        old = self._by_species.get(scientific.lower())
        same_visit = old is not None and (now - old["ts"]) <= self.window
        self._by_species[scientific.lower()] = {
            "scientific": scientific, "common": common, "when": when, "ts": now,
            "since": old["since"] if same_visit else when,
            "since_ts": old["since_ts"] if same_visit else now,
        }

    def last(self) -> dict | None:
        """The bird heard most recently, however long ago."""
        return max(self._by_species.values(), key=lambda e: e["ts"], default=None)

    def current(self, now) -> list[dict]:
        live = [e for e in self._by_species.values() if (now - e["ts"]) <= self.window]
        live.sort(key=lambda e: e["ts"], reverse=True)
        return live[: self.max_birds]

    def signature(self, now) -> tuple:
        return tuple(e["scientific"].lower() for e in self.current(now))


class PanelBirds(RecentBirds):
    """The birds for the panels layout, each with its caption. Left to right in
    the order their visits started, so a bird that keeps singing stays put
    instead of swapping places (a slow full refresh) every time it's heard."""

    def current(self, now) -> list[dict]:
        live = sorted(super().current(now), key=lambda e: e["since_ts"])
        if live:
            return [{**e, "caption": panels.heard_caption(e["since"])} for e in live]
        last = self.last()
        if last is None:
            return []
        step = panels.quiet_step(now - last["ts"], self.window)
        return [{**last, "quiet": step, "caption": panels.quiet_caption(step)}]

    def signature(self, now) -> tuple:
        return tuple((e["scientific"].lower(), e.get("quiet")) for e in self.current(now))

    def quiet_since_render(self, now, rendered: tuple) -> bool:
        """True when it has just gone quiet, or been quiet for a step longer.
        A bird leaving while others stay isn't worth a refresh by itself."""
        birds = self.current(now)
        return bool(birds) and "quiet" in birds[0] and self.signature(now) != rendered


class Service:
    def __init__(self):
        self.species_map = load_species_map(CONFIG.species_map_path)
        self.driver = get_driver(CONFIG.out_dir, force_mock=CONFIG.force_mock_display)
        self.light = (
            LightSensor(CONFIG.lux_off, CONFIG.lux_on, force_mock=CONFIG.force_mock_light)
            if CONFIG.light_gate else None
        )
        recent = PanelBirds if CONFIG.art_mode == "panels" else RecentBirds
        self.recent = recent(CONFIG.multi_window_seconds, CONFIG.max_birds)
        self._lock = threading.Lock()
        self._display_on = True
        self._pending = False          # display set changed since last render
        self._last_render_ts = -1e9    # monotonic
        self._rendered_sig: tuple = ()
        light_mode = ("off" if self.light is None
                      else "mock" if self.light.is_mock else "BH1750")
        print(f"[service] display={self.driver.name} light={light_mode} "
              f"max_birds={CONFIG.max_birds}")

    def _render_now(self, now) -> None:
        birds = [
            {**e, "plate_path": resolve_plate(self.species_map, e["scientific"])}
            for e in self.recent.current(now)
        ]
        for b in birds:
            if CONFIG.art_mode != "plates" and cutout_for(CONFIG.cutouts_dir, b["scientific"], 1):
                continue   # the collage draws from cutouts; the plate is irrelevant
            if b["plate_path"] is None:
                print(f"[render] no art for '{b['scientific']}' -> name card "
                      f"(run `birdlistener art` to draw it)")
        names = ", ".join(b["common"] or b["scientific"] for b in birds)
        print(f"[render] drawing {len(birds)} bird(s): {names}")
        self.driver.show(to_panel(
            render_frame(birds),
            dither=CONFIG.dither, sharpen=CONFIG.sharpen, rotate=CONFIG.rotate,
            clean_bg=CONFIG.clean_bg, clean_ink=CONFIG.clean_ink,
        ))
        self._rendered_sig = self.recent.signature(now)
        self._last_render_ts = now
        self._pending = False

    def _try_render(self, now) -> None:
        """Render if there's a pending change, the room is lit, and we're past
        the minimum refresh interval (protects the slow panel)."""
        if not (self._pending and self._display_on):
            return
        if (now - self._last_render_ts) < CONFIG.min_refresh_seconds:
            return
        self._render_now(now)

    def handle_detection(self, payload: dict) -> None:
        # Accept camelCase (our tests), snake_case, and BirdNET-Go's PascalCase.
        scientific = (payload.get("scientificName") or payload.get("scientific_name")
                      or payload.get("ScientificName") or "").strip()
        common = (payload.get("commonName") or payload.get("common_name")
                  or payload.get("CommonName") or "").strip()
        confidence = float(payload.get("confidence",
                           payload.get("Confidence", 0)) or 0)
        raw_when = (payload.get("timestamp") or payload.get("time")
                    or payload.get("Time"))
        # BirdNET-Go timestamps are UTC; show them on the panel in local time.
        when = format_local(raw_when, CONFIG.timezone)
        if not scientific:
            print(f"[detect] ignoring payload without scientific name: {payload}")
            return
        if confidence < CONFIG.min_confidence:
            return

        now = time.monotonic()
        with self._lock:
            self.recent.add(scientific=scientific, common=common, when=when, now=now)
            if self.recent.signature(now) != self._rendered_sig:
                self._pending = True
                print(f"[detect] {common or scientific} ({confidence:.2f}) "
                      f"-> group now {list(self.recent.signature(now))}")
            self._try_render(now)

    def tick_loop(self) -> None:
        """Periodic: update the (optional) light gate and flush any time-gated
        render held back by the minimum refresh interval."""
        while True:
            on = self.light.display_should_be_on() if self.light is not None else True
            now = time.monotonic()
            with self._lock:
                if self.light is not None:
                    if on and not self._display_on:
                        self._display_on = True
                        print("[light] room lit -> display on")
                        self._pending = self._pending or (
                            self.recent.signature(now) != self._rendered_sig)
                    elif not on and self._display_on:
                        self._display_on = False
                        print("[light] room dark -> display off")
                        self.driver.clear()
                        self._rendered_sig = ()  # force redraw when lit again
                if isinstance(self.recent, PanelBirds):
                    self._pending = self._pending or self.recent.quiet_since_render(
                        now, self._rendered_sig)
                self._try_render(now)
            time.sleep(CONFIG.light_poll_seconds)

    def run(self) -> None:
        import paho.mqtt.client as mqtt

        threading.Thread(target=self.tick_loop, daemon=True).start()

        def on_connect(client, userdata, flags, rc, *args):
            print(f"[mqtt] connected rc={rc}; subscribing {CONFIG.mqtt_topic}")
            client.subscribe(CONFIG.mqtt_topic)

        def on_message(client, userdata, msg):
            try:
                payload = json.loads(msg.payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                print(f"[mqtt] bad payload ({exc!s}): {msg.payload!r}")
                return
            self.handle_detection(payload)

        client = mqtt.Client()
        if CONFIG.mqtt_username:
            client.username_pw_set(CONFIG.mqtt_username, CONFIG.mqtt_password)
        def on_connect_fail(client, userdata):
            # Still booting, no WiFi yet, or its name doesn't resolve.
            print(f"[mqtt] can't reach {CONFIG.mqtt_host}:{CONFIG.mqtt_port}; will keep trying")

        client.on_connect = on_connect
        client.on_connect_fail = on_connect_fail
        client.on_message = on_message
        print(f"[mqtt] connecting to {CONFIG.mqtt_host}:{CONFIG.mqtt_port}")
        client.reconnect_delay_set(min_delay=5, max_delay=60)
        client.connect_async(CONFIG.mqtt_host, CONFIG.mqtt_port, keepalive=60)
        client.loop_forever(retry_first_connection=True)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Bird Listener wall-node display service")
    ap.add_argument("--once", nargs="+", metavar="SCI[|COMMON]",
                    help="render the given species to the panel and exit (no MQTT). "
                         "Each arg is a scientific name, optionally 'Sci|Common Name' "
                         "to also show the common name in the collage caption.")
    ap.add_argument("--clear", action="store_true", help="clear the panel and exit")
    args = ap.parse_args(argv)

    if args.clear:
        get_driver(CONFIG.out_dir, force_mock=CONFIG.force_mock_display).clear()
        return 0

    if args.once:
        species_map = load_species_map(CONFIG.species_map_path)
        driver = get_driver(CONFIG.out_dir, force_mock=CONFIG.force_mock_display)
        # First name is treated as most-recent so recency sizing is observable.
        # Each arg is "Sci" or "Sci|Common Name".
        birds = []
        for arg in args.once:
            sci, _, common = arg.partition("|")
            sci = sci.strip()
            birds.append({"scientific": sci, "common": common.strip(), "when": None,
                          "caption": panels.heard_caption(None),
                          "plate_path": resolve_plate(species_map, sci)})
        driver.show(to_panel(
            render_frame(birds),
            dither=CONFIG.dither, sharpen=CONFIG.sharpen, rotate=CONFIG.rotate,
            clean_bg=CONFIG.clean_bg, clean_ink=CONFIG.clean_ink,
        ))
        return 0

    Service().run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
