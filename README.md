# M67 Ambilight

Maps a USB keyboard's RGB backlight to the average colour and brightness of your screen,
updated live.

- Full-screen colour -> that colour, full brightness
- Black screen -> LEDs off
- Letterboxed video -> content colour, black bars ignored
- Scene changes fade in ~0.3s; hard cuts snap

## Requirements

- The keyboard connected over **USB cable** - the 2.4 GHz dongle and Bluetooth do not expose
  the lighting controls. The app retries every 3 seconds until the cable is plugged in, and
  reconnects if it is pulled.
- Closing the window restores the keyboard's original lighting.

## Run it

Double-click **M67 Ambilight.exe**. No settings, no install step; it starts syncing on launch.

## Build from source

- Python 3 with the dependencies imported in `ambilight.py`
- `M67 Ambilight.spec` is the PyInstaller spec used to produce the standalone exe

Made by Alvin.
