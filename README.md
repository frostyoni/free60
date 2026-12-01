# free60

Keeping a forgotten 360° camera alive, and giving it back to the world.

The **MADV Mini** (`com.madv.mini`) was a tiny USB-C panoramic camera from 2018.
It only ever worked through one Android app. The app is gone from Play, the
cloud endpoint (`api.madv360.com:9999`) is dead, and the hardware has been
abandoned. This project makes the camera work again — on Linux, with no app,
no cloud, and no Android.

> `free60` = **free** the **360** camera.

![The web UI: a live 360 view, with the stats panel showing 29.8 fps at 5.5 Mbit/s](assets/free60.jpg)

*Streaming: the camera's own H.264, 1920x960 at ~30 fps and 5.5 Mbit/s, nothing
dropped. The panel shows the real numbers — codec, bitrate from bytes actually
written, buffered range, dropped frames.*

![The same view with the camera asleep: bitrate 0.00, no subscribers, encoder off](assets/free60_paused.jpg)

*Idle: the encoder is off, the bitrate reads 0.00, there are no subscribers, and
the sparklines fall to nothing. This is what keeps the camera cool between
viewers — it is still on the USB bus and wakes on the next request.*

**Both shots predate a tidy-up of the interface.** The layout has moved since:
the view controls (auto-rotate, fullscreen, reset view, invert Y) now sit in the
header, the 360 / panorama tabs open the bottom row, and gain and gamma are new
sliders beside the stream quality. Nothing was taken away — every control is
still there, just rearranged and with shorter labels.

---

## What the device actually is

Marketing called it a 360 camera with "an app". The useful truth, recovered by
reverse-engineering the last surviving APK:

| | |
|---|---|
| SoC | Sunplus / iCatch **SPCA6350** family, RTOS (no Linux inside) |
| Host link | **USB-C tether only** — no Wi-Fi, no Bluetooth |
| USB class | Vendor-specific `ff/06/50` — Mass Storage **Bulk-Only Transport** |
| Command set | Vendor **SCSI** opcodes `0x7A` (act/read) and `0x7B` (write) |
| Live view | **H.264 High, 1920×960, ~30 fps** |
| Projection | **already-stitched equirectangular panorama (2:1)** |
| Firmware on unit | `v1.1126` — the exact image was shipped inside the APK |

The "heavy Android dependency" was never exotic. The camera is a USB SCSI
gadget; Android merely happened to be the only thing hosting it.

**Key discovery:** the camera accepts `start live view` and then answers "busy"
forever until it has been sent the full settings block (`7B 04 60`,
`WRITE_SET_ALL_SETTING`, bitrate 8). The app always sends it first. That single
message was the difference between a dead camera and a video stream.

Full protocol documentation: **[STATE.md](STATE.md)** — transport framing,
every opcode, reply layouts, and the mistakes made along the way.

---

## Status

Working, verified against real hardware:

- ✅ enumeration, session open/close, keep-alive, auto-recovery
- ✅ all settings read/write, date/time
- ✅ **live view — H.264 1920×960 @ ~30 fps**, decodes cleanly
- ✅ thumbnail download (272×272 JPEG)
- ✅ **full-resolution stills** — one press gives a 5376x2688 JPEG, pulled out
  of the camera and saved to `capture/` (also at `/api/photo.jpg`). Mine needs
  more 5 V than one port will give it during a capture, so it runs on a Y-cable:
  data to the host, power from a second source. Details under Stills
- ✅ **low-light tone** — gain and gamma in the 360 viewer's shader, with a
  reset. Free: the box still only relays the camera's H.264. The camera's own
  EV and filter settings store and do nothing to the preview
- ✅ browser demo with a drag-to-look 360° viewer
- ✅ **idle handling** — with no viewer the encoder is stopped (cool) and the
  next request brings the stream straight back; the device stays on the bus
- ✅ **low-CPU streaming.** The camera's own H.264 is handed to the browser
  untouched — WebCodecs when the page is a secure context, MediaSource
  otherwise. No re-encode in either path, and ffmpeg only runs while an MSE
  viewer is actually connected.
- ✅ **http and https on the same port**, so the decoder is a URL choice:
  `https://` gets WebCodecs (lower latency), `http://` gets MediaSource (more
  tolerant of jitter).
- ✅ **a virtual webcam** — the panorama projected to a flat view and published
  through v4l2loopback, so Zoom and friends see a normal camera.

### Stills

`7A 01 05` -> poll `7A 02 05` until done (~1 s) -> `7A 05 02` in 64 KiB pages
-> `7A 05 82`. Out comes a **5376x2688 equirectangular JPEG**, about 3.8 MB,
Exif `Make=MADV Model=FJ01SJPJ`. `madv-web.py` does the whole thing behind the
Take picture button.

Power is the catch. The camera declares 100 mA and then pulls a lot more for a
still; on one port the protection trips, the link dies mid-capture and the
picture with it. I run mine on a **USB Y-cable** — data to the host, 5 V from a
second source — and the capture then finishes in place with the live view never
stopping.

Two things that look like bugs and are not: the still comes from the preview's
YUV buffers, so a capture with live view stopped is valid but black, and the
host has to keep reading live-view frames while the capture and download run,
or the camera wedges until it is power-cycled. `STATE.md` has the measurements,
and the corrections to what I got wrong on the way.

Open:

- end-to-end recording — `7A 01 03` is accepted, nothing has been recorded and
  pulled back, and the unit's own storage is still unproven
- the firmware burn path — `docs/FIRMWARE-RECOVERY.md` says plainly that
  nothing has been flashed
- packaging — a V4L2-style device node so ordinary software can use the camera
  without the web demo

---

## Requirements

Any Linux box with a **free USB host port**. That is the only hard constraint —
the camera is tether-only (no Wi-Fi, no Bluetooth, no battery), so it has to be
physically plugged into the machine running this.

| Need | Why | Notes |
|---|---|---|
| Python 3.8+ | the driver | distro `python3-usb` is enough; no venv required |
| `libusb-1.0` | USB access | vendor-class device, no kernel driver binds it |
| udev rule | unprivileged access | `tools/60-madv-mini.rules` |
| `ffmpeg` | the MJPEG and mp4/MSE paths | **not needed for WebCodecs** (auto + https). Not installed by default; `--with-ffmpeg` to add it |

No compiler, no kernel module, no GPU, no bootloader work. x86_64, arm64 and
armv7 all work — the driver is pure Python over libusb.

Why Python rather than Rust: **[docs/DESIGN.md](docs/DESIGN.md)** — including
the measurements that say where Python is the wrong answer.

The story of the recovery, and the three things I got confidently wrong along
the way: **[docs/STORY.md](docs/STORY.md)**.

## Portability

| Platform | Status | Notes |
|---|---|---|
| Linux | **proven** | x86_64 (Debian/Ubuntu) and AArch64 (Armbian on S905X / S912 / H616 TV boxes) |
| macOS | expected, **untested** | needs `libusb` and pyusb. No driver binding should be needed — the camera is vendor-class, so macOS has nothing that would claim it |
| Windows | expected, **untested** | needs `libusb` plus a **WinUSB/libusbK driver bound to the camera** (Zadig). Windows has no driver for a class `0xff` device, so otherwise it sits there as an unknown device |

The driver itself is portable by construction: pure Python over pyusb, building
the USB Mass-Storage CBW/CSW envelope itself, with no kernel driver to satisfy.

**Linux-only pieces**, and nothing else:

- `tools/setup-host.sh` — apt and udev
- `tools/60-madv-mini.rules` — udev
- the `SG_IO` fallback transport — the default libusb transport is what
  everything actually uses

Trying it on Windows or macOS: install pyusb and libusb, run
`python tools/madv.py probe`, then the web demo. The first thing I would expect
to break is `os.read(ff.stdout.fileno())` in the capture loop — pipe semantics
differ on Windows — and `--mode mjpeg` would be the mode to start with.
Untested means untested, not "should be fine".

## Power and heat (read before trusting a port)

The camera's USB descriptors claim **Self Powered** and `bMaxPower = 100 mA`.
Do not believe them. There is **no battery**, and while live view is open the
ISP and the H.264 encoder run flat out.

**Actual current draw has not been measured** — that needs inline measurement
hardware this project does not have — but it is plainly well above 100 mA in
use, and the unit gets noticeably warm within minutes of streaming.

**A short USB extension lead is fine and often necessary.** The camera has to
stand upright to give a level panorama, and nobody has an upward-facing USB
port — so in practice it runs on a short passive extension. This project's unit
has been driven that way at a steady 30 fps without trouble. The risk is not
"an extension" as such, it is **weak or overloaded ports**: a busy unpowered
hub, a very long or thin cable, or a port already near its budget.

Failure is misleading. Under-volted, the camera still enumerates and still
acknowledges commands, but never produces a frame — or wedges part-way through
one. A brownout looks exactly like a firmware bug.
- If `probe` and `info` work but `live` stays silent, suspect power before you
  suspect code.
- It has no battery and no soft power switch, so **unplugging is the only hard
  reset** and the only way to fully discharge it.

The capture loop is the other half of the heat story. When the camera cannot be
opened it used to retry every 2 s, forever: on this unit that produced **6,130
retries over 3.5 days** with the camera claimed and powered the whole time —
warm to the touch, never a frame, and in the end it stopped enumerating at all
(descriptors timed out, then it fell back to full-speed). It now backs off
(2 s → 60 s) and **gives up after 30 consecutive failures**, exiting so the
service manager decides what to do. If you supervise it, keep the limits sane
(`Restart=on-failure`, `StartLimitBurst=`/`StartLimitIntervalSec=`) — otherwise
the restart loop simply becomes the new retry loop. A camera that fails to open
is not going to fix itself, and it should not be kept warm trying.

## Quick start

```bash
git clone <this repo> free60 && cd free60

./tools/setup-host.sh --dry-run   # see what it would change
./tools/setup-host.sh             # libusb, pyusb, udev rule, then probe

<pybin> tools/madv.py info                # expect fw_version = v1.1126
<pybin> tools/madv.py live -n 5 -o live.h264
ffplay live.h264
```

`<pybin>` is whatever the setup script prints at the end: either `python3` or
`./.venv/bin/python`, depending on whether your distro ships pyusb.

- Full deployment checklist, services and firewall traps:
  **[docs/DEPLOY.md](docs/DEPLOY.md)**
- Agent-facing constraints and danger list: **[AGENTS.md](AGENTS.md)**

### Web demo

```bash
./.venv/bin/python tools/madv-web.py --port 8901 --bind <lan-ip> --mode auto --https
```

That is the setup I would use. Press `s` in the page for the full stats panel.

| Mode | What the server does | Good for |
|---|---|---|
| **`auto`** | relays raw H.264; starts ffmpeg only if a viewer asks for mp4 | **what I would use** - the page picks per browser. Not the CLI default (that is still `mjpeg`) |
| `mjpeg` | transcodes to JPEG | any browser, no WebCodecs, no certificate |
| `fmp4` | remuxes to fragmented MP4 (`-c:v copy`) | MSE without the auto machinery |
| `webcodecs` | relays raw H.264, nothing else | forcing the lowest-latency path |

**One port, both schemes.** With `--https` the server peeks the first byte on
each connection: a TLS ClientHello gets wrapped, a plain HTTP request is served
as-is. So the *URL* selects the decoder:

| URL | Transport | Decoder | Latency |
|---|---|---|---|
| `https://<host>:8901` | TLS | **WebCodecs** | lowest — each access unit goes straight to the decoder |
| `http://<host>:8901` | plain | **MediaSource** | higher — MSE buffers ahead by design, but rides out jitter |

For `--https` the server generates a self-signed certificate on first run (SANs
for every local address, key at `0600`, in `certs/`, gitignored). The browser
warns once; accept it and `VideoDecoder` exists. No CA, no tailnet, no reverse
proxy — which matters, because a tailnet certificate would only help tailnet
devices. Pass `--cert`/`--key` to use a real one instead.

Drag to look around, scroll/pinch to zoom, double-click to reset. The "flat
panorama" tab shows the raw 2:1 equirectangular frame.

#### Flat view (server-side, on the GPU)

The server can reproject a live frame itself, without a browser doing the
maths — useful for snapshots, for headless use, and for checking what the
camera sees from a script:

| URL | Returns |
|---|---|
| `/flat.png` | perspective view as PNG, written by the tool (~10 ms on the box used here, preferred) |
| `/flat.jpg` | same, re-encoded to JPEG with ffmpeg (~1.2 s more on the box used here) |
| `/api/flat-status` | JSON: tool path, whether EGL/GLES is usable, renderer, last error |

All parameters are clamped server-side:

| param | meaning | range | default |
|---|---|---|---|
| `yaw` | look direction; 0 is the centre of the equirect | wrapped to ±180 | `0` |
| `pitch` | up/down | ±89 | `0` |
| `fov` | field of view across the **wider** axis | 20–150 | `90` |
| `w`, `h` | output pixels; if `w*h` exceeds 2.5 MP, `h` is reduced to fit | 160–1920, 90–1080 | `1280`, `640` |

`yaw +90` looks at `u=0.75` of the source image, which makes the projection
checkable numerically as well as by eye. Rendering happens **only when asked**
(one at a time; a second caller gets `503 busy`), and decoding, projection and
encoding all run on the GPU through EGL — Mali on the TV box this was built
against, but nothing in the path is board-specific. The camera's access units
are decoded directly, so this works in `webcodecs` mode where `/frame.jpg`
(which needs the MJPEG path) has nothing to offer.

It needs `equirect2flat` installed (default `/usr/local/bin/equirect2flat`,
override with `FLAT_TOOL`). Any Linux with EGL/GLES will do — a desktop or
laptop GPU needs nothing special, and the tool takes a surfaceless context, so
no display, X server or desktop session is involved. Without the tool, or
without a usable GPU, the endpoint returns `503` and nothing else on the page is
affected.

One board-specific quirk, in case your hardware shares it: on the TV box this
was developed against, panfrost sometimes never binds at boot
(`panfrost 1800000.gpu: deferred probe timeout ... probe failed with error
-110`). Every GPU path then quietly disappears and the endpoint answers
`503 ... no usable EGL/GLES device`. Reload the module to recover —
`sudo modprobe -r panfrost && sudo modprobe panfrost`, with `card1` and
`renderD128` appearing as the proof — and do it at boot if your board shows the
same deferred probe. On a PC, ignore this paragraph.

It stops streaming when nobody is watching (`--idle-timeout`, default 60 s) and
wakes on the next request — see the heat note below. The **Sleep camera**
button does it immediately, and its first job is to drop the page's own stream,
because any viewer traffic counts as a reason to wake.

**Stats panel** (`s`): which path and decoder are in use, server fps, frame
count, a real byte-rate measured from bytes the server wrote, resolution,
readyState, buffered range, dropped frames and drop rate, decoder queue depth,
end-to-end latency, whether ffmpeg is available — plus sparklines for fps,
bitrate and latency. It reads exposed state rather than inventing numbers, and
a **copy** button puts the whole thing on the clipboard for bug reports.

**Firewall note:** if the host runs a firewall, open the port before anything
can reach it. On nftables reload **with a delete first** — `nft -f` on an
existing table *appends* and silently duplicates every rule:

```bash
sudo nft delete table inet <table> && sudo nft -f <your-rules-file>.nft
```

Then verify from **another host**. A listener on localhost proves nothing about
the firewall or the LAN path.

### Feeding something other than a browser

The camera's own H.264 is available as a plain fragmented MP4 that any player
can read — ffmpeg, VLC, OBS, a bare `<video src>`:

```
http://<host>:8901/live.mp4
```

To make it an ordinary **webcam**, run this on the machine that wants the
camera (not the one it is plugged into), which needs `v4l2loopback`:

```bash
./tools/virtual-cam.sh --src http://<host>:8901/live.mp4
```

It projects the equirectangular panorama to a flat 95-degree view with ffmpeg's
`v360` filter, so Zoom and friends see a normal camera rather than a warped
panorama. `--raw` leaves it unprojected.

### Home Assistant and small clients

The examples below use port `8901`, which is the server's default — substitute
whatever you passed to `--port` if you changed it.

The GPU flat view is the friendliest thing to point a small client at: it works
in every mode (it decodes the camera's own access units), it returns one
image, and there is no transcode to keep alive. It is **on demand and
single-flight** though — a render costs roughly 1–7 s of GPU and a second
caller gets `503 busy` — so poll it slower than it renders, and ask for a small
frame rather than a full-size one.

**Home Assistant, stills.** Settings → Devices & services → Add integration →
"Generic camera", and use the flat view as the still image URL:

```
http://<host>:8901/flat.jpg?yaw=0&pitch=0&fov=90&w=640&h=360
```

**Home Assistant, live MJPEG.** This one needs `--mode mjpeg`, because the
server then transcodes continuously — that is the hot option, see *Power and
heat*. It is YAML-only:

```yaml
camera:
  - platform: mjpeg
    name: 360 camera (live)
    mjpeg_url: http://<host>:8901/stream.mjpg
```

**Microcontrollers (ESP32 and friends).** Fetch a small flat frame on a timer,
never faster than the render, and add `t=` if your client caches:

```c
char url[160];
snprintf(url, sizeof url,
         "http://%s:8901/flat.jpg?yaw=0&pitch=0&fov=90&w=320&h=180&t=%lu",
         CAM_HOST, (unsigned long)time(NULL));
```

Anything that speaks H.264 wants `/live.mp4` (fragmented MP4, no transcode) —
go2rtc, OBS, VLC. The other image endpoints (`/stream.mjpg`, `/frame.jpg`,
`/thumb.jpg`, `/api/snapshot.jpg`) all depend on the MJPEG transcode, so in
`auto`/`webcodecs` mode they answer `503` or `404` rather than quietly
returning nothing. `GET /api/flat-status` is the cheap health check: it says
whether EGL/GLES is usable and what the last error was.

### Tools

| File | Purpose |
|---|---|
| `tools/madv.py` | host driver + CLI (probe/info/live/photo/thumb/shoot/record/sleep/poweroff/raw/dump) |
| `tools/madv-web.py` | HTTP/HTTPS server + 360° browser demo |
| `tools/setup-host.sh` | installs libusb, pyusb, the udev rule, optionally the systemd unit |
| `tools/recover.sh` | software replug: reset, unbind/bind, restart the service |
| `tools/still-probe.py` | one capture → download pass, printing what every step returned |
| `tools/virtual-cam.sh` | publish the stream as a V4L2 webcam (viewer-side) |
| `tools/axml.py` | standalone Android binary-XML parser (used to read the APK manifest) |
| `tools/60-madv-mini.rules` | udev rule for `464a:4d02` |

`madv.py` deliberately has **no dependencies beyond pyusb** — it builds the
Bulk-Only CBW/CSW envelope by hand, because the camera declares a vendor class
and no kernel driver will bind it.

---

## Reporting a problem

Open an issue. What makes one useful:

- **the numbers.** Open the page, press `s`, press **copy** — that puts the
  whole stats panel on your clipboard including your browser's user agent.
- `<pybin> tools/madv.py info` — the firmware version matters. Everything here
  was measured on **v1.1126**.
- whether it also happens with `--mode fmp4` or `--mode mjpeg`, if you can
  switch. That single data point separates "the camera" from "the transport".

Two things worth checking before you file it:

- **a capture needs more power than one port gives.** On a single port the
  protection trips (VBUS to zero), the camera drops off the bus mid-capture and
  comes back on its own - on a powered hub too, because the limit is per port.
  A Y-cable fixes it. The page reopens the stream by itself either way, so if
  it does stay black that is a bug.
- **a black page over `http://`** is the secure-context rule, not a fault: use
  `--https`, or `--mode fmp4`.

The open items above are honest about what does not work. If your problem is
one of those, an issue saying "also happens here, fw vX" is still worth filing —
it is how a sample size of one becomes a sample size of many.

---

## Preservation

`firmware/fw11126.zip` is the camera's own firmware, extracted from
`res/raw/` inside the app. It is the insurance policy: if a unit bricks, this is
the image to restore it with. The unit in hand reports `v1.1126`, the exact
match.

`reference/shaders/` holds the app's original GLSL — the spherical projection is
documented there rather than lost.

The original APK is **not** committed (38 MB). Keep a copy; it is the only
surviving description of this device. APKPure hosts it (package com.madv.mini).

If a unit ever bricks, [docs/FIRMWARE-RECOVERY.md](docs/FIRMWARE-RECOVERY.md)
records the recovered flash protocol — read the warnings there first, it is a
last resort and has never been executed.

---

## Notes for the future

- **The camera runs hot.** Streaming keeps the ISP and the H.264 encoder
  running flat out, so a plug-in unit gets noticeably warm within minutes. It
  is not a fault. To cool it, **stop live view** (`7A 01 02`) — that stops the
  encoder and leaves the camera on the bus, ready to resume.
- **Do not `close_session` (`7A 00 02`) to save power.** It powers the camera
  down and it **leaves the USB bus**; getting it back needs a physical replug.
  `madv.py sleep` does this deliberately — use it when putting the unit away,
  not as an idle mode. The web demo only ever stops live view.
- The camera **wedges** after long experiment runs and stops answering. It has
  no battery, so a physical unplug/replug is the only reset.
- `0xFF` in a reply means "asleep" — re-send open communication. The driver
  does this automatically.
- **A live-view frame is not always one reply.** Above 65504 bytes the camera
  splits it across several, marking the last with flag `[1] == 1`. Treating each
  reply as a whole access unit hands a decoder half a frame — and because H.264
  codes macroblocks in raster order, what goes missing is the **bottom** of the
  picture. That cost a day: it looked like a projection bug at the nadir, and
  only appeared on the WebCodecs path, because the mp4 path simply concatenates
  the byte stream.
- A reply beginning `0x31 0x01 0x02 0x00` in a downloaded JPEG is a vendor tag
  the official app zeroes out before saving.
- Place the camera **upright** if you want the panorama horizon level; on its
  side the whole panorama is rolled 90°. Learned that the hard way because my workstation is upright, so the ports are sideways.

---

## License

[MIT](LICENSE) for the driver, the web demo and these docs — use it, ship it,
fork it.

That license does **not** extend to material recovered from the vendor's app:
the firmware image, the extracted GLSL and the USB filter stay their owner's
copyright and are included only for interoperability and preservation. See
[NOTICE](NOTICE) for the specifics.

The point of this project is that the hardware outlives the app. Take the code,
take the protocol, and go keep a forgotten camera alive.
