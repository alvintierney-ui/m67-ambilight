#!/usr/bin/env python3
"""
M67 Ambilight v2.0 — changes your keyboard's RGB live based on your screen.

How it works
  1. Captures your screen ~45x per second (Pillow ImageGrab — no extra deps)
  2. Averages the whole screen into one color (skipping black bars) —
     all math runs in PIL's C code, Python only sees the final average
  3. Streams it to the M67 JadeStone keyboard over VIA raw-HID (hidapi)
     - keyboard must be connected by USB cable (not 2.4G dongle / Bluetooth)

No settings needed: starts syncing on launch, fades smoothly between
colors, goes dark with the screen (1:1 with the screen's brightness),
and restores your keyboard's original lighting when you close the window.

Run:  python ambilight.py
"""
import colorsys
import math
import os
import socket
import sys
import threading
import time
import tkinter as tk
import traceback

import hid
from PIL import Image, ImageGrab, ImageStat

VERSION = "2.1"

if getattr(sys, "frozen", False):
    # running as a PyInstaller exe: __file__ points into a temp extraction
    # dir that VANISHES on exit — keep the log next to the real exe instead
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "ambilight.log")


def log(msg):
    """Append a line to ambilight.log (pythonw has no console, so this is
    the only way failures become visible). Auto-trims itself so it can
    never grow unbounded. Never raises."""
    try:
        try:
            big = os.path.getsize(LOG_FILE) > 65536
        except OSError:
            big = False
        if big:
            try:
                os.replace(LOG_FILE, LOG_FILE + ".old")
            except OSError:
                pass
        with open(LOG_FILE, "a") as f:
            f.write(time.strftime("%H:%M:%S ") + str(msg) + "\n")
    except Exception:
        pass

# --------------------------------------------------------------------------
# Keyboard link (VIA protocol, custom channel 3 = RGB on the M67 firmware)
# --------------------------------------------------------------------------
VENDOR_ID = 0xFFFE
PRODUCT_ID = 0x0082
USAGE_PAGE = 0xFF60
CH = 3  # M67 firmware: RGB lighting lives on VIA custom channel 3

CMD_CUSTOM_SET = 0x07
CMD_CUSTOM_GET = 0x08
VID_BRIGHTNESS = 1
VID_EFFECT = 2
VID_SPEED = 3
VID_COLOR = 4  # hue, sat


class KbdLink:
    """Raw-HID link to the M67's VIA interface with save/restore support."""

    def __init__(self):
        self.h = None
        self._lock = threading.Lock()
        self.saved = None

    def open(self):
        """Find the M67's VIA raw-HID interface. Known VID/PID pairs are
        tried first; then any raw-HID device that actually answers the VIA
        lighting handshake (the board may enumerate under different IDs).
        The 2.4G dongle appears on the bus too but does NOT speak VIA, so
        it fails the handshake and is skipped."""
        devs = [d for d in hid.enumerate() if d["usage_page"] == USAGE_PAGE]
        known = []
        unknown = []
        for d in devs:
            (known if (VENDOR_ID, PRODUCT_ID) in
             ((d["vendor_id"], d["product_id"]),
              (0x342D, d["product_id"])) else unknown).append(d)
        for d in known + unknown:
            try:
                self.h = hid.device()
                self.h.open_path(d["path"])
                ch = self._find_channel()
                if ch is not None:
                    self.ch = ch
                    return ch
            except Exception:
                pass
            self.close()
        raise RuntimeError(
            "M67 not found — plug it in with the USB cable "
            "(2.4G dongle / Bluetooth won't work).")

    def _find_channel(self):
        """Return the VIA custom channel that carries RGB lighting, or None."""
        for ch in (CH, 2, 4, 1):
            try:
                r = self._tx([CMD_CUSTOM_GET, ch, VID_COLOR])
            except Exception:
                return None
            if r and r[0] == CMD_CUSTOM_GET and r[1] == ch and \
               (r[3] or r[4]):
                return ch
        return None

    def _tx(self, payload, timeout_ms=60):
        """Write a report (report-id 0 prepended) and read the response.
        The read doubles as the queue drain (stale responses would corrupt
        the next read) — no artificial delay needed."""
        with self._lock:
            self.h.write(bytes([0x00] + list(payload)))
            return self.h.read(32, timeout_ms=timeout_ms)

    def snapshot(self):
        r = self._tx([CMD_CUSTOM_GET, self.ch, VID_COLOR])
        mode = self._tx([CMD_CUSTOM_GET, self.ch, VID_EFFECT])
        bright = self._tx([CMD_CUSTOM_GET, self.ch, VID_BRIGHTNESS])
        self.saved = {
            "hue": r[3] if r and len(r) > 4 else 0,
            "sat": r[4] if r and len(r) > 4 else 0,
            "mode": mode[3] if mode and len(mode) > 3 else 0,
            "brightness": bright[3] if bright and len(bright) > 3 else 255,
        }
        return self.saved

    # On this QMK-style firmware, effect mode 1 = solid color, mode 0 = off
    # (mode 0 ignores color writes entirely — discovered by sweeping all 18
    # modes: only mode 0 refused to store hue/sat).
    SOLID_MODE = 1

    def set_mode_solid(self):
        """Switch the keyboard into solid-color mode (send ONCE, not per
        frame — each mode-set makes the firmware blank for an instant, so
        spamming it strobes the LEDs and can overflow the firmware)."""
        self._tx([CMD_CUSTOM_SET, self.ch, VID_EFFECT, self.SOLID_MODE])

    def get_mode(self):
        """Read the current effect mode (SOLID_MODE = solid color)."""
        r = self._tx([CMD_CUSTOM_GET, self.ch, VID_EFFECT])
        return r[3] if r and len(r) > 3 else None

    def set_color(self, r8, g8, b8):
        """Stream color (hue/sat) AND a brightness level that is 1:1 with
        the screen average's brightness. The max channel of the average
        IS its brightness: a grey screen at level 128 dims the keyboard
        to 128 (50%), black -> 0 (LEDs off), white -> 255 (full).
        Saturated colors keep their max channel high, so a fullscreen
        color still glows bright. (Brightness must be sent at all because
        sat=0 renders as WHITE on this firmware, not dark.)"""
        hue, sat, _ = colorsys.rgb_to_hls(r8 / 255, g8 / 255, b8 / 255)
        bright = max(0, min(255, max(r8, g8, b8)))
        self._tx([CMD_CUSTOM_SET, self.ch, VID_BRIGHTNESS, bright])
        self._tx([CMD_CUSTOM_SET, self.ch, VID_COLOR,
                  int(hue * 255) & 0xFF, int(sat * 255) & 0xFF])

    def restore(self):
        if not self.saved:
            return
        s = self.saved
        self._tx([CMD_CUSTOM_SET, self.ch, VID_EFFECT, s["mode"]])
        self._tx([CMD_CUSTOM_SET, self.ch, VID_BRIGHTNESS,
                  s.get("brightness", 255)])
        self._tx([CMD_CUSTOM_SET, self.ch, VID_COLOR, s["hue"], s["sat"]])

    def close(self):
        if self.h:
            try:
                self.h.close()
            except Exception:
                pass
            self.h = None


# --------------------------------------------------------------------------
# Screen color extraction (all C-speed, zero per-pixel Python loops)
# --------------------------------------------------------------------------
BLACK_CUT = 24    # pixels below this level are "black bars" — ignored for color
ANALYZE_W = 160   # downscale width for analysis (color stats don't need more)


class ScreenColor:
    """Captures the screen and reduces it to one average color. Every
    heavy step (downscale, black-mask, channel sums) runs inside PIL's C
    code — Python only ever sees the finished average."""

    def sample(self):
        """One full-screen grab, downscaled once to ~160px wide. That is
        14k pixels instead of 2M — 100x+ less data for identical averages."""
        im = ImageGrab.grab()
        return im.resize(
            (ANALYZE_W, max(1, im.height * ANALYZE_W // im.width)),
            Image.BILINEAR)

    @staticmethod
    def dominant(im, boost_sat=1.8, min_sat=0.45):
        """Whole-screen average that IGNORES pure-black pixels, then a
        saturation boost with a FLOOR so colors stay vivid. Black bars /
        black desktop edges are skipped so they don't drag the color
        down; the keyboard's BRIGHTNESS register carries how dark the
        average is, so grey screens dim the keys 1:1 and black turns
        them off. Neutrals (white/grey/black) pass through untouched —
        the sat floor must not apply (grey has no hue; it would turn red)."""
        im = im.convert("RGB")
        gray = im.convert("L")
        mask = gray.point(lambda v: 0xFF if v >= BLACK_CUT else 0)
        n = mask.histogram()[0xFF]
        if n == 0:                      # whole screen is black
            return (0, 0, 0)
        r, g, b = ImageStat.Stat(im, mask).mean
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        if s < 0.06:
            # NEUTRAL screen (white, grey, near-grey): pass through
            # untouched at ANY lightness — brightness carries its level 1:1.
            return (int(round(r)), int(round(g)), int(round(b)))
        s = max(min_sat, min(1.0, s * boost_sat))
        r2, g2, b2 = colorsys.hls_to_rgb(h, l, s)
        return (int(r2 * 255), int(g2 * 255), int(b2 * 255))


# --------------------------------------------------------------------------
# Sync engine
# --------------------------------------------------------------------------
TARGET_FPS = 45      # capture/update rate
MIN_HOLD = 0.08      # min time between keyboard writes (~12 writes/s max)
SMOOTH_TAU = 0.12    # fade speed (changes settle in ~half a second)
SNAP_JUMP = 60       # scene-change jump above this snaps instead of fading


class AmbilightEngine(threading.Thread):
    def __init__(self, kbd, screen, on_color=None, on_error=None,
                 min_hold=MIN_HOLD):
        super().__init__(daemon=True)
        self.kbd = kbd
        self.screen = screen
        self.on_color = on_color or (lambda rgb: None)
        self.on_error = on_error or (lambda msg: None)
        self.running = threading.Event()
        self.min_hold = min_hold        # min time between keyboard writes

    def stop(self):
        self.running.clear()

    def run(self):
        try:
            self._run()
        except Exception:
            log("ENGINE CRASHED:\n" + traceback.format_exc())

    def _run(self):
        self.running.set()
        self.kbd.set_mode_solid()          # once — NOT every frame
        cur = (0, 0, 0)      # smoothed color gliding toward the target
        last = (0, 0, 0)     # last color actually sent to the keyboard
        last_sent = 0.0
        last_check = 0.0
        TOL = 8              # ignore sub-tolerance color noise
        frame = 1.0 / TARGET_FPS

        while self.running.is_set():
            t0 = time.time()
            try:
                im = self.screen.sample()
                rgb = self.screen.dominant(im)
            except Exception:
                log("LOOP ERROR (sample/dominant):\n" + traceback.format_exc())
                time.sleep(0.25)
                continue

            now = time.time()
            # GLIDE toward the target instead of snapping: exponential
            # smoothing so scene changes fade smoothly like a real
            # ambilight. Big jumps (scene cut, fullscreen toggle) snap
            # immediately so the board never lags behind a hard switch.
            dt = now - getattr(self, "_tprev", now)
            self._tprev = now
            alpha = 1.0 - math.exp(-max(0.0, dt) / SMOOTH_TAU)
            if max(abs(rgb[i] - cur[i]) for i in range(3)) > SNAP_JUMP:
                cur = rgb
            else:
                cur = tuple(int(cur[i] + (rgb[i] - cur[i]) * alpha)
                            for i in range(3))
            # send when the smoothed color moved beyond tolerance,
            # rate-limited by min_hold. Brightness rides INSIDE rgb (its
            # max channel), so a grey screen darkening past tolerance
            # pushes an update here just like a color change does.
            if now - last_sent >= self.min_hold and any(
                    abs(cur[i] - last[i]) > TOL for i in range(3)):
                if self._send(cur):
                    last = cur          # only mark sent on SUCCESS, so a
                    last_sent = now     # dropped keyboard is retried and
                    if now - getattr(self, "_lastlog", 0) >= 1.0:
                        self._lastlog = now
                        log("sent #%02x%02x%02x" % cur)
            # keep-alive: every ~5s verify the keyboard is STILL in solid
            # mode (a shortcut or the firmware can switch it back to an
            # effect). Skipped right after a real write — every write
            # response already proves the link is alive.
            if now - last_check >= 5.0 and now - last_sent >= 1.0:
                last_check = now
                try:
                    if self.kbd.get_mode() != self.kbd.SOLID_MODE:
                        self.kbd.set_mode_solid()
                except Exception:
                    pass

            self.on_color(cur)
            # heartbeat so we can tell the engine is alive from the log
            if now - getattr(self, "_hb", 0) >= 5.0:
                self._hb = now
                log("heartbeat: color=%s" % (cur,))
            elapsed = time.time() - t0
            time.sleep(max(0.0, frame - elapsed))

    def _normalize(self, rgb):
        """Pass the color through UNTOUCHED. No brightness floor, no
        correction — if the screen goes black, the keyboard goes black too.
        The keyboard mirrors the screen exactly."""
        return rgb

    def _send(self, rgb):
        """Return True on success. On failure, count consecutive failures;
        if the keyboard was yanked out mid-sync, log once and stop the
        engine so the UI can show it instead of flooding the log."""
        try:
            self.kbd.set_color(*rgb)
            return True
        except Exception as e:
            self._send_fails = getattr(self, "_send_fails", 0) + 1
            if self._send_fails == 1:
                log("send failed: %r (keyboard unplugged?)" % (e,))
            if self._send_fails > 20:   # ~2s of failed writes
                self.on_error("Keyboard lost connection - plug it back in")
                self.stop()
            return False


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
SINGLETON_PORT = 47811  # localhost port used to detect a second instance


class App(tk.Tk):
    def __init__(self):
        # single-instance guard: two copies fighting over the keyboard's
        # HID interface makes it look dead, so refuse to start a second one
        self._guard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._guard.bind(("127.0.0.1", SINGLETON_PORT))
            self._guard.listen(1)
        except OSError:
            tk.Tk.__init__(self)
            self.title("M67 Ambilight")
            tk.Label(self, text="M67 Ambilight is already running.\n"
                               "Check your taskbar.",
                     fg="#a00", font=("Segoe UI", 11)).pack(padx=30, pady=30)
            self.after(2500, self.destroy)
            self.mainloop()
            raise SystemExit(1)
        super().__init__()
        self.title("M67 Ambilight v%s" % VERSION)
        self.geometry("460x360")
        self.resizable(False, False)
        self.kbd = KbdLink()
        self.engine = None

        tk.Label(self, text="M67 Ambilight",
                 font=("Segoe UI", 16, "bold")).pack(pady=(14, 2))
        self.status = tk.Label(self, text="Keyboard: not connected",
                               fg="#a00", font=("Segoe UI", 10))
        self.status.pack()

        self.swatch = tk.Canvas(self, width=360, height=70, bg="#111",
                                highlightthickness=1, highlightbackground="#333")
        self.swatch.pack(pady=10)
        self.swatch_label = tk.Label(self, text="screen color appears here",
                                     fg="#888", font=("Segoe UI", 9))
        self.swatch_label.pack()

        row = tk.Frame(self)
        row.pack(pady=6)
        self.btn = tk.Button(row, text="Start sync", width=14,
                             command=self.toggle, bg="#2d7", fg="black",
                             font=("Segoe UI", 11, "bold"))
        self.btn.pack(side="left", padx=6)

        tk.Label(self, text="No settings needed - it just works",
                 fg="#666", font=("Segoe UI", 9)).pack(pady=(0, 8))

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        log("app started v%s" % VERSION)
        # auto-start: connect to the keyboard and begin syncing on launch
        self.after(800, self.auto_start)

    # ---- actions ----
    def auto_start(self):
        """Try to connect + sync. If the keyboard isn't there yet (still
        waking up, just plugged in), retry every 3s until it is."""
        if self.engine and self.engine.is_alive():
            return
        try:
            self.toggle()
        except Exception:
            log("auto_start failed:\n" + traceback.format_exc())
        if not (self.engine and self.engine.is_alive()):
            self.status.config(
                text="Waiting for keyboard - plug in via USB cable...",
                fg="#a50")
            self.after(3000, self.auto_start)

    def toggle(self):
        if self.engine and self.engine.is_alive():
            self.engine.stop()
            self.engine.join(timeout=1.5)
            self.engine = None
            self.btn.config(text="Start sync", bg="#2d7")
            self.status.config(text="Stopped — keyboard restored", fg="#a50")
            try:
                self.kbd.restore()
            except Exception:
                pass
            return
        try:
            if not self.kbd.h:
                self.kbd.open()
                self.kbd.snapshot()
                log("connected, VIA channel %d, saved %s"
                    % (self.kbd.ch, self.kbd.saved))
                self.status.config(
                    text="Connected — VIA channel %d" % self.kbd.ch, fg="#070")
        except Exception as e:
            log("connect error: %r" % (e,))
            self.status.config(text="Keyboard error: %s" % e, fg="#a00")
            return
        self.engine = AmbilightEngine(
            self.kbd,
            ScreenColor(),
            on_color=self._show_color,
            on_error=self._on_engine_error)
        self.engine.start()
        self.btn.config(text="Stop sync", bg="#e55")
        self.status.config(text="Syncing — live", fg="#070")
        log("sync started: solid mode")
        self._recheck = None

    def _on_engine_error(self, msg):
        """Called from the engine thread when the keyboard drops mid-sync.
        Reset the keyboard link and start retrying so plugging it back in
        just works."""
        log("engine error: %s" % msg)
        try:
            self.after(0, self._reconnect)
        except tk.TclError:
            pass

    def _reconnect(self):
        self.engine = None
        self.btn.config(text="Start sync", bg="#2d7")
        try:
            self.kbd.close()
        except Exception:
            pass
        self.auto_start()

    def _show_color(self, rgb):
        now = time.time()
        if now - getattr(self, "_last_ui", 0) < 0.12:
            return  # throttle swatch to ~8 fps so Tk doesn't drown
        self._last_ui = now

        def ui():
            self.swatch.delete("all")
            self.swatch.create_rectangle(0, 0, 360, 70,
                                         fill="#%02x%02x%02x" % rgb,
                                         width=0)
            self.swatch_label.config(
                text="#%02x%02x%02x  brightness %d%%"
                % (rgb + (max(rgb) * 100 // 255,)))
        try:
            self.after(0, ui)
        except tk.TclError:
            pass

    def on_close(self):
        log("app closing")
        if self.engine and self.engine.is_alive():
            self.engine.stop()
            self.engine.join(timeout=1.5)
        try:
            self.kbd.restore()
        except Exception:
            pass
        self.kbd.close()
        try:
            self._guard.close()
        except Exception:
            pass
        self.destroy()


def main():
    try:
        app = App()
        app.mainloop()
    except SystemExit:
        raise
    except Exception:
        # a windowed exe has no console — without this, a startup crash
        # would die silently with nothing in the log to debug from
        log("FATAL CRASH:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
