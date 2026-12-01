#!/usr/bin/env python3
"""
madv-web.py - live web demo for the MADV Mini 360 camera on Linux.

Runs a small HTTP server that pulls the camera's H.264 live view over USB,
transcodes it to MJPEG with ffmpeg, and serves:

    /                 demo page (live view + 360 look-around viewer)
    /stream.mjpg      multipart JPEG stream
    /frame.jpg        latest raw dual-fisheye frame
    /api/info         camera identity / status JSON
    /api/shutter      POST - trigger a still capture
    /api/snapshot.jpg latest frame as a download

Usage:
    ./.venv/bin/python tools/madv-web.py --port 8901
then open http://<this-host>:8901/
"""

import argparse
import json
import signal
import os

# liveview quality (camera settings block). res: 9=1920x960, 10=1280x640, 11=3840x1920
VIDEO_RES = 9
VIDEO_BITRATE = 8
QUALITY_FILE = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "state", "quality.json")
import shutil
import socket as _socket
import ssl
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import madv


# =======================================================================
# capture: USB -> ffmpeg -> latest MJPEG frame
# =======================================================================
class Capture:
    def __init__(self, scale_width=1920, quality=5, idle_timeout=60,
                 mode="mjpeg"):
        self.mode = mode              # 'auto' | 'mjpeg' | 'webcodecs' | 'fmp4'
        self.ffmpeg_ok = shutil.which("ffmpeg") is not None
        self.mp4_init = b""
        self._mp4_ready = False
        self.subs = []                # access-unit subscribers (webcodecs)
        self.subs_frag = []           # fragment subscribers (mp4/MSE)
        self.want_mp4 = 0.0           # last time someone asked for mp4
        self.subs_lock = threading.Lock()
        self.scale_width = scale_width
        self.idle_timeout = idle_timeout
        self.quality = quality
        self.latest = None            # latest JPEG bytes
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.frames = 0
        self.bytes_out = 0      # bytes actually written to viewers
        self.fps = 0.0
        self._fps_t0 = None
        self._fps_n = 0
        self.info = {}
        self.error = None
        self.running = True
        self._pending = None
        self.last_request = time.time()
        self.streaming = False
        self.reconfig = threading.Event()   # set to re-arm the camera
        self._frame_acc = bytearray()   # multi-chunk frames are assembled here
        self._last_frame_t = 0.0
        self._frame_dt = 0.033      # EMA of the gap between frames
        self._poll_errors = 0       # consecutive failed frame polls
        self.stream_gen = 0         # bumped on every successful re-arm
        self.sleep_now = False
        self.latest_thumb = None
        self.last_shutter = None
        self.last_photo = None      # the full still, as downloaded
        self.photo_at = 0.0
        self.ff = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def subscribe(self, kind="au"):
        q = deque(maxlen=120)
        with self.subs_lock:
            (self.subs if kind == "au" else self.subs_frag).append(q)
        if kind == "frag":
            self.want_mp4 = time.time()
        return q

    def unsubscribe(self, q, kind="au"):
        with self.subs_lock:
            lst = self.subs if kind == "au" else self.subs_frag
            if q in lst:
                lst.remove(q)

    def publish(self, au):
        with self.subs_lock:
            subs = list(self.subs)
        for q in subs:
            q.append(au)
        now = time.time()
        self.frames += 1
        if self._fps_t0 is None:
            self._fps_t0, self._fps_n = now, 0
        self._fps_n += 1
        if now - self._fps_t0 >= 2.0:
            self.fps = self._fps_n / (now - self._fps_t0)
            self._fps_t0, self._fps_n = now, 0

    # -- the ffmpeg encoder (H.264 in on stdin, JPEGs out on stdout) --
    def _spawn_ffmpeg(self):
        vf = f"scale={self.scale_width}:-2" if self.scale_width else None
        # NOTE: -vsync 0 is required (image2pipe mjpeg dedupes to ~2 frames
        # without it).  Do not use -probesize/-analyzeduration here: I join
        # the H.264 stream mid-flight and a tiny probe size makes ffmpeg
        # give up.  -err_detect ignore_err keeps it alive across the
        # occasional dropped access unit.
        # -r on the INPUT side gives ffmpeg a frame rate to synthesise
        # timestamps from. Raw H.264 on a pipe has none, and if the stream is
        # joined mid-GOP some ffmpeg builds then produce degenerate tfdt
        # (observed: stuck at ~2.0 s advancing 15 microseconds per fragment).
        base = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
                "-err_detect", "ignore_err", "-fflags", "+genpts",
                "-r", "30",
                "-f", "h264", "-i", "pipe:0", "-an"]
        if self.mode in ("fmp4", "auto"):
            # copy, don't transcode: fragmented MP4 that MediaSource can eat.
            # MSE does not need a secure context, unlike WebCodecs.
            # +default_base_moof is REQUIRED. Without it ffmpeg writes tfhd
            # with base-data-offset-present (flags 0x39) and an absolute
            # offset from the start of the stream, so any client that did not
            # receive the stream from byte 0 gets a fragment pointing ~64-100
            # MB past what it has, and MediaSource silently paints nothing.
            cmd = base + ["-c:v", "copy",
                          "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                          "-frag_duration", "200000",
                          "-f", "mp4", "pipe:1"]
        else:
            cmd = list(base)
            if vf:
                cmd += ["-vf", vf]
            cmd += ["-vsync", "0", "-c:v", "mjpeg", "-q:v", str(self.quality),
                    "-f", "image2pipe", "pipe:1"]
        self._fflog = open("/tmp/madv-ffmpeg.log", "ab", buffering=0)
        self.ff = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE,
                                   stderr=self._fflog, bufsize=0)
        return self.ff

    def _read_jpegs(self, ff):
        """ffmpeg emits bare JPEGs back-to-back: split on SOI/EOI."""
        buf = b""
        while self.running:
            chunk = os.read(ff.stdout.fileno(), 65536)
            if not chunk:
                break
            buf += chunk
            while True:
                start = buf.find(b"\xff\xd8")
                if start < 0:
                    buf = b""
                    break
                end = buf.find(b"\xff\xd9", start + 2)
                if end < 0:
                    buf = buf[start:]
                    break
                jpg = buf[start:end + 2]
                buf = buf[end + 2:]
                now = time.time()
                with self.cond:
                    self.latest = jpg
                    self.frames += 1
                    if self._fps_t0 is None:
                        self._fps_t0, self._fps_n = now, 0
                    self._fps_n += 1
                    if now - self._fps_t0 >= 2.0:
                        self.fps = self._fps_n / (now - self._fps_t0)
                        self._fps_t0, self._fps_n = now, 0
                    self.cond.notify_all()

    def _read_mp4(self, ff):
        """Split ffmpeg's fMP4 output into init segment + whole fragments."""
        import struct as _s
        buf = bytearray()
        pending_moof = None
        while self.running:
            try:
                chunk = os.read(ff.stdout.fileno(), 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            pos = 0
            while True:
                if len(buf) - pos < 8:
                    break
                size = int.from_bytes(buf[pos:pos + 4], "big")
                typ = bytes(buf[pos + 4:pos + 8])
                if size == 1:
                    if len(buf) - pos < 16:
                        break
                    size = int.from_bytes(buf[pos + 8:pos + 16], "big")
                if size < 8 or pos + size > len(buf):
                    break
                box = bytes(buf[pos:pos + size])
                if typ == b"moof":
                    self._mp4_ready = True
                    pending_moof = box
                elif typ == b"mdat":
                    if pending_moof is not None:
                        self._publish_fragment(pending_moof + box)
                        pending_moof = None
                else:
                    if not self._mp4_ready:
                        self.mp4_init += box      # ftyp + moov
                pos += size
            del buf[:pos]

    @staticmethod
    def _fragment_samples(frag):
        """Frame count in a moof+mdat fragment, read from trun.sample_count."""
        i = frag.find(b"trun")
        if i < 0 or i + 12 > len(frag):
            return 0
        return int.from_bytes(frag[i + 8:i + 12], "big")

    def _publish_fragment(self, frag):
        with self.subs_lock:
            subs = list(self.subs_frag)
        for q in subs:
            q.append(frag)
        # count frames, not fragments: a 200 ms fragment holds ~6 samples, and
        # an earlier guess of "5 fragments/sec" reported 2 or 10 fps on a
        # perfectly healthy stream
        now = time.time()
        n = self._fragment_samples(frag) or 0
        self.frames += n
        if self._fps_t0 is None:
            self._fps_t0, self._fps_n = now, 0
        self._fps_n += n
        if now - self._fps_t0 >= 2.0:
            self.fps = self._fps_n / (now - self._fps_t0)
            self._fps_t0, self._fps_n = now, 0

    def _start_mp4(self):
        if self.ff is not None:
            return
        if not self.ffmpeg_ok:
            self.error = "ffmpeg is not installed - the mp4/MSE path is unavailable"
            print("[capture] " + self.error, flush=True)
            return
        self.mp4_init = b""
        self._mp4_ready = False
        self.ff = self._spawn_ffmpeg()
        threading.Thread(target=self._read_mp4, args=(self.ff,),
                         daemon=True).start()
        print("[capture] mp4 requested - ffmpeg started (remux only)", flush=True)

    def _stop_mp4(self):
        if self.ff is None:
            return
        try:
            self.ff.kill()
        except Exception:
            pass
        self.ff = None
        print("[capture] no mp4 viewers - ffmpeg stopped", flush=True)

    # A camera that cannot be opened must not be claimed (and powered) forever:
    # back off, then give up and let the service manager decide. Generic on purpose
    # (no fleet-specific alerting in here - that belongs to the unit).
    MAX_FAILURES = 30
    BACKOFF_MAX = 15.0

    def _run(self):
        failures = 0
        while self.running:
            try:
                self._session()
                failures = 0
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as e:
                # A stop can arrive mid-retry. Do not open the device again
                # while the process is going away: the camera may already be
                # unplugged, and libusb can segfault opening a vanished device.
                if not self.running:
                    break
                failures += 1
                self.error = f"{type(e).__name__}: {e}"
                if failures >= self.MAX_FAILURES:
                    raise SystemExit(
                        f"[capture] {self.error} -- giving up after {failures} attempts")
                delay = min(self.BACKOFF_MAX, 2 * (2 ** min(failures - 1, 5)))
                print(f"[capture] {self.error} -- retry {failures}/{self.MAX_FAILURES} "
                      f"in {delay:.0f}s", flush=True)
                # Do not sit out the whole backoff if the camera was just
                # missing and is now back: replugs are seconds, not a minute.
                waited_for_device = "not found" in self.error.lower()
                end = time.time() + delay
                while self.running and time.time() < end:
                    if waited_for_device and madv.device_present():
                        print("[capture] camera is back on the bus, retrying",
                              flush=True)
                        break
                    time.sleep(0.25)

    def _session(self):
        if not self.running:
            raise SystemExit
        dev = madv.UsbTransport()
        cam = madv.Camera(dev)
        cam.open_session()
        info = cam.info(app_version="1.02.34")
        self.info = {"fw_version": info.get("fw_version"),
                     "hw_version": info.get("hw_version")}
        st = cam.start_stream(res=VIDEO_RES, bitrate=VIDEO_BITRATE)
        print(f"[capture] fw={self.info.get('fw_version')} start_stream={st}",
              flush=True)
        self.error = None
        ff = None
        if self.mode == "mjpeg":
            ff = self._spawn_ffmpeg()
            threading.Thread(target=self._read_jpegs, args=(ff,),
                             daemon=True).start()
        elif self.mode == "fmp4":
            ff = self._spawn_ffmpeg()
            threading.Thread(target=self._read_mp4, args=(ff,),
                             daemon=True).start()
            print("[capture] mode=fmp4: remuxing H.264 (copy), no re-encode",
                  flush=True)
        else:
            print("[capture] mode=webcodecs: relaying access units, "
                  "no transcoding", flush=True)

        t_fps = time.time()
        frames_at = 0
        self.last_request = time.time()
        self.streaming = True          # _session() already started the stream
        # A capture resets the camera, and the reset can land between two
        # chunks of one access unit. Carry that fragment into the new stream
        # and the first frame after recovery decodes with the wrong bytes
        # prefixed - so start clean on every session.
        self._frame_acc = bytearray()
        self._poll_errors = 0
        self.stream_gen += 1
        try:
            while self.running:
                if self.reconfig.is_set():
                    self.reconfig.clear()
                    print("[capture] reconfiguring: res=%d bitrate=%d"
                          % (VIDEO_RES, VIDEO_BITRATE), flush=True)
                    try:
                        cam.stop_liveview()
                    except Exception:
                        pass
                    return
                if self._command(cam):
                    continue

                idle = time.time() - self.last_request

                if not self.streaming:
                    if self.idle_timeout and idle > self.idle_timeout:
                        time.sleep(0.2)
                        continue
                    print("[capture] waking", flush=True)
                    cam.open_session()
                    cam.start_stream(res=VIDEO_RES, bitrate=VIDEO_BITRATE)
                    self.streaming = True
                    frames_at = self.frames
                    t_fps = time.time()
                    continue

                # nobody looking for a while (or asked): stop the encoder so it cools down
                if self.sleep_now or (self.idle_timeout and idle > self.idle_timeout):
                    why = ("sleep requested" if self.sleep_now
                           else f"no viewer for {self.idle_timeout}s")
                    print(f"[capture] {why} - encoder off "
                          f"(session kept open)", flush=True)
                    try:
                        # stop live view ONLY.  close_session (7A 00 02) makes
                        # the camera power down and drop off the USB bus
                        # entirely - it then needs a physical replug, which is
                        # much worse than a warm camera.
                        cam.stop_liveview()
                    except Exception as e:
                        print(f"[capture] idle stop failed: {e}", flush=True)
                    self.streaming = False
                    self.sleep_now = False
                    continue

                try:
                    fr = cam.get_frame()
                    self._poll_errors = 0
                except Exception:
                    # One failed poll is noise. A whole run of them means the
                    # device is gone, and swallowing them here is what made a
                    # capture look like a page-only bug: the loop kept polling
                    # a dead handle, self.streaming stayed True, so neither the
                    # wake path nor the idle path could ever re-open it. Frames
                    # froze, /api/info still said streaming, and only a restart
                    # (or a request after the idle timeout) cleared it. Unwind
                    # the session instead and let _run() reconnect.
                    self._poll_errors += 1
                    if self._poll_errors >= 20:      # ~0.3 s at a 16 ms poll
                        self.streaming = False
                        raise
                    fr = None
                if not (fr and fr["data"]):
                    # The camera answers "busy" most of the time. Polling flat
                    # out measured 368 calls/s for a 32 fps stream, at ~2.6 ms
                    # per call - that poll loop, not the data, was the CPU.
                    # Wait roughly half an observed frame interval instead.
                    time.sleep(max(0.004, min(0.020, self._frame_dt * 0.5)))
                if self.mode == "auto":
                    now_a = time.time()
                    if self.ff is None and (now_a - self.want_mp4) < 10:
                        self._start_mp4()
                    elif (self.ff is not None and not self.subs_frag
                          and (now_a - self.want_mp4) > 20):
                        self._stop_mp4()

                if fr and fr["data"]:
                    # Large frames arrive as SEVERAL chunks; [1]==1 marks the
                    # last one. Publishing a chunk as if it were a whole access
                    # unit hands WebCodecs a fragment of a frame, which decodes
                    # to garbage in the bottom rows - H.264 codes macroblocks in
                    # raster order, so the missing tail is the bottom of the
                    # picture. fMP4 never showed this because ffmpeg simply
                    # concatenates the byte stream.
                    self._frame_acc += fr["data"]
                    if len(self._frame_acc) > 4 * 1024 * 1024:
                        self._frame_acc = bytearray(fr["data"])   # sanity reset
                    if fr.get("last") != 1:
                        time.sleep(0.002)
                        continue
                    data = bytes(self._frame_acc)
                    self._frame_acc = bytearray()

                    now_f = time.time()
                    if self._last_frame_t:
                        dt = now_f - self._last_frame_t
                        if 0 < dt < 1.0:
                            self._frame_dt = self._frame_dt * 0.8 + dt * 0.2
                    self._last_frame_t = now_f
                    target = ff if ff is not None else self.ff
                    if target is not None:
                        try:
                            target.stdin.write(data)
                            target.stdin.flush()
                        except (BrokenPipeError, OSError):
                            if target is self.ff:
                                self.ff = None
                            else:
                                break
                    if target is None or self.mode == "auto":
                        self.publish(data)
                    # The next frame is roughly _frame_dt away. Waiting most of
                    # that here means the following poll lands on a frame
                    # instead of bouncing off "busy" first.
                    time.sleep(max(0.002, min(0.030, self._frame_dt * 0.6)))
                now = time.time()
                if now - t_fps >= 2.0:
                    self.fps = (self.frames - frames_at) / (now - t_fps)
                    frames_at = self.frames
                    t_fps = now
        finally:
            if ff is not None:
                try:
                    ff.kill()
                except Exception:
                    pass
            # Stop the encoder so it cools down, but DO NOT close the session.
            # 7A 00 02 powers the camera off and it leaves the USB bus, and this
            # finally runs on every teardown - including a service restart,
            # where systemd kills the ffmpeg child first and the resulting
            # broken stdin drops us straight through here. That turned every
            # `systemctl restart` into a trip to the desk to replug the camera.
            try:
                cam.stop_liveview()
            except BaseException:
                pass
            try:
                dev.close()
            except BaseException:
                pass        # a device that vanished can take libusb with it

    # -- one camera at a time: actions are serviced between frames --
    def _command(self, cam):
        with self.lock:
            job = self._pending
            self._pending = None
        if job is None:
            return False
        try:
            if job == "shutter":
                # The camera takes its still from the live-view YUV path and
                # the app keeps its preview reading throughout. Stop reading
                # for the length of the job and the picture buffer overruns -
                # that is what left the unit unresponsive until a replug.
                def drain():
                    try:
                        cam.get_frame()
                    except Exception:
                        pass
                st = cam.take_picture(drain=drain)   # sends + polls to completion
                thumb = cam.get_thumbnail()
                if thumb:
                    with self.cond:
                        self.latest_thumb = thumb
                        self.cond.notify_all()
                # The still only exists in the camera until it is downloaded.
                # This is the whole point of the button, so do it here, before
                # anything can clear the buffer or re-arm the stream.
                pic = cam.get_picture(drain=drain)
                if not pic or pic[:2] != b"\xff\xd8":
                    raise IOError("download returned no JPEG")
                path = ""
                try:
                    os.makedirs("capture", exist_ok=True)
                    path = time.strftime("capture/IMG_%Y%m%d_%H%M%S.jpg")
                    with open(path, "wb") as f:
                        f.write(pic)
                except OSError as e:
                    path = "not saved: %s" % e
                self.last_photo = pic
                self.photo_at = time.time()
                self.last_shutter = {"ok": True, "status": st,
                                     "bytes": len(pic), "path": path,
                                     "at": self.photo_at}
                print(f"[capture] picture: status={st} thumb={len(thumb or b'')}B "
                      f"jpeg={len(pic)}B -> {path}", flush=True)
                # The still flow normally returns to preview by itself. Only
                # re-arm when it did not, and only after the download - a
                # start_stream() would clear the picture buffer.
                alive = False
                for _ in range(20):
                    fr = cam.get_frame()
                    if fr and fr["data"]:
                        alive = True
                        break
                    time.sleep(0.03)
                if not alive:
                    print("[capture] preview did not come back, re-arming",
                          flush=True)
                    cam.start_stream(res=VIDEO_RES, bitrate=VIDEO_BITRATE)
                self.error = None      # the job worked; do not keep reporting the last failure
        except Exception as e:
            self.error = f"command failed: {e}"
            if job == "shutter":
                self.last_shutter = {"ok": False, "error": str(e),
                                     "at": time.time()}
            print(f"[capture] {job}: {self.error}", flush=True)
        return True

    def request(self, job):
        with self.lock:
            self._pending = job
        return True

    def wait_frame(self, timeout=5.0):
        with self.cond:
            if self.latest is None:
                self.cond.wait(timeout)
            return self.latest


# =======================================================================
# flat view: reproject the equirect frame to a perspective view on the GPU
# =======================================================================
# equirect2flat renders one perspective view of an equirectangular frame in a
# GLES fragment shader on the Mali GPU (EGL surfaceless).  This block only
# feeds it: it borrows a frame from the capture path below, hands the equirect
# PNG to the GPU tool and returns whatever comes back.  If the tool, the GPU or
# ffmpeg is missing, every request fails with a plain-text 503 and nothing else
# in the server changes.
FLAT_TOOL = os.environ.get("FLAT_TOOL", "/usr/local/bin/equirect2flat")
FLAT_LOCK = threading.Lock()
FLAT_FRAME_TTL = 3.0        # reuse a decoded equirect frame for this long
_flat_frame = {"png": None, "t": 0.0, "src": ""}
_flat_status = {"t": 0.0, "body": None}


class FlatError(RuntimeError):
    pass


def _h264_keyframe(au):
    """True if this access unit carries an SPS or an IDR (a decodable start)."""
    i = au.find(b"\x00\x00\x01")
    while i >= 0 and i + 3 < len(au):
        if (au[i + 3] & 0x1F) in (5, 7):
            return True
        i = au.find(b"\x00\x00\x01", i + 3)
    return False


def _ffmpeg_still(buf, infmt, timeout=15):
    """Decode exactly one frame from an encoded buffer, return it as PNG."""
    exe = shutil.which("ffmpeg")
    if not exe:
        raise FlatError("flat view: ffmpeg is not installed (needed to decode "
                        "one frame from the camera)")
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-f", infmt, "-i", "pipe:0",
           "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1"]
    try:
        p = subprocess.run(cmd, input=buf, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise FlatError("flat view: ffmpeg timed out decoding the frame")
    if p.returncode != 0 or not p.stdout.startswith(b"\x89PNG"):
        tail = [l for l in (p.stderr or b"").decode("utf-8", "replace").splitlines() if l.strip()]
        raise FlatError("flat view: cannot decode the camera frame"
                        + (": " + tail[-1].strip() if tail else ""))
    return p.stdout


def _aus_to_still(cap, deadline):
    """Collect access units from an IDR onwards -- the same units the WebCodecs
    clients subscribe to, so this never competes with the camera for USB."""
    q = cap.subscribe("au")
    buf = bytearray()
    started = False
    n = 0
    try:
        while time.time() < deadline:
            try:
                au = q.popleft()
            except IndexError:
                time.sleep(0.02)
                continue
            if not started:
                if not _h264_keyframe(au):
                    continue
                started = True
            buf += au
            n += 1
            if n >= 5 or len(buf) > 8 * 1024 * 1024:
                break
    finally:
        cap.unsubscribe(q, "au")
    return bytes(buf) if started and n else None


def _frags_to_still(cap, deadline):
    """Fallback for --mode fmp4, where access units are not republished."""
    init = bytes(cap.mp4_init or b"")
    if not init:
        return None
    q = cap.subscribe("frag")
    buf = bytearray()
    try:
        while time.time() < deadline:
            try:
                buf += q.popleft()
            except IndexError:
                time.sleep(0.02)
                continue
            if len(buf) < 4096:
                continue
            try:
                return _ffmpeg_still(init + bytes(buf), "mp4", timeout=8)
            except FlatError:
                continue
    finally:
        cap.unsubscribe(q, "frag")
    return None


def grab_equirect_png(cap, timeout=8.0):
    """One equirect frame as PNG bytes.  Returns (png, source-label)."""
    now = time.time()
    if _flat_frame["png"] and (now - _flat_frame["t"]) < FLAT_FRAME_TTL:
        return _flat_frame["png"], _flat_frame["src"] + "+cached"

    cap.last_request = time.time()      # keep the camera from going idle
    deadline = now + timeout
    png = None
    src = "au"

    # 1. --mode mjpeg: the capture thread is already holding a JPEG per frame
    if cap.mode == "mjpeg" and cap.latest:
        png = _ffmpeg_still(cap.latest, "jpeg_pipe", timeout=8)
        src = "mjpeg"

    # 2. --mode auto/webcodecs: access units are published, wait for an IDR
    if png is None:
        aus = _aus_to_still(cap, min(deadline, time.time() + timeout * 0.7))
        if aus:
            png = _ffmpeg_still(aus, "h264", timeout=10)
            src = "au"

    # 3. --mode fmp4: init + fragments
    if png is None:
        png = _frags_to_still(cap, deadline)
        src = "frag"

    if png is None:
        raise FlatError("flat view: no frame from the camera within %.0fs "
                        "(streaming=%s)" % (timeout, cap.streaming))
    _flat_frame.update(png=png, t=time.time(), src=src)
    return png, src


def render_flat(png, yaw, pitch, fov, w, h, jpeg):
    """Run the GPU reprojection.  Returns (image bytes, elapsed ms)."""
    if not (os.path.exists(FLAT_TOOL) and os.access(FLAT_TOOL, os.X_OK)):
        raise FlatError("flat view: %s is not installed" % FLAT_TOOL)
    cmd = [FLAT_TOOL, "-i", "-", "-o", "-", "-q",
           "-y", "%.2f" % yaw, "-p", "%.2f" % pitch, "-f", "%.2f" % fov,
           "-W", str(w), "-H", str(h)]
    if jpeg:
        cmd += ["--out-format", "rgb"]
    else:
        cmd += ["--out-format", "png", "--png-level", "1"]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=png, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=30)
    except subprocess.TimeoutExpired:
        raise FlatError("flat view: the GPU renderer timed out")
    if p.returncode != 0 or not p.stdout:
        tail = [l for l in (p.stderr or b"").decode("utf-8", "replace").splitlines() if l.strip()]
        raise FlatError("flat view: GPU renderer failed"
                        + (": " + tail[-1].strip() if tail else ""))
    ms = (time.time() - t0) * 1000.0
    if ms > 2000:
        # the tool prints its own breakdown on stderr; keep it when a render is
        # slow, because the usual cause is this unit's CPUQuota/Nice starving it
        print("[flat] slow render %.0fms: %s" % (ms, (p.stderr or b"").decode(
            "utf-8", "replace").strip()[-300:]), flush=True)
    out = p.stdout
    if jpeg:
        # raw RGB -> JPEG; cheaper than PNG-encoding and then decoding it again
        exe = shutil.which("ffmpeg")
        if not exe:
            raise FlatError("flat view: ffmpeg is not installed for the jpeg encode")
        enc = [exe, "-hide_banner", "-loglevel", "error", "-f", "rawvideo",
               "-pix_fmt", "rgb24", "-s", "%dx%d" % (w, h), "-i", "pipe:0",
               "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"]
        try:
            e = subprocess.run(enc, input=out, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=20)
        except subprocess.TimeoutExpired:
            raise FlatError("flat view: jpeg encode timed out")
        if e.returncode != 0 or not e.stdout:
            raise FlatError("flat view: jpeg encode failed")
        out = e.stdout
    return out, (time.time() - t0) * 1000.0


def flat_status(max_age=30.0):
    """Is the GPU path usable?  Cached, because it spawns the tool."""
    now = time.time()
    if _flat_status["body"] is not None and (now - _flat_status["t"]) < max_age:
        return _flat_status["body"]
    body = {"tool": FLAT_TOOL, "ok": False, "backend": None, "renderer": None,
            "context": None, "hardware": False, "error": None}
    if not (os.path.exists(FLAT_TOOL) and os.access(FLAT_TOOL, os.X_OK)):
        body["error"] = "%s is not installed" % FLAT_TOOL
    elif not shutil.which("ffmpeg"):
        body["error"] = "ffmpeg is not installed"
    else:
        try:
            p = subprocess.run([FLAT_TOOL, "--info"], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=20)
            info = {}
            for line in (p.stderr or b"").decode("utf-8", "replace").splitlines():
                if ":" in line and "libEGL" not in line:
                    k, v = line.split(":", 1)
                    info[k.strip()] = v.strip()
            body["backend"] = info.get("backend")
            body["renderer"] = info.get("gl renderer")
            body["context"] = info.get("context")
            body["hardware"] = info.get("hardware") == "yes"
            body["ok"] = (p.returncode == 0)
            if p.returncode != 0:
                tail = [l for l in (p.stderr or b"").decode("utf-8", "replace").splitlines()
                        if l.strip()]
                body["error"] = tail[-1].strip() if tail else "GPU probe failed"
        except subprocess.TimeoutExpired:
            body["error"] = "GPU probe timed out"
        except Exception as e:
            body["error"] = "%s: %s" % (type(e).__name__, e)
    _flat_status.update(t=now, body=body)
    return body


# =======================================================================
# HTTP
# =======================================================================
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>MADV Mini 360 - live on Linux</title>
<style>
 :root{--bg:#0b0d10;--fg:#e8eef5;--dim:#7d8896;--acc:#4fd1c5;--card:#12161d}
 *{box-sizing:border-box}
 html,body{height:100%}
 body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 ui-sans-serif,system-ui,sans-serif;
      display:flex;flex-direction:column;overflow:hidden;touch-action:none}
 header{padding:10px 14px;border-bottom:1px solid #1e2530;display:flex;gap:10px;align-items:center;flex-wrap:wrap;flex:0 0 auto}
 h1{font-size:14px;margin:0;font-weight:600;white-space:nowrap}
 .pill{font:11px/1 ui-monospace,monospace;padding:4px 8px;border-radius:99px;background:#1b222c;color:var(--dim)}
 .pill b{color:var(--acc);font-weight:600}
 .spacer{flex:1}
 button{background:#1d2733;color:var(--fg);border:1px solid #2b3746;padding:6px 12px;
        border-radius:8px;cursor:pointer;font-size:12px}
 button:hover{background:#25313f;border-color:#3a4a5c}
 button.on{background:#16343a;border-color:var(--acc);color:var(--acc)}
 #stage{position:relative;flex:1 1 auto;min-height:0;background:#000}
 #gl{width:100%;height:100%;display:block;cursor:grab;touch-action:none}
 #gl.drag{cursor:grabbing}
 #flat{width:100%;height:100%;object-fit:contain;display:none;background:#000}
 #hud{position:absolute;left:12px;bottom:12px;font:11px/1.4 ui-monospace,monospace;color:#9fb0c0;
      background:rgba(10,14,20,.55);padding:7px 10px;border-radius:8px;pointer-events:none}
 #err{color:#ff7b7b}
 #banner{position:absolute;left:50%;bottom:14px;transform:translateX(-50%);display:none;z-index:7;
         background:rgba(110,38,38,.92);color:#ffe9e9;padding:7px 14px;border-radius:8px;
         font:11px/1.4 ui-monospace,monospace;pointer-events:none;max-width:calc(100% - 20px);
         text-align:center}
 #stats{position:absolute;top:10px;right:10px;display:none;z-index:6;max-width:min(260px,calc(100% - 20px));
        background:rgba(8,12,18,.80);border:1px solid #1e2530;border-radius:10px;padding:10px 12px;
        font:11px/1.55 ui-monospace,monospace;color:#b9c6d4;pointer-events:none;
        -webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px)}
 #stats .row{display:flex;justify-content:space-between;gap:14px}
 #stats b{color:var(--acc);font-weight:600}
 #stats .lbl,#stats .g .lbl{color:#6f7d8c;font-size:9px;letter-spacing:.08em;text-transform:uppercase}
 #stats .row .lbl{color:#8b99a8;font-size:11px;letter-spacing:0;text-transform:none}
 #stats .g{margin-top:7px}
 #stats canvas{display:block;width:100%;height:26px;background:rgba(255,255,255,.03);border-radius:4px}
 #vid{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;
      opacity:0;pointer-events:none;background:#000}
 #veil{position:absolute;inset:0;display:none;align-items:center;justify-content:center;
       text-align:center;background:rgba(6,9,13,.86);color:#9fb0c0;
       font:13px/1.7 ui-monospace,monospace;cursor:pointer;z-index:5}
 #glflatimg{position:absolute;left:0;top:0;width:100%;height:100%;object-fit:contain;
            background:#000;display:none}
 .bar .sep{flex:0 0 auto;width:1px;height:18px;background:#2b3746;margin:0 3px}
 .bar .tone{display:flex;align-items:center;gap:8px}
 .bar .tone label{display:flex;align-items:center;gap:5px;font:11px/1 ui-monospace,monospace;color:#9fb0c0}
 .bar .tone input[type=range]{width:64px;vertical-align:middle}
 .bar .mini{padding:3px 8px;font-size:13px;line-height:1}
 .bar{display:flex;gap:10px;align-items:center;padding:8px 14px;border-top:1px solid #1e2530;
       flex:0 0 auto;flex-wrap:wrap}
 label.s{display:flex;gap:6px;align-items:center;color:var(--dim);font-size:12px}
 input[type=range]{width:110px;accent-color:var(--acc)}
 @media (max-width: 640px){
   header{padding:8px 10px;gap:6px}
   h1{display:none}                       /* the tabs already say what this is */
   .pill{font-size:10px;padding:3px 6px}
   /* one scrollable row instead of five: keeps the viewport for the picture */
   .bar{padding:6px 8px;gap:6px;flex-wrap:nowrap;overflow-x:auto;overflow-y:hidden;
        -webkit-overflow-scrolling:touch;scrollbar-width:none}
   .bar::-webkit-scrollbar{display:none}
   .bar > *{flex:0 0 auto}
   .bar button{padding:6px 10px;font-size:12px}
   label.s{font-size:11px}
   input[type=range]{width:84px}
   #hud{font-size:10px;padding:5px 7px;left:8px;bottom:8px;max-width:calc(100% - 16px)}
   #veil{font-size:12px}
 }
 @media (max-width: 380px){
   .pill{font-size:9px}
   .bar button{padding:5px 8px;font-size:11px}
 }
</style></head><body>

<header>
  <h1>MADV Mini 360</h1>
  <span class="pill">fw <b id="fw">-</b></span>
  <span class="pill">hw <b id="hw">-</b></span>
  <span class="pill">fps <b id="fps">-</b></span>
  <span class="pill" id="err" style="display:none"></span>
  <span class="spacer"></span>
  <button id="spin">Auto-rotate</button>
  <button id="fs">Fullscreen</button>
  <button id="reset">Reset view</button>
  <button id="inv">Invert Y</button>
</header>

<div id="stage">
  <canvas id="gl"></canvas>
  <img id="flat" alt="panorama">
  <canvas id="flatwc" style="display:none;width:100%;height:100%;object-fit:contain;background:#000"></canvas>
  <canvas id="wc" style="display:none"></canvas>
  <video id="vid" muted playsinline></video>
  <img id="glflatimg" alt="flat view (GPU)">
  <div id="veil"><div>camera asleep &mdash; encoder off<br><span style="opacity:.7">click anywhere to wake</span></div></div>
  <div id="stats">
    <div class="row"><span class="lbl">stream</span><b id="s_mode">-</b></div>
    <div class="row"><span>path</span><b id="s_path">-</b></div>
    <div class="row"><span>decoder</span><b id="s_dec">-</b></div>
    <div class="row"><span>codec</span><b id="s_codec">-</b></div>
    <div class="row"><span>server fps</span><b id="s_sfps">-</b></div>
    <div class="row"><span>frames</span><b id="s_frames">-</b></div>
    <div class="row"><span>bitrate</span><b id="s_rate">-</b></div>
    <div class="row"><span>video</span><b id="s_res">-</b></div>
    <div class="row"><span>readyState</span><b id="s_rs">-</b></div>
    <div class="row"><span>buffered</span><b id="s_buf">-</b></div>
    <div class="row"><span>dropped</span><b id="s_drop">-</b></div>
    <div class="row"><span>drop/s</span><b id="s_drops">-</b></div>
    <div class="row"><span>decode queue</span><b id="s_dq">-</b></div>
    <div class="row"><span>latency</span><b id="s_lat">-</b></div>
    <div class="row"><span>ffmpeg</span><b id="s_ff">-</b></div>
    <div class="row"><span>sessions</span><b id="s_gen">-</b></div>
    <div class="row"><span class="lbl">server</span><b>-</b></div>
    <div class="row"><span>subscribers</span><b id="s_subs">-</b></div>
    <div class="row"><span>streaming</span><b id="s_strm">-</b></div>
    <div class="row"><span>canvas</span><b id="s_cv">-</b></div>
    <div class="g"><div class="lbl">fps</div><canvas id="g_fps" width="240" height="26"></canvas></div>
    <div class="g"><div class="lbl">mbit/s</div><canvas id="g_mb" width="240" height="26"></canvas></div>
    <div class="g"><div class="lbl">latency ms</div><canvas id="g_lat" width="240" height="26"></canvas></div>
    <div class="row" style="margin-top:8px"><span></span><b id="s_copy" style="cursor:pointer;pointer-events:auto;color:#8fd6ff">copy</b></div>
  </div>
  <div id="banner"></div>
  <div id="hud"><span id="diag" style="display:block;opacity:.65;margin-bottom:3px"></span>drag or arrow-key to look &middot; scroll / pinch / +- to zoom &middot; double-click to reset</div>
</div>

<div class="bar">
  <button id="tab_360" class="on" title="look around the panorama">360</button>
  <button id="tab_flat" title="the raw equirectangular frame, flat">Panorama</button>
  <span class="sep"></span>
  <select id="quality" title="stream quality (the camera re-arms on change)"
          onchange="fetch('/api/quality',{method:'POST',body:this.value})">
    <option value='{"res":9,"bitrate":12}'>Best 1920x960 ~9M</option>
    <option value='{"res":9,"bitrate":8}' selected>High 1920x960 ~7M</option>
    <option value='{"res":9,"bitrate":4}'>Balanced 1920x960 ~2.7M</option>
    <option value='{"res":9,"bitrate":2}'>Low 1920x960 ~1.2M</option>
    <option value='{"res":10,"bitrate":8}'>Phone 1280x640</option>
  </select>
  <span class="tone">
    <label title="brightness: multiplied in the 360 shader, nothing is re-encoded">gain
      <input id="gain" type="range" min="1" max="4" step="0.05">
    </label>
    <label title="gamma: above 1 lifts the shadows without blowing the highlights">&#947;
      <input id="gamma" type="range" min="0.6" max="2" step="0.05">
    </label>
    <button id="tonereset" class="mini" title="back to the camera's own picture (gain 1, gamma 1)">&#8635;</button>
  </span>
  <span class="sep"></span>
  <button id="shutter" title="takes a full 5376x2688 still inside the camera and saves it server-side; needs the camera to be on a port that can feed its capture current (a USB Y-cable does it) or the link drops mid-capture">Photo</button>
  <a id="lastphoto" href="/api/photo.jpg" target="_blank" style="display:none;margin-right:6px" title="last picture">
    <img id="lastthumb" alt="last picture" style="height:28px;vertical-align:middle;border:1px solid #444;border-radius:3px">
  </a>
  <button id="snap" title="the camera's own equirectangular frame, 1920x960">Save pano</button>
  <button id="saveview" title="what you are looking at, rectilinear">Save view</button>
  <span class="sep"></span>
  <button id="sleep" title="stop the encoder so it cools down">Sleep</button>
  <button id="statsBtn">Stats</button>
  <label class="s" title="Flat view rendered on this box's Mali GPU: the camera frame is reprojected from equirectangular to a normal perspective view and returned as a still. Slower than the browser's 360 view (one still per change) but it shows exactly what a rectilinear crop of the equirect looks like."><input type="checkbox" id="glflat"> GPU flat</label>
  <label class="s" id="gfyawlab" style="display:none">yaw <input id="gfyaw" type="range" min="-180" max="180" value="0" step="1"><b id="gfyawl" style="display:inline-block;min-width:3.4em">0&deg;</b></label>
  <label class="s" id="gfpitchlab" style="display:none">pitch <input id="gfpitch" type="range" min="-89" max="89" value="0" step="1"><b id="gfpitchl" style="display:inline-block;min-width:3.4em">0&deg;</b></label>
  <span class="s" id="gfstat" style="display:none;font:11px/1 ui-monospace,monospace"></span>
  <span class="spacer"></span>
  <label class="s">zoom <input id="fov" type="range" min="30" max="120" value="75"></label>
</div>

<script>
const $ = id => document.getElementById(id);
let mode = '360';

$('tab_360').onclick = () => { mode='360'; $('tab_360').classList.add('on'); $('tab_flat').classList.remove('on');
  $('gl').style.display='block';
  $('flat').style.display='none';
  $('flatwc').style.display='none';
  // #vid is full-bleed over the canvas in fmp4 mode; leaving it at opacity 1
  // made the 360 view look unreachable because it was painting on top of it
  $('vid').style.opacity='0'; };
$('tab_flat').onclick = () => { mode='flat'; $('tab_flat').classList.add('on'); $('tab_360').classList.remove('on');
  $('gl').style.display='none';
  $('flat').style.display   = (srcMode==='mjpeg')?'block':'none';
  $('flatwc').style.display = (srcMode==='webcodecs')?'block':'none';
  $('vid').style.opacity    = (srcMode==='fmp4')?'1':'0';
  if(srcMode==='webcodecs'){ flatwc.width=wcCanvas.width||1; flatwc.height=wcCanvas.height||1; } };

let capturing = false;
// gain 1 and gamma 1 are the camera's own picture, untouched
let gain = parseFloat(localStorage.getItem('madv.gain')  || '1') || 1;
let gamma= parseFloat(localStorage.getItem('madv.gamma') || '1') || 1;
$('shutter').onclick = async () => {
  const b=$('shutter');
  if(b.disabled) return;
  b.disabled = true; b.textContent = 'Capturing...';
  capturing = true;                       // no "reconnecting" banner while it works
  // compare against the last shot the *server* knows about, not against our
  // own clock - the page and the box do not share a clock
  let prevAt = 0;
  try{
    const before = await (await fetch('/api/info')).json();
    prevAt = (before.last_shutter && before.last_shutter.at) || 0;
  }catch(e){}
  try { await fetch('/api/shutter', {method:'POST'}); } catch(e){}
  // The capture runs in the server's capture loop: shutter, poll to done, then
  // the full JPEG is downloaded and saved. That takes a couple of seconds and
  // the live view pauses meanwhile, so watch /api/info rather than guessing.
  let done = null;
  for(let i=0;i<50;i++){
    await new Promise(r=>setTimeout(r,400));
    try{
      const j = await (await fetch('/api/info')).json();
      if(j.last_shutter && j.last_shutter.at && j.last_shutter.at !== prevAt){
        done = j.last_shutter; break;
      }
    }catch(e){}
  }
  capturing = false;
  b.disabled = false; b.textContent = 'Take picture';
  if(done && done.ok){
    const a=$('lastphoto');
    a.href = '/api/photo.jpg?t=' + Date.now();
    $('lastthumb').src = a.href;
    $('lastthumb').title = (done.bytes/1048576).toFixed(1) + ' MB - ' + (done.path||'');
    a.style.display = 'inline-block';
    console.log('[capture] ' + (done.bytes/1048576).toFixed(2) + ' MB -> ' + (done.path||''));
  } else if(done){
    b.textContent = 'Capture failed';
    console.warn('[capture] failed: ' + (done.error||'unknown'));
    setTimeout(()=>{ b.textContent = 'Take picture'; }, 4000);
  }
};
// optional picture controls: if any of this fails the viewer must still run
try {
$('gain').value = gain; $('gamma').value = gamma;
const applyTone = () => {
  // the mjpeg fallback draws an <img>, which the 360 shader never sees
  const img = $('flat');
  if(img) img.style.filter = 'brightness(' + gain + ')';
  $('gain').title  = 'brightness x' + gain.toFixed(2);
  $('gamma').title = 'gamma ' + gamma.toFixed(2);
};
$('gain').oninput  = () => { gain  = parseFloat($('gain').value);
                             localStorage.setItem('madv.gain', gain); applyTone(); };
$('gamma').oninput = () => { gamma = parseFloat($('gamma').value);
                             localStorage.setItem('madv.gamma', gamma); applyTone(); };
$('tonereset').onclick = () => {
  gain = 1; gamma = 1;
  $('gain').value = 1; $('gamma').value = 1;
  localStorage.setItem('madv.gain', 1); localStorage.setItem('madv.gamma', 1);
  applyTone();
};
applyTone();
} catch(e){ console.warn('tone controls unavailable', e); }
$('snap').onclick = () => { window.location = '/api/snapshot.jpg?t=' + Date.now(); };
// save the current rectilinear view, not the raw equirect - this is what people
// actually want to keep ("the thing I was looking at")
$('saveview').onclick = () => {
  try{
    const a=document.createElement('a');
    a.href=canvas.toDataURL('image/jpeg',0.92);
    a.download='madv-view-'+new Date().toISOString().replace(/[:.]/g,'-')+'.jpg';
    a.click();
  }catch(e){ console.warn('save view failed', e); }
};
$('fs').onclick = () => {
  if(document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen();
};
$('reset').onclick = () => { yaw=Math.PI; pitch=0; fovT=75; velYaw=0; velPitch=0; $('fov').value=75; };
let invertY=false;
try{ invertY = localStorage.getItem('madv-invertY')==='1'; }catch(e){}
function syncInv(){ $('inv').classList.toggle('on', invertY); }
$('inv').onclick = () => { invertY=!invertY;
  try{ localStorage.setItem('madv-invertY', invertY?'1':'0'); }catch(e){}
  syncInv(); };
syncInv();
let spin=false;

// ---- sleep / wake ----
// Stopping the stream client-side first is essential: the server treats any
// /frame.jpg or /stream.mjpg traffic as a viewer and would wake the camera
// straight back up.
let asleep = false;
let veilMode = null;          // null | 'asleep' | 'paused'
function showVeil(m, html){
  if(m === 'paused' && asleep) return;   // never stomp the sleep veil
  veilMode = m;
  $('veil').firstElementChild.innerHTML = html;
  $('veil').style.display = 'flex';
}
function hideVeil(onlyIf){
  if(onlyIf && veilMode !== onlyIf) return;
  veilMode = null;
  $('veil').style.display = 'none';
}
function setAsleep(v){
  asleep = v;
  $('sleep').textContent = v ? 'Wake camera' : 'Sleep camera';
  $('sleep').classList.toggle('on', v);
  if(v) showVeil('asleep', 'camera asleep &mdash; encoder off<br>'
                + '<span style="opacity:.7">click anywhere to wake</span>');
  else hideVeil('asleep');
}
async function goSleep(){
  setAsleep(true);
  $('flat').removeAttribute('src');          // drop the mjpeg connection
  stopH264();
  stopFmp4();
  try{ vid.pause(); vid.removeAttribute('src'); vid.load(); }catch(e){}
  try{ await fetch('/api/sleep', {method:'POST'}); }catch(e){}
}
async function wakeUp(){
  setAsleep(false);
  try{ await fetch('/frame.jpg?t='+Date.now()); }catch(e){}   // triggers the wake
  if(srcMode==='mjpeg'){ $('flat').src='/stream.mjpg'; grab(); }
  else { initStream().catch(()=>{}); }
}
$('sleep').onclick = () => { asleep ? wakeUp() : goSleep(); };
$('veil').onclick  = () => {
  if(asleep){ wakeUp(); return; }
  hideVeil('paused');                 // don't leave a dead overlay behind
  vid.play().catch(()=>{});
};
$('spin').onclick = () => { spin=!spin; $('spin').classList.toggle('on', spin); };

// ---------- status ----------
let LAST=null, lastBytes=0, lastBytesT=0, CUR_MBPS=0;
async function poll(){
  try{
    const j = await (await fetch('/api/info')).json();
    $('fw').textContent=j.fw_version||'-'; $('hw').textContent=j.hw_version||'-';
    $('fps').textContent=(j.fps||0).toFixed(0);
    if(j.error){ $('err').style.display=''; $('err').textContent=j.error; } else $('err').style.display='none';
    // bitrate from bytes the server actually wrote, not an estimate
    const now=performance.now(), b=j.bytes_out||0;
    if(lastBytesT && now>lastBytesT){
      CUR_MBPS=(b-lastBytes)*8/((now-lastBytesT)/1000)/1e6;
      pushHist(histMb, CUR_MBPS);
    }
    lastBytes=b; lastBytesT=now; LAST=j;
    pushHist(histFps, j.fps||0);
  }catch(e){}
}

// ---------- geek stats overplain ----------
let statsOn=false;
const HMAX=60, histFps=[], histMb=[], histLat=[];
let LAT=0, dqNow=0, dropLast=0, dropRate=0;
const wcPending=new Map();
function pushHist(a,v){ a.push(v); if(a.length>HMAX) a.shift(); }
function spark(cv, arr, stroke, fill){
  const c=cv.getContext('2d'), w=cv.width, h=cv.height;
  c.clearRect(0,0,w,h);
  if(arr.length<2) return;
  const mx=Math.max(1e-6, ...arr);
  c.beginPath();
  for(let i=0;i<arr.length;i++){
    const x=(i/(HMAX-1))*w, y=h-1-(arr[i]/mx)*(h-4);
    i?c.lineTo(x,y):c.moveTo(x,y);
  }
  c.strokeStyle=stroke; c.lineWidth=1.5; c.stroke();
  c.lineTo(((arr.length-1)/(HMAX-1))*w, h); c.lineTo(0,h); c.closePath();
  c.fillStyle=fill; c.fill();
}
function fmtN(v,d){ return (v===null||v===undefined||isNaN(v))?'-':Number(v).toFixed(d); }

$('s_copy') && ($('s_copy').onclick = (e) => {
  e.stopPropagation();
  const rows = [...document.querySelectorAll('#stats .row')].map(r => r.textContent.trim());
  const txt = 'free60 stats\n' + rows.join('\n') +
              '\nua: ' + navigator.userAgent;
  navigator.clipboard && navigator.clipboard.writeText(txt);
  $('s_copy').textContent = 'copied';
  setTimeout(()=>{ $('s_copy').textContent='copy'; }, 1200);
});
$('statsBtn').onclick = () => {
  statsOn = !statsOn;
  $('stats').style.display = statsOn ? 'block' : 'none';
  $('statsBtn').classList.toggle('on', statsOn);
};
window.addEventListener('keydown', e => {
  if((e.key==='s'||e.key==='S') && !e.metaKey && !e.ctrlKey) $('statsBtn').click();
});

function statsTick(){
  if(!statsOn) return;
  const j = LAST;
  if(j){
    $('s_mode').textContent   = j.mode || '-';
    $('s_codec').textContent  = j.codec || '-';
    $('s_sfps').textContent   = fmtN(j.fps,1);
    $('s_frames').textContent = (j.frames ?? '-');
    $('s_rate').textContent   = fmtN(CUR_MBPS,2) + ' Mbit/s';
  }
  $('s_res').textContent = vid.videoWidth ? vid.videoWidth+'\u00d7'+vid.videoHeight : '-';
  $('s_rs').textContent  = vid.readyState + (vid.paused ? ' paused' : ' playing');
  if(vid.buffered.length){
    const s0=vid.buffered.start(0), e0=vid.buffered.end(vid.buffered.length-1);
    $('s_buf').textContent = (e0-s0).toFixed(1)+'s  '+s0.toFixed(1)+'\u2192'+e0.toFixed(1);
  } else $('s_buf').textContent = 'empty';
  const q = vid.getVideoPlaybackQuality ? vid.getVideoPlaybackQuality() : null;
  $('s_drop').textContent = q ? (q.droppedVideoFrames+' / '+q.totalVideoFrames) : '-';
  if(q){
    const d = q.droppedVideoFrames - dropLast; dropLast = q.droppedVideoFrames;
    dropRate = dropRate*0.7 + d*0.3;
    $('s_drops').textContent = dropRate.toFixed(2);
  } else $('s_drops').textContent = '-';

  // latency, per path
  if(srcMode==='webcodecs'){
    dqNow = decoder ? decoder.decodeQueueSize : 0;
  } else if(srcMode==='fmp4'){
    dqNow = -1;
    if(mode==='360' && vid.buffered.length){
      LAT = (vid.buffered.end(vid.buffered.length-1) - vid.currentTime) * 1000;
    }
  } else {
    dqNow = -1;
    LAT = performance.now() - lastFrameAt;
  }
  $('s_path').textContent = srcMode;
  $('s_dec').textContent = (srcMode==='webcodecs') ? 'WebCodecs' :
                           (srcMode==='fmp4') ? 'MediaSource' : 'img/mjpeg';
  $('s_dq').textContent = (dqNow >= 0) ? dqNow : 'n/a';
  $('s_lat').textContent = (LAT>0 ? LAT.toFixed(0) : '-') + ' ms';
  $('s_ff').textContent = j ? (j.ffmpeg ? 'available' : 'absent') : '-';
  pushHist(histLat, LAT > 0 ? LAT : 0);
  $('s_gen').textContent  = fmp4Gen;
  if(j){
    $('s_subs').textContent = (j.subscribers ?? '-');
    $('s_strm').textContent = j.streaming ? 'yes' : 'idle';
  }
  $('s_cv').textContent   = canvas.width+'\u00d7'+canvas.height+' @'+window.devicePixelRatio;
  spark($('g_fps'), histFps, '#4fd1c5', 'rgba(79,209,197,.13)');
  spark($('g_mb'),  histMb,  '#ffb86b', 'rgba(255,184,107,.13)');
  spark($('g_lat'), histLat, '#c792ea', 'rgba(199,146,234,.13)');
}
setInterval(statsTick, 700);

let SEEN_GEN=null, lastReinit=0;
function reinitStream(why){
  const now = performance.now();
  if(now - lastReinit < 5000) return;      // never thrash the camera
  lastReinit = now;
  console.warn('re-init stream: ' + why);
  initStream().catch(e=>console.warn('stream re-init failed', e));
}

setInterval(() => {
  const gap = performance.now() - lastFrameAt;
  const b = $('banner');
  if(capturing){ b.style.display = 'none'; return; }
  const stale = gap > 2500;
  if(stale && !asleep){
    b.textContent = 'camera not sending frames — reconnecting…';
    b.style.display = 'block';
  } else {
    b.style.display = 'none';
  }
  if(asleep) return;
  if(srcMode === 'mjpeg') return;      // grab() already retries every frame
  // The server counts the sessions it arms. A change means the camera was
  // re-opened underneath this page - after a capture, or after it dropped on
  // its own - so the decoder here is reading a stream that has been replaced.
  const gen = LAST && LAST.stream_gen;
  if(gen !== undefined){
    if(SEEN_GEN === null) SEEN_GEN = gen;
    else if(gen !== SEEN_GEN && LAST.streaming){
      console.warn('camera re-armed (session ' + SEEN_GEN + ' -> ' + gen + ')');
      SEEN_GEN = gen;
      reinitStream('camera re-armed');
      return;
    }
  }
  // Last resort, for the case where the socket stayed open and bytes arrive
  // but nothing reaches the canvas. The server has to believe it is streaming
  // for this to fire, so a deliberately sleeping camera is left alone.
  if(gap > 6000 && LAST && LAST.streaming) reinitStream('no frame for 6 s');
}, 500);
setInterval(poll,1000); poll();

// ---------- equirectangular panorama viewer ----------
const canvas=$('gl');
const gl=canvas.getContext('webgl',{antialias:false,preserveDrawingBuffer:true});
const VS = `attribute vec2 a; varying vec2 vuv;
void main(){ vuv=a*0.5+0.5; gl_Position=vec4(a,0.0,1.0); }`;
const FS = `
precision highp float;
varying vec2 vuv;
uniform sampler2D tex;
uniform vec2 res;
uniform float yaw, pitch, fovYv;
uniform float gain, gamma;
const float TAU = 6.28318530718;
const float PI  = 3.14159265359;
void main(){
  vec2 p = vuv*2.0 - 1.0;          // -1..1 both axes
  float aspect = res.x / res.y;
  // fovYv is the FOV of the WIDER axis (horizontal on landscape screens).
  // Taking it as vertical on a 2.5:1 canvas produced a ~125 deg horizontal
  // FOV, which is what made everything smear at the edges.
  float tx = tan(fovYv*0.5);
  float ty = tx / aspect;
  if (aspect < 1.0) { ty = tx; tx = ty * aspect; }
  // BUGFIX 1: this ray must be normalised. atan2 is scale-invariant so the
  // longitude survived, but asin(d2.y) does not - an unnormalised ray made the
  // clamp bite at the edges and stretched the panorama vertically off-centre.
  vec3 d = normalize(vec3(p.x*tx, p.y*ty, 1.0));

  // BUGFIX 2: pitch about the camera's LOCAL X first, THEN yaw about world Y.
  // The old order (yaw then pitch-about-world-X) meant that at yaw=180 the
  // vertical axis flipped - drag down moved the scene up - and at yaw=90 pitch
  // degenerated into roll, so the view circled instead of tilting.
  float cp=cos(pitch), sp=sin(pitch);
  vec3 d1 = vec3(d.x,  cp*d.y - sp*d.z, sp*d.y + cp*d.z);
  float cy=cos(yaw),  sy=sin(yaw);
  vec3 d2 = vec3(cy*d1.x + sy*d1.z, d1.y, -sy*d1.x + cy*d1.z);

  float u = fract(atan(d2.x, d2.z)/TAU + 0.5);
  float v = 0.5 - asin(clamp(d2.y,-1.0,1.0))/PI;
  // Low light, without touching the camera or re-encoding anything: the box
  // sends the camera's own H.264 straight through, so any tone work has to
  // happen here, on the GPU, at display time.
  vec3 c = texture2D(tex, vec2(u, v)).rgb;
  c = pow(clamp(c, 0.0, 1.0) * gain, vec3(1.0 / gamma));
  gl_FragColor = vec4(clamp(c, 0.0, 1.0), 1.0);
}`;

function sh(t,src){ const s=gl.createShader(t); gl.shaderSource(s,src); gl.compileShader(s);
  if(!gl.getShaderParameter(s,gl.COMPILE_STATUS)) console.error(gl.getShaderInfoLog(s)); return s; }
const prog=gl.createProgram();
gl.attachShader(prog, sh(gl.VERTEX_SHADER,VS));
gl.attachShader(prog, sh(gl.FRAGMENT_SHADER,FS));
gl.linkProgram(prog);
if(!gl.getProgramParameter(prog,gl.LINK_STATUS)) console.error(gl.getProgramInfoLog(prog));
gl.useProgram(prog);

const qb=gl.createBuffer();
gl.bindBuffer(gl.ARRAY_BUFFER,qb);
gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
const aLoc=gl.getAttribLocation(prog,'a');
gl.enableVertexAttribArray(aLoc);
gl.vertexAttribPointer(aLoc,2,gl.FLOAT,false,0,0);

gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
const tex=gl.createTexture();
gl.bindTexture(gl.TEXTURE_2D,tex);
gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
gl.texImage2D(gl.TEXTURE_2D,0,gl.RGB,1,1,0,gl.RGB,gl.UNSIGNED_BYTE,new Uint8Array([0,0,0]));

const U=n=>gl.getUniformLocation(prog,n);
const uYaw=U('yaw'), uPitch=U('pitch'), uFov=U('fovYv'), uRes=U('res');
const uGain=U('gain'), uGamma=U('gamma');

let yaw=Math.PI, pitch=0, fovT=75;
const VSENS = 1.9;      // vertical drag boost: 1:1 is far too slow on a wide canvas
const PITCH_MAX = 1.55; // ~89 deg, so the nadir is actually reachable
let velYaw=0, velPitch=0;
let dragging=false, lx=0, ly=0, lmove=0, pinch=null;

// radians per pixel such that dragging one canvas-height == one vertical FOV
function dragScale(){
  // radians per pixel on each axis, from the on-screen FOV of that axis
  const w = canvas.clientWidth || 960, h = canvas.clientHeight || 480;
  const tx = Math.tan(fovT*Math.PI/360);
  let ty = tx / (w/h);
  if (w < h) { ty = tx; }
  const fovX = 2*Math.atan(tx), fovY = 2*Math.atan(ty);
  return { kx: fovX/w, ky: (fovY/h)*VSENS };
}

canvas.addEventListener('pointerdown', e=>{
  dragging=true; lx=e.clientX; ly=e.clientY; lmove=performance.now();
  velYaw=0; velPitch=0;
  canvas.classList.add('drag'); canvas.setPointerCapture(e.pointerId);
});
canvas.addEventListener('pointerup', ()=>{ dragging=false; canvas.classList.remove('drag'); });
canvas.addEventListener('pointercancel', ()=>{ dragging=false; canvas.classList.remove('drag'); });
canvas.addEventListener('pointermove', e=>{
  if(!dragging) return;
  const now = performance.now();
  const dts = Math.max(8, now - lmove) / 1000;   // seconds
  lmove = now;
  const dx=e.clientX-lx, dy=e.clientY-ly; lx=e.clientX; ly=e.clientY;
  const {kx, ky} = dragScale();
  const sy = invertY ? -1 : 1;          // invert-Y: drag up to look down
  yaw   -= dx*kx;
  pitch += dy*ky*sy;
  pitch = Math.max(-PITCH_MAX, Math.min(PITCH_MAX, pitch));
  velYaw   = (-dx*kx)/dts;      // radians per second
  velPitch = ( dy*ky*sy)/dts;
});
canvas.addEventListener('wheel', e=>{ e.preventDefault();
  fovT = Math.max(30, Math.min(120, fovT + (e.deltaY>0?4:-4)));
  $('fov').value = fovT;
},{passive:false});
window.addEventListener('keydown', e=>{
  const step = 0.09;
  if(e.key==='ArrowLeft'){ yaw += step; velYaw=velPitch=0; e.preventDefault(); }
  else if(e.key==='ArrowRight'){ yaw -= step; velYaw=velPitch=0; e.preventDefault(); }
  else if(e.key==='ArrowUp'){ pitch = Math.max(-PITCH_MAX, pitch-step); velYaw=velPitch=0; e.preventDefault(); }
  else if(e.key==='ArrowDown'){ pitch = Math.min(PITCH_MAX, pitch+step); velYaw=velPitch=0; e.preventDefault(); }
  else if(e.key==='+'||e.key==='='){ fovT=Math.max(30,fovT-4); $('fov').value=fovT; }
  else if(e.key==='-'){ fovT=Math.min(120,fovT+4); $('fov').value=fovT; }
});
canvas.addEventListener('dblclick', ()=>{ yaw=Math.PI; pitch=0; velYaw=0; velPitch=0; fovT=75; $('fov').value=75; });
$('fov').oninput = e => { fovT = +e.target.value; if(typeof gfQueue==='function') gfQueue(); };

// pinch zoom
canvas.addEventListener('touchmove', e=>{
  if(e.touches.length!==2) return;
  e.preventDefault();
  const d=Math.hypot(e.touches[0].clientX-e.touches[1].clientX, e.touches[0].clientY-e.touches[1].clientY);
  if(pinch!=null){ fovT = Math.max(30, Math.min(120, fovT - (d-pinch)*0.12)); $('fov').value=fovT; }
  pinch=d;
},{passive:false});
canvas.addEventListener('touchend', ()=>{ pinch=null; });

const img=new Image();
let ready=false, busy=false, srcMode='mjpeg', frames=0;
img.onload = ()=>{ ready=true; busy=false; noteFrame(); };
img.onerror = ()=>{ busy=false; };
function grab(){ if(asleep||srcMode!=='mjpeg'||mode!=='360'||busy) return; busy=true; img.src='/frame.jpg?t='+Date.now(); }

// ---- WebCodecs path: the camera already sends H.264, so let the browser decode it ----
const wcCanvas=document.getElementById('wc');
const wcCtx=wcCanvas.getContext('2d',{willReadFrequently:false});
const flatwc=document.getElementById('flatwc');
const flatwcCtx=flatwc.getContext('2d');
let decoder=null, CODEC='avc1.640028', h264Abort=null;

function isKeyFrame(au){
  for(let i=0;i+4<au.length;i++){
    if(au[i]===0&&au[i+1]===0&&au[i+2]===0&&au[i+3]===1){
      if((au[i+4]&0x1f)===5) return true; i+=4;
    } else if(au[i]===0&&au[i+1]===0&&au[i+2]===1){
      if((au[i+3]&0x1f)===5) return true; i+=3;
    }
  }
  return false;
}

function unsupported(msg){
  $('veil').style.display='flex';
  $('veil').firstElementChild.innerHTML =
    msg + '<br><span style="opacity:.7">restart the server with --mode fmp4 or --mode mjpeg</span>';
}

const vid = document.getElementById('vid');
let fmp4Abort = null;

let fmp4Gen = 0;
function stopFmp4(){
  fmp4Gen++;
  if(fmp4Abort){ try{ fmp4Abort.abort(); }catch(e){} fmp4Abort = null; }
}

async function fmp4Session(myGen){
  // One MediaSource + one HTTP stream, resolved when the stream ends.
  return new Promise((resolve) => {
    const ms = new MediaSource();
    const url = URL.createObjectURL(ms);
    let done = false;
    const finish = () => {
      if(done) return;
      done = true;
      try{ URL.revokeObjectURL(url); }catch(e){}
      resolve();
    };
    vid.src = url;
    ms.addEventListener('sourceopen', async () => {
      let sb;
      try{ sb = ms.addSourceBuffer('video/mp4; codecs="' + CODEC + '"'); }
      catch(e){ unsupported('this browser cannot play ' + CODEC); finish(); return; }
      const queue = [];
      let busy = false;
      const pump = () => {
        if(busy || !queue.length || sb.updating) return;
        busy = true;
        try{ sb.appendBuffer(queue.shift()); }
        catch(e){ busy = false; queue.length = 0; }
      };
      sb.addEventListener('updateend', () => {
        busy = false;
        if(myGen !== fmp4Gen) return;              // stale session
        // Only claim readiness once there is real media.  The first updateend
        // follows the INIT segment, when buffered.length is 0 and readyState
        // is 0 - calling play() there rejects, and the old code swallowed that
        // and never tried again, leaving a decoded but paused element.
        if(vid.buffered.length){
          if(vid.currentTime < vid.buffered.start(0)){
            vid.currentTime = vid.buffered.start(0);   // late join
          }
          ready = true;
          if(vid.paused) vid.play().catch(()=>{});
        }
        pump();
      });
      fmp4Abort = new AbortController();
      const mine = fmp4Abort;
      try{
        const res = await fetch('/stream.mp4', {signal: mine.signal});
        const reader = res.body.getReader();
        let buf = new Uint8Array(0);
        while(true){
          const {done: d, value} = await reader.read();
          if(d) break;
          if(myGen !== fmp4Gen) break;
          const nb = new Uint8Array(buf.length + value.length);
          nb.set(buf); nb.set(value, buf.length); buf = nb;
          while(buf.length >= 4){
            const len = new DataView(buf.buffer, buf.byteOffset).getUint32(0, true);
            if(buf.length < 4 + len) break;
            queue.push(buf.slice(4, 4+len));
            buf = buf.slice(4+len);
            pump();
          }
        }
      }catch(e){ /* aborted */ }
      finish();
    });
  });
}

async function startFmp4(){
  // Only ever one chain of sessions. Re-entering here (wake, tab switch) used
  // to stack loops and leave sockets that nothing could abort.
  stopFmp4();
  const myGen = fmp4Gen;
  while(!asleep && myGen === fmp4Gen){
    await fmp4Session(myGen);
    if(asleep || myGen !== fmp4Gen) break;
    await new Promise(r => setTimeout(r, 1000));
  }
}

async function initStream(){
  let j = {};
  try{ j = await (await fetch('/api/info')).json(); }catch(e){}
  srcMode = j.mode || 'mjpeg';
  CODEC = j.codec || CODEC;
  if(j.stream_gen !== undefined) SEEN_GEN = j.stream_gen;
  if(srcMode==='auto'){
    // webcodecs is cheapest but needs a secure context; MSE works anywhere.
    // The server runs both, and only starts ffmpeg when something asks for mp4.
    const wc = window.isSecureContext && ('VideoDecoder' in window);
    srcMode = wc ? 'webcodecs' : 'fmp4';
    $('s_pick') && ($('s_pick').textContent = wc ? 'webcodecs' : 'fmp4 (no secure ctx)');
  }
  if(srcMode==='mjpeg'){
    // only the mjpeg path needs the multipart stream.  Opening it in another
    // mode used to leave a server thread blocked on frames that never come.
    if(!asleep) $('flat').src = '/stream.mjpg';
    return;
  }
  if(srcMode==='fmp4'){
    startFmp4();
    // some browsers refuse autoplay; offer a tap rather than a frozen frame
    clearInterval(window._playWatch);
    window._playWatch = setInterval(() => {
      if(asleep || srcMode!=='fmp4') return;
      if(vid.buffered.length && vid.paused){
        if(veilMode !== 'paused') showVeil('paused',
          'video is paused<br><span style="opacity:.7">tap to start</span>');
      } else {
        hideVeil('paused');             // playing again -> get out of the way
      }
    }, 1000);
    return;
  }
  if(!('VideoDecoder' in window)){ unsupported('this browser has no WebCodecs'); return; }
  startH264().catch(e=>console.warn('h264 session failed', e));
}

let h264Gen = 0;
function stopH264(){
  h264Gen++;
  if(h264Abort){ try{ h264Abort.abort(); }catch(e){} h264Abort = null; }
  if(decoder){ try{ decoder.close(); }catch(e){} decoder = null; }
}

async function h264Session(myGen){
  // One decoder and one HTTP stream, resolved when that stream ends. The
  // server closes /stream.h264 when the camera stops streaming, and this
  // camera does stop: a capture resets it, and it also drops on its own. This
  // used to be a fetch opened once at page load, so the first reset left the
  // page decoding a stream whose producer had gone, with nothing to notice.
  return new Promise((resolve) => {
    let dec = null;
    const done = () => {
      try{ dec.close(); }catch(e){}
      if(decoder === dec) decoder = null;
      resolve();
    };
    h264Abort = new AbortController();
    const mine = h264Abort;
    try{
      dec = new VideoDecoder({
        output: f => {
          if(myGen !== h264Gen){ f.close(); return; }
          if(wcCanvas.width!==f.displayWidth){ wcCanvas.width=f.displayWidth; wcCanvas.height=f.displayHeight; }
          wcCtx.drawImage(f,0,0);
          ready=true;
          noteFrame();
          const tq = wcPending.get(f.timestamp);
          if(tq !== undefined){ LAT = LAT*0.8 + (performance.now()-tq)*0.2; wcPending.delete(f.timestamp); }
          if(mode==='flat'){ flatwc.width=wcCanvas.width; flatwc.height=wcCanvas.height;
                             flatwcCtx.drawImage(wcCanvas,0,0); }
          f.close();
        },
        error: e => {
          console.error('VideoDecoder error', e);
          // A decoder that has errored stays closed, so feed it nothing more
          // and let startH264() open a fresh one.
          try{ mine.abort(); }catch(_){}
        }
      });
      dec.configure({codec:CODEC, avc:{format:'annexb'}, optimizeForLatency:true});
    }catch(e){
      unsupported('this browser cannot decode ' + CODEC);
      resolve();
      return;
    }
    decoder = dec;
    wcPending.clear();
    (async () => {
      let buf=new Uint8Array(0), ts=0, started=false;
      try{
        const res = await fetch('/stream.h264', {signal:mine.signal});
        const reader = res.body.getReader();
        while(true){
          const {done: d, value} = await reader.read();
          if(d) break;
          if(myGen !== h264Gen) break;
          const nb=new Uint8Array(buf.length+value.length); nb.set(buf); nb.set(value,buf.length); buf=nb;
          while(buf.length>=4){
            const len=new DataView(buf.buffer,buf.byteOffset).getUint32(0,true);
            if(buf.length < 4+len) break;
            const au=buf.slice(4,4+len);
            buf=buf.slice(4+len);
            // A subscriber joins mid-GOP: the camera only sends SPS+PPS+IDR
            // every ~15 access units. Feeding a delta to a fresh decoder
            // errors it out, and nothing would ever start it again, so wait
            // for the IDR instead.
            const key = isKeyFrame(au);
            if(!started && !key) continue;
            started = true;
            const stamp = (ts += 33333);
            wcPending.set(stamp, performance.now());
            if(wcPending.size > 240) wcPending.clear();
            try{
              dec.decode(new EncodedVideoChunk({
                type: key?'key':'delta', timestamp:stamp, data:au }));
            }catch(e){ /* not configured yet - drop */ }
          }
        }
      }catch(e){ /* aborted */ }
      done();
    })();
  });
}

async function startH264(){
  // Only ever one chain of sessions; re-entering here must not stack readers.
  stopH264();
  const myGen = h264Gen;
  while(!asleep && myGen === h264Gen){
    await h264Session(myGen);
    if(asleep || myGen !== h264Gen) break;
    await new Promise(r => setTimeout(r, 1000));
  }
}

let last=performance.now(), lastDiag=0;
let lastFrameAt=performance.now(), lastVidT=-1;
function noteFrame(){ lastFrameAt=performance.now(); }
function draw(now){
  requestAnimationFrame(draw);
  const dt=Math.min(0.05,(now-last)/1000); last=now;
  if(!dragging){
    if(velYaw || velPitch){
      yaw   += velYaw*dt;
      pitch += velPitch*dt;
      const decay = Math.pow(0.02, dt);      // ~0.25 s to almost stop
      velYaw *= decay; velPitch *= decay;
      if(Math.abs(velYaw)   < 0.02) velYaw = 0;
      if(Math.abs(velPitch) < 0.02) velPitch = 0;
      pitch=Math.max(-PITCH_MAX,Math.min(PITCH_MAX,pitch));
    }
    if(spin) yaw += dt*0.25;
  }
  if(srcMode==='fmp4' && vid.currentTime !== lastVidT){
    lastVidT = vid.currentTime; noteFrame();
  }
  if(!asleep) grab();           // keep fetching even before the first frame lands
  if(now - lastDiag > 500){
    lastDiag = now;
    $('diag').textContent = (srcMode==='fmp4')
      ? 'fmp4 paused=' + vid.paused + ' readyState=' + vid.readyState +
        ' t=' + vid.currentTime.toFixed(1) + ' buffered=' + vid.buffered.length +
        (vid.buffered.length ? ' [' + vid.buffered.start(0).toFixed(1) + '-' +
                               vid.buffered.end(0).toFixed(1) + ']' : '')
      : srcMode + ' frames=' + frames;
  }
  if(mode!=='360'||!ready) return;
  const w=canvas.clientWidth||960, h=canvas.clientHeight||480;
  if(canvas.width!==w||canvas.height!==h){ canvas.width=w; canvas.height=h; }
  gl.viewport(0,0,w,h);
  gl.bindTexture(gl.TEXTURE_2D,tex);
  const src = (srcMode==='webcodecs') ? wcCanvas
            : (srcMode==='fmp4')      ? vid
            : img;
  if(srcMode==='fmp4' && vid.readyState < 2) return;
  gl.texImage2D(gl.TEXTURE_2D,0,gl.RGB,gl.RGB,gl.UNSIGNED_BYTE,src);
  gl.uniform2f(uRes,w,h);
  gl.uniform1f(uYaw,yaw);
  gl.uniform1f(uPitch,pitch);
  gl.uniform1f(uFov,fovT*Math.PI/180);
  gl.uniform1f(uGain,gain);
  gl.uniform1f(uGamma,gamma);
  gl.drawArrays(gl.TRIANGLE_STRIP,0,4);
}
requestAnimationFrame(draw);
initStream().catch(e=>console.warn('stream init failed', e));

// ---- server-side GPU flat view (equirect2flat on the Mali GPU) ----
// Independent of the browser 360 viewer above: this one asks the box to
// reproject a real camera frame and returns a still image.  When it is off, or
// when the GPU path is unavailable, nothing else on this page changes.
let gfURL=null, gfBusy=false, gfTimer=null, gfOn=false;
const gfImg=$('glflatimg');
function gfSetStatus(t){ $('gfstat').textContent = t; }
function gfShow(on){
  gfOn = on;
  gfImg.style.display = on ? 'block' : 'none';
  for(const id of ['gfyawlab','gfpitchlab','gfstat'])
    $(id).style.display = on ? (id==='gfstat' ? 'inline' : 'flex') : 'none';
  if(!on){ if(gfURL){ URL.revokeObjectURL(gfURL); gfURL=null; } gfImg.removeAttribute('src'); }
}
async function gfLoad(){
  if(!gfOn || gfBusy) return;
  gfBusy = true;
  const stage = $('stage');
  const aw = stage.clientWidth||1280, ah = stage.clientHeight||720;
  const w = Math.max(320, Math.min(1280, Math.round(aw/2)*2));
  const h = Math.max(180, Math.round(w*ah/aw/2)*2);
  // .png, not .jpg: the jpeg path has to spawn ffmpeg again (~1.2 s on this
  // box) just to re-encode, while the tool writes the PNG itself for ~10 ms
  const url = '/flat.png?yaw='+$('gfyaw').value+'&pitch='+$('gfpitch').value
            + '&fov='+Math.round(fovT)+'&w='+w+'&h='+h+'&t='+Date.now();
  gfSetStatus('rendering '+w+'x'+h+'\u2026');
  const t0 = performance.now();
  try{
    const r = await fetch(url);
    if(!r.ok) throw new Error((await r.text()).trim() || ('HTTP '+r.status));
    const blob = await r.blob();
    const nu = URL.createObjectURL(blob);
    if(gfURL) URL.revokeObjectURL(gfURL);
    gfURL = nu;
    gfImg.src = nu;
    gfImg.style.display = 'block';
    gfSetStatus(Math.round(performance.now()-t0)+' ms');
  }catch(e){
    gfSetStatus('unavailable: '+e.message);
    gfImg.style.display = 'none';
  }finally{ gfBusy = false; }
}
function gfQueue(delay){ clearTimeout(gfTimer); gfTimer = setTimeout(gfLoad, delay===undefined?350:delay); }
$('glflat').onchange = e => { gfShow(e.target.checked); if(e.target.checked) gfQueue(0); };
$('gfyaw').oninput  = e => { $('gfyawl').innerHTML = e.target.value+'&deg;'; gfQueue(); };
$('gfpitch').oninput = e => { $('gfpitchl').innerHTML = e.target.value+'&deg;'; gfQueue(); };
</script>
<script>
fetch('/api/quality').then(r=>r.json()).then(q=>{
  const s=document.getElementById('quality'); if(!s) return;
  const v=JSON.stringify({res:q.res,bitrate:q.bitrate});
  for(const o of s.options){ if(o.value===v){ s.value=o.value; break; } }
}).catch(()=>{});
</script>
</body></html>"""


class Server(ThreadingHTTPServer):
    """HTTPS-capable server that does not handshake in the accept loop.

    Wrapping the listening socket with do_handshake_on_connect=True (the
    default) makes accept() block until each client finishes its handshake.
    Browsers routinely open sockets they never complete - preconnect, a TLS
    probe, a cancelled tab - and each one stalls every other client, which
    presents as "took too long to respond". Deferring the handshake to the
    per-connection thread costs nothing and removes the whole class of stall.
    """
    daemon_threads = True
    ssl_ctx = None

    def get_request(self):
        sock, addr = self.socket.accept()
        if self.ssl_ctx is None:
            return sock, addr
        # One port, both schemes: peek at the first byte. A TLS ClientHello
        # starts with 0x16 (handshake); every HTTP method starts with an ASCII
        # letter. This lets http:// and https:// work on the same port, which
        # matters for comparing the MSE path (plain http) against the WebCodecs
        # path (secure context) against the same camera at the same moment.
        try:
            sock.settimeout(3.0)
            first = sock.recv(1, _socket.MSG_PEEK)
        except OSError:
            first = b""
        finally:
            try:
                sock.settimeout(None)
            except OSError:
                pass
        if first == b"\x16":
            return self.ssl_ctx.wrap_socket(
                sock, server_side=True, do_handshake_on_connect=False), addr
        return sock, addr


class Handler(BaseHTTPRequestHandler):
    capture = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        cap = self.capture

        if path == "/api/quality":
            return self._send(200, "application/json",
                              json.dumps({"res": VIDEO_RES,
                                          "bitrate": VIDEO_BITRATE}).encode())

        if path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", PAGE.encode())

        if path == "/api/info":
            body = json.dumps({
                "fw_version": cap.info.get("fw_version"),
                "hw_version": cap.info.get("hw_version"),
                "fps": round(cap.fps, 1),
                "mode": cap.mode,
                "ffmpeg": cap.ffmpeg_ok,
                "bytes_out": cap.bytes_out,
                "idle_timeout": cap.idle_timeout,
                "streaming": cap.streaming,
                "subscribers": len(cap.subs),
                "codec": "avc1.640028",
                "frames": cap.frames,
                "stream_gen": cap.stream_gen,
                "last_shutter": cap.last_shutter,
                "photo_bytes": len(cap.last_photo or b""),
                "photo_at": cap.photo_at or None,
                "error": cap.error,
            }).encode()
            return self._send(200, "application/json", body)

        if path == "/frame.jpg":
            cap.last_request = time.time()
            jpg = cap.wait_frame(3.0)
            if not jpg:
                return self._send(503, "text/plain", b"no frame yet")
            return self._send(200, "image/jpeg", jpg)

        if path == "/api/flat-status":
            return self._send(200, "application/json",
                              json.dumps(flat_status()).encode())

        if path in ("/flat.jpg", "/flat.png", "/flat"):
            # Server-side reprojection of the latest equirect frame on the GPU.
            # Nothing here runs unless someone asks for it, and any failure is
            # a plain 503 that leaves the rest of the page untouched.
            cap.last_request = time.time()
            qs = parse_qs(urlparse(self.path).query)

            def qnum(key, default):
                try:
                    return float(qs.get(key, [default])[0])
                except (TypeError, ValueError):
                    return float(default)

            yaw = ((qnum("yaw", 0.0) + 180.0) % 360.0) - 180.0
            pitch = max(-89.0, min(89.0, qnum("pitch", 0.0)))
            fov = max(20.0, min(150.0, qnum("fov", 90.0)))
            w = max(160, min(1920, int(qnum("w", 1280))))
            h = max(90, min(1080, int(qnum("h", 640))))
            if w * h > 2500000:
                h = max(90, 2500000 // w)
            jpeg = path != "/flat.png"

            if not FLAT_LOCK.acquire(timeout=25):
                return self._send(503, "text/plain", b"flat view: busy")
            try:
                png, src = grab_equirect_png(cap)
                body, ms = render_flat(png, yaw, pitch, fov, w, h, jpeg)
            except FlatError as e:
                _flat_status["t"] = 0.0     # make /api/flat-status re-probe
                print("[flat] " + str(e), flush=True)
                return self._send(503, "text/plain", str(e).encode())
            except Exception as e:
                print("[flat] unexpected %r" % (e,), flush=True)
                return self._send(503, "text/plain",
                                  ("flat view: " + str(e)).encode())
            finally:
                FLAT_LOCK.release()
            print("[flat] %s %dx%d yaw=%.0f pitch=%.0f fov=%.0f from=%s %.0fms %dB"
                  % (path, w, h, yaw, pitch, fov, src, ms, len(body)), flush=True)
            return self._send(200, "image/jpeg" if jpeg else "image/png", body,
                              {"X-Flat-Ms": "%.0f" % ms, "X-Flat-Source": src})

        if path == "/api/photo.jpg":
            pic = cap.last_photo
            if not pic:
                return self._send(404, "text/plain", b"no photo yet")
            return self._send(200, "image/jpeg", pic,
                              {"Cache-Control": "no-store"})

        if path == "/api/snapshot.jpg":
            cap.last_request = time.time()
            jpg = cap.wait_frame(3.0) or b""
            return self._send(200, "image/jpeg", jpg,
                              {"Content-Disposition": 'attachment; filename="madv-frame.jpg"'})

        if path == "/stream.mjpg":
            cap.last_request = time.time()
            # HTTP/1.1 streaming needs explicit chunked framing, otherwise
            # clients sit waiting for a Content-Length that never comes.
            self.send_response(200)
            self.send_header("Content-Type",
                             "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def chunk(data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                cap.bytes_out += len(data)

            print(f"[stream] client attached, latest={'yes' if cap.latest else 'no'}",
                  flush=True)
            sent = 0
            try:
                last = None
                last_send = time.time()
                while True:
                    with cap.cond:
                        if cap.latest is last:
                            cap.cond.wait(2.0)
                        jpg = cap.latest
                    if jpg is None or jpg is last:
                        if not cap.streaming and time.time() - last_send > 5:
                            return
                        continue
                    last = jpg
                    sent += 1
                    if sent == 1 or sent % 60 == 0:
                        print(f"[stream] sent {sent} frames ({len(jpg)} B)",
                              flush=True)
                    chunk(b"--frame\r\nContent-Type: image/jpeg\r\n"
                          b"Content-Length: " + str(len(jpg)).encode() +
                          b"\r\n\r\n" + jpg + b"\r\n")
                    self.wfile.flush()
                    cap.last_request = time.time()
                    last_send = time.time()
            except (BrokenPipeError, ConnectionResetError):
                return
        if path == "/stream.mp4":
            if not cap.ffmpeg_ok:
                return self._send(503, "text/plain",
                                  b"ffmpeg not installed: use https (webcodecs) "
                                  b"or install ffmpeg for the MSE path")
            cap.last_request = time.time()
            q = cap.subscribe("frag")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def chunk(data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                cap.bytes_out += len(data)

            try:
                import struct as _s
                sent_init = False
                last_send = time.time()
                while True:
                    if not sent_init and cap.mp4_init:
                        chunk(_s.pack("<I", len(cap.mp4_init)) + cap.mp4_init)
                        self.wfile.flush()
                        sent_init = True
                        cap.last_request = time.time()
                        last_send = time.time()
                    if not q:
                        time.sleep(0.004)
                        if not cap.running:
                            break
                        # The encoder was stopped (idle). Sit here forever and
                        # the browser never sees EOF and never reconnects - that
                        # is how one client ended up with three zombie sockets.
                        if not cap.streaming and time.time() - last_send > 5:
                            break
                        continue
                    frag = q.popleft()
                    chunk(_s.pack("<I", len(frag)) + frag)
                    self.wfile.flush()
                    # delivering a fragment IS a viewer. Refreshing only when
                    # the request starts made every stream die at exactly
                    # --idle-timeout seconds.
                    cap.last_request = time.time()
                    last_send = time.time()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                cap.unsubscribe(q, "frag")
            return

        if path == "/live.mp4":
            if not cap.ffmpeg_ok:
                return self._send(503, "text/plain",
                                  b"ffmpeg not installed: use https (webcodecs) "
                                  b"or install ffmpeg for the mp4 path")
            cap.want_mp4 = time.time()
            # Standard-consumable fragmented MP4: init segment then fragments,
            # verbatim, no framing. /stream.mp4 is length-prefixed because the
            # page needs to split records; anything else - ffmpeg, VLC, OBS, a
            # <video src=...> - wants the plain stream.
            cap.last_request = time.time()
            q = cap.subscribe("frag")
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def chunk(data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                cap.bytes_out += len(data)

            try:
                sent_init = False
                last_send = time.time()
                while True:
                    if not sent_init and cap.mp4_init:
                        chunk(cap.mp4_init); self.wfile.flush()
                        sent_init = True
                        cap.last_request = time.time(); last_send = time.time()
                    if not q:
                        time.sleep(0.004)
                        if not cap.running:
                            break
                        if not cap.streaming and time.time() - last_send > 5:
                            break
                        continue
                    frag = q.popleft()
                    chunk(frag); self.wfile.flush()
                    cap.last_request = time.time(); last_send = time.time()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                cap.unsubscribe(q, "frag")
            return

        if path == "/stream.h264":
            cap.last_request = time.time()
            q = cap.subscribe()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def chunk(data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                cap.bytes_out += len(data)

            try:
                import struct as _s
                last_send = time.time()
                while True:
                    if not q:
                        time.sleep(0.004)
                        if not cap.running:
                            break
                        if not cap.streaming and time.time() - last_send > 5:
                            break
                        continue
                    au = q.popleft()
                    chunk(_s.pack("<I", len(au)) + au)
                    self.wfile.flush()
                    cap.last_request = time.time()
                    last_send = time.time()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                cap.unsubscribe(q)
            return

        if path == "/thumb.jpg":
            t = cap.latest_thumb
            if not t:
                return self._send(404, "text/plain", b"no thumbnail yet")
            return self._send(200, "image/jpeg", t)

        return self._send(404, "text/plain", b"not found")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/sleep":
            self.capture.sleep_now = True    # one-shot; does not touch the config
            return self._send(200, "application/json", b'{"ok":true}')
        if path == "/api/quality":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
            except ValueError:
                return self._send(400, "text/plain", b"bad json")
            try:
                res = int(body.get("res", 9))
                bitrate = int(body.get("bitrate", 8))
            except (TypeError, ValueError):
                return self._send(400, "text/plain", b"bad quality")
            if res not in (9, 10, 11) or not 1 <= bitrate <= 16:
                return self._send(400, "text/plain", b"bad quality")
            set_quality(res, bitrate, persist=True)
            self.capture.reconfig.set()
            return self._send(200, "application/json",
                              b'{"ok":true,"res":%d,"bitrate":%d}' % (res, bitrate))
        if path == "/api/shutter":
            self.capture.last_request = time.time()
            self.capture.request("shutter")
            return self._send(200, "application/json", b'{"ok":true}')
        return self._send(404, "text/plain", b"not found")


def set_quality(res, bitrate, persist=False):
    global VIDEO_RES, VIDEO_BITRATE
    VIDEO_RES, VIDEO_BITRATE = int(res), int(bitrate)
    if persist:
        try:
            os.makedirs(os.path.dirname(QUALITY_FILE), exist_ok=True)
            with open(QUALITY_FILE, "w") as f:
                json.dump({"res": VIDEO_RES, "bitrate": VIDEO_BITRATE}, f)
        except OSError as e:
            print("[capture] could not save quality:", e, flush=True)


def ensure_cert(bind_addr, certdir):
    """Return (cert, key), generating a self-signed pair with SANs if needed.

    WebCodecs (`VideoDecoder`) is only exposed in a secure context, so
    `--mode webcodecs` cannot work over plain http on a LAN address. A
    self-signed certificate is enough: the browser warns once, the user
    accepts, and the page is then a secure context. No CA, no tailnet, and it
    works for any device on the LAN - which is the point of shipping it.
    """
    os.makedirs(certdir, exist_ok=True)
    cert = os.path.join(certdir, "cert.pem")
    key = os.path.join(certdir, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        return cert, key

    if not shutil.which("openssl"):
        raise SystemExit(
            "openssl not found - needed once to generate a self-signed "
            "certificate. Install openssl, or pass --cert/--key.")

    sans = ["DNS:localhost", "IP:127.0.0.1"]
    host = _socket.gethostname()
    if host and host != "localhost":
        sans.append("DNS:" + host)
    if bind_addr not in ("0.0.0.0", "::", ""):
        sans.append("IP:" + bind_addr)
    # every local IPv4, so whichever address the user actually types matches
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True,
                             text=True, timeout=3).stdout
        for ip in out.split():
            if ip.count(".") == 3:
                sans.append("IP:" + ip)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        for info in _socket.getaddrinfo(host, None, _socket.AF_INET):
            sans.append("IP:" + info[4][0])
    except OSError:
        pass
    san = ",".join(dict.fromkeys(sans))

    print(f"[tls] generating a self-signed certificate for {san}", flush=True)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", key, "-out", cert, "-days", "825",
         "-subj", "/CN=free60 camera",
         "-addext", "subjectAltName=" + san],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        os.chmod(key, 0o600)
    except OSError:
        pass
    return cert, key


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8901)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--https", action="store_true",
                    help="a self-signed certificate for the SAME port: requests "
                         "that start with a TLS handshake are wrapped, plain "
                         "http requests are served as-is. Required for "
                         "--mode webcodecs, which needs a secure context")
    ap.add_argument("--cert", help="certificate to use with --https")
    ap.add_argument("--key", help="private key to use with --https")
    ap.add_argument("--cert-dir", default="certs",
                    help="where a generated certificate is kept (default: certs/)")
    ap.add_argument("--video-res", type=int, default=9,
                    help="liveview mode: 9=1920x960, 10=1280x640, 11=3840x1920")
    ap.add_argument("--video-bitrate", type=int, default=8,
                    help="camera bitrate index 1..8 (8=high, 1=~0.7Mbit/s)")
    ap.add_argument("--scale", type=int, default=1920,
                    help="downscale width for the web preview (0 = native)")
    ap.add_argument("--quality", type=int, default=5)
    ap.add_argument("--mode", choices=["auto", "mjpeg", "fmp4", "webcodecs"], default="mjpeg",
                    help="mjpeg: server transcodes, any browser. "
                         "fmp4: remux only (copy), near-zero CPU, browser uses "
                         "MediaSource - works over plain http. "
                         "webcodecs: relay raw H.264, secure context only. "
                         "auto: relay raw H.264 by default and start ffmpeg "
                         "remuxing only while an mp4 viewer is connected - the "
                         "page picks whichever its browser can do")
    ap.add_argument("--idle-timeout", type=int, default=60,
                    help="seconds with no viewer before the camera is put to "
                         "sleep; 0 disables (the camera runs HOT while streaming)")
    args = ap.parse_args()

    cap = Capture(scale_width=args.scale, quality=args.quality,
                  idle_timeout=args.idle_timeout, mode=args.mode).start()
    Handler.capture = cap
    # SIGTERM (systemctl stop/restart) must shut down deliberately: without a
    # handler Python dies instantly and the capture loop never gets to stop
    # live view. It must not close the session either - see _session's finally.
    def _on_signal(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _on_signal)

    srv = Server((args.bind, args.port), Handler)

    global VIDEO_RES, VIDEO_BITRATE
    VIDEO_RES, VIDEO_BITRATE = args.video_res, args.video_bitrate
    try:
        with open(QUALITY_FILE) as f:
            q = json.load(f)
        if q.get("res") in (9, 10, 11) and 1 <= int(q.get("bitrate", 8)) <= 16:
            VIDEO_RES, VIDEO_BITRATE = int(q["res"]), int(q["bitrate"])
            print("[capture] quality from state:", VIDEO_RES, VIDEO_BITRATE, flush=True)
    except (OSError, ValueError, TypeError):
        pass

    if args.https or args.cert:
        if args.cert and args.key:
            cert, key = args.cert, args.key
        else:
            cert, key = ensure_cert(args.bind, args.cert_dir)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        srv.ssl_ctx = ctx
        scheme = "https"
        print(f"[tls] serving {cert} (accept the browser warning once)",
              flush=True)
    else:
        scheme = "http"
    srv.daemon_threads = True
    print(f"serving on {scheme}://{args.bind}:{args.port}/  mode={args.mode}", flush=True)
    if not shutil.which("ffmpeg") and args.mode in ("mjpeg", "fmp4"):
        print("[warn] ffmpeg is not installed, and this mode needs it.", flush=True)
        print("       --mode auto or webcodecs over https need no ffmpeg.", flush=True)
    if args.mode == "webcodecs" and scheme != "https":
        print("[warn] webcodecs needs a secure context: browsers will show a", flush=True)
        print("       black canvas on http://<lan-ip>. Add --https, or use", flush=True)
        print("       --mode fmp4 which has no such requirement.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        cap.running = False
        # give the capture thread a moment to stop the encoder cleanly rather
        # than having the process yanked mid-command
        try:
            cap.thread.join(timeout=5)
        except Exception:
            pass


if __name__ == "__main__":
    main()
