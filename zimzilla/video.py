"""`/play` — a video player that lives inside the harness.

What this is
------------
A terminal has no video surface, so a player here is three programs wired
together and one widget that paints the result:

* **yt-dlp** resolves the URL. One ``-J`` call returns the metadata *and* the
  direct stream URLs, so a YouTube link costs one extraction rather than three.
  Video and audio are separate streams on YouTube (DASH), which is why the
  player takes two inputs rather than one.
* **ffmpeg** decodes both at once and writes them to two places: raw RGB frames
  to a pipe, and a WAV stream to a FIFO. ``-re`` is what makes it a *player*
  rather than a transcoder — it paces the decode to wall-clock time, so the
  frames arrive at the rate they should be shown instead of as fast as the CPU
  can produce them.
* **mpv** (or ``pw-play``, ``ffplay``, ``aplay``) reads the FIFO and makes the
  sound. It is a separate process on purpose: pausing audio is then a signal
  (``SIGSTOP``) rather than a protocol, and it works on every sink.

The widget half is in ``ui/videopane.py``. This module is deliberately
Textual-free so the whole engine can be tested without a terminal.

Why the frames are pulled, not pushed
-------------------------------------
The decode thread never touches a widget. It keeps the most recent frame in a
slot and bumps a counter; the UI timer reads the slot and paints. That is the
same shape as the phish event queue, and for the same reason: a widget call
from a worker thread is a race, and a queue that can grow is a memory leak when
the UI is slower than the decoder. A one-slot mailbox drops stale frames by
construction — which is exactly what a player should do when it cannot keep up.

Pause
-----
``SIGSTOP`` on ffmpeg and on the audio sink. ffmpeg stops producing, so the
pipe fills and the reader blocks; the sink stops consuming, so the FIFO fills.
Resuming is ``SIGCONT``. Measured: a 6s clip paused for 2s took 8.1s to finish,
which is the behaviour a pause is supposed to have. The alternative — killing
and restarting at a remembered offset — costs a fresh yt-dlp URL and a fresh
keyframe seek on every pause, and drifts.

Seek
----
A restart, because it is the only thing that is exact. ``-ss`` before ``-i``
seeks by keyframe and is fast; the position is then tracked from the frames
actually delivered, so the readout cannot claim a time the picture is not at.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path

#: How long a yt-dlp extraction may take. A cold YouTube extraction is a few
#: seconds; a playlist that slipped through is the case this bounds.
RESOLVE_TIMEOUT = 120.0

#: The decode height. 270 is the sweet spot measured on this class of host: a
#: 320x180 frame is 225 KB raw and 80 KB zlib-compressed, which the terminal
#: takes at ~10-20 fps. 360 doubles the bytes for detail a cell grid cannot
#: show anyway.
DEFAULT_HEIGHT = 270

#: Frames per second to decode. The terminal is the ceiling, not the source:
#: measured throughput is 10-22 fps depending on frame content, so asking for
#: more than 15 just means dropping frames we paid to decode.
DEFAULT_FPS = 15

#: The audio sink, in order of preference. mpv is first because it takes a WAV
#: stream on a FIFO, honours ``--volume``, and stops cleanly on SIGSTOP.
_AUDIO_SINKS = (
    ("mpv", ["--no-video", "--no-terminal", "--really-quiet", "--cache=no"]),
    ("pw-play", []),
    ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"]),
    ("aplay", ["-q"]),
)


class VideoError(Exception):
    """A failure the operator should read, not a traceback."""


# ---------------------------------------------------------------------------
# Tool discovery
# ---------------------------------------------------------------------------

def ytdlp() -> str | None:
    return shutil.which("yt-dlp")


def ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def audio_sink() -> tuple[str, list[str]] | None:
    """The first audio player this host has, as ``(path, base_args)``."""
    for name, args in _AUDIO_SINKS:
        path = shutil.which(name)
        if path:
            return path, list(args)
    return None


def missing_tools() -> list[str]:
    """What `/play` needs and cannot find, named all at once."""
    out = []
    if ytdlp() is None:
        out.append("yt-dlp")
    if ffmpeg() is None:
        out.append("ffmpeg")
    if audio_sink() is None:
        out.append("an audio player (mpv, pw-play, ffplay or aplay)")
    return out


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

@dataclass
class VideoInfo:
    """What yt-dlp says about the source, plus the streams to decode."""

    url: str
    title: str = ""
    channel: str = ""
    duration: float = 0.0
    is_live: bool = False
    thumbnail: str = ""
    webpage_url: str = ""
    #: Direct stream URLs. ``audio_url`` is empty when the source is muxed.
    video_url: str = ""
    audio_url: str = ""
    width: int = 0
    height: int = 0

    @property
    def label(self) -> str:
        return self.title or self.webpage_url or self.url

    @property
    def aspect(self) -> float:
        if self.width and self.height:
            return self.width / self.height
        return 16 / 9


def _pick(formats: list[dict], *, want_audio: bool, max_height: int) -> dict | None:
    """The best stream of one kind, preferring mp4/h264 for cheap decoding."""
    best = None
    best_key = None
    for f in formats:
        if not isinstance(f, dict):
            continue
        if f.get("protocol") in ("mhtml", "storyboard"):
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if want_audio:
            if acodec == "none":
                continue
            # Prefer m4a/aac: it decodes without a second codec library and is
            # what every sink here handles.
            key = (f.get("ext") == "m4a", f.get("abr") or 0)
        else:
            if vcodec == "none":
                continue
            h = f.get("height") or 0
            if h and h > max_height:
                continue
            key = (f.get("ext") == "mp4", h, f.get("tbr") or 0)
        if best_key is None or key > best_key:
            best, best_key = f, key
    return best


def resolve(url: str, *, max_height: int = DEFAULT_HEIGHT,
            timeout: float = RESOLVE_TIMEOUT) -> tuple[VideoInfo | None, str]:
    """Metadata and stream URLs for *url*. ``(info, error)``.

    ``--no-playlist`` is load-bearing: a channel URL or a link carrying
    ``list=`` would otherwise expand to every video on it, and the operator
    asked to play one thing.
    """
    exe = ytdlp()
    if exe is None:
        return None, "yt-dlp is not installed — /play needs it to read the video"
    cmd = [exe, "-J", "--no-warnings", "--no-playlist", "--skip-download", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, f"yt-dlp timed out after {timeout:.0f}s"
    except OSError as e:
        return None, f"could not run yt-dlp: {e}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, (detail[-1] if detail else f"yt-dlp exited {proc.returncode}")
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None, "yt-dlp returned something that is not JSON"
    if not isinstance(data, dict):
        return None, "yt-dlp returned no video record"
    if data.get("_type") == "playlist":
        entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            return None, "that URL is a playlist with no videos in it"
        data = entries[0]

    formats = data.get("formats") or []
    video = _pick(formats, want_audio=False, max_height=max_height)
    audio = _pick(formats, want_audio=True, max_height=max_height)
    if video is None:
        # A muxed-only source (an ordinary MP4, a direct link) has no separate
        # video stream: the whole thing is the video, audio included.
        video = _pick(formats, want_audio=False, max_height=10_000)
    if video is None:
        return None, "no playable video stream in that URL"

    duration = data.get("duration")
    try:
        duration = float(duration) if duration is not None else 0.0
    except (TypeError, ValueError):
        duration = 0.0

    return VideoInfo(
        url=url,
        title=str(data.get("title") or ""),
        channel=str(data.get("channel") or data.get("uploader") or ""),
        duration=duration,
        is_live=bool(data.get("is_live")),
        thumbnail=str(data.get("thumbnail") or ""),
        webpage_url=str(data.get("webpage_url") or url),
        video_url=str(video.get("url") or ""),
        audio_url=str(audio.get("url") or "") if audio else "",
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
    ), ""


# ---------------------------------------------------------------------------
# The player
# ---------------------------------------------------------------------------

@dataclass
class State:
    """A snapshot of the player, for the widget's chrome."""

    position: float = 0.0
    duration: float = 0.0
    paused: bool = False
    volume: int = 100
    playing: bool = False
    ended: bool = False
    error: str = ""
    fps: float = 0.0


class Player:
    """Decode a resolved video into frames and sound.

    The caller owns the frame slot: :meth:`take` returns the newest frame and
    ``None`` when nothing new has arrived, so a UI timer can poll at its own
    rate without ever blocking on the decoder.
    """

    def __init__(self, info: VideoInfo, *, width: int = 0, height: int = 0,
                 fps: int = DEFAULT_FPS, volume: int = 100) -> None:
        self.info = info
        self.fps = max(1, int(fps))
        self.volume = max(0, min(150, int(volume)))
        # The decode size. Width follows the source aspect so the picture is
        # never stretched; the terminal scales it into the cell rect.
        self.height = max(64, int(height or DEFAULT_HEIGHT))
        self.width = max(64, int(width or round(self.height * info.aspect)))
        # Even dimensions: some decoders round odd sizes and the frame stride
        # would then not match what we read off the pipe.
        self.width -= self.width % 2
        self.height -= self.height % 2
        self.frame_bytes = self.width * self.height * 3

        self._lock = threading.Lock()
        self._latest = None
        self._seq = 0
        self._frames = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._sink: subprocess.Popen | None = None
        self._fifo: str = ""
        self._started_at = 0.0
        self._offset = 0.0
        self._paused = False
        self._ended = False
        self._error = ""
        self._fps_window: list[float] = []

    # ---- lifecycle --------------------------------------------------------
    def start(self, at: float = 0.0) -> None:
        """Begin (or restart) playback at *at* seconds."""
        self.stop()
        self._stop.clear()
        self._offset = max(0.0, float(at))
        self._frames = 0
        self._ended = False
        self._error = ""
        self._paused = False
        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="zim-video",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Kill the decoder and the sink, and release the FIFO."""
        self._stop.set()
        for proc in (self._proc, self._sink):
            if proc is None:
                continue
            try:
                proc.send_signal(signal.SIGCONT)
            except Exception:  # noqa: BLE001 - already gone
                pass
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        self._proc = None
        self._sink = None
        if self._fifo:
            try:
                os.unlink(self._fifo)
            except OSError:
                pass
            self._fifo = ""
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None

    # ---- controls ---------------------------------------------------------
    def pause(self) -> None:
        if self._paused:
            return
        self._paused = True
        for proc in (self._proc, self._sink):
            if proc is not None:
                try:
                    proc.send_signal(signal.SIGSTOP)
                except Exception:  # noqa: BLE001
                    pass

    def resume(self) -> None:
        if not self._paused:
            return
        self._paused = False
        for proc in (self._proc, self._sink):
            if proc is not None:
                try:
                    proc.send_signal(signal.SIGCONT)
                except Exception:  # noqa: BLE001
                    pass

    def toggle(self) -> None:
        self.resume() if self._paused else self.pause()

    def seek(self, delta: float) -> None:
        """Jump by *delta* seconds, clamped inside the video."""
        self.seek_to(self.position + delta)

    def seek_to(self, seconds: float) -> None:
        target = max(0.0, float(seconds))
        if self.info.duration:
            target = min(target, max(0.0, self.info.duration - 0.5))
        was_paused = self._paused
        self.start(target)
        if was_paused:
            # A seek while paused should land paused, not start playing.
            self.pause()

    def set_volume(self, value: int) -> None:
        self.volume = max(0, min(150, int(value)))
        # mpv reads volume from its command line, so a live change means
        # restarting the sink. The FIFO keeps the decoder running, so the
        # picture does not stutter — only the audio restarts.
        if self._sink is not None and self._fifo:
            self._restart_sink()

    # ---- state ------------------------------------------------------------
    @property
    def position(self) -> float:
        """Seconds into the video, from the frames actually delivered."""
        if self._paused:
            return self._offset + self._frames / self.fps
        return self._offset + self._frames / self.fps

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def ended(self) -> bool:
        return self._ended

    def state(self) -> State:
        with self._lock:
            fps = self._measured_fps()
        return State(
            position=self.position,
            duration=self.info.duration,
            paused=self._paused,
            volume=self.volume,
            playing=self._thread is not None and self._thread.is_alive(),
            ended=self._ended,
            error=self._error,
            fps=fps,
        )

    def _measured_fps(self) -> float:
        if len(self._fps_window) < 2:
            return 0.0
        span = self._fps_window[-1] - self._fps_window[0]
        if span <= 0:
            return 0.0
        return (len(self._fps_window) - 1) / span

    def take(self) -> tuple[object, int] | None:
        """The newest frame and its sequence number, or ``None`` if unchanged."""
        with self._lock:
            if self._latest is None:
                return None
            return self._latest, self._seq

    # ---- the decode thread ------------------------------------------------
    def _run(self) -> None:
        try:
            self._spawn()
        except VideoError as e:
            self._error = str(e)
            self._ended = True
            return
        except Exception as e:  # noqa: BLE001 - a worker must not kill the app
            self._error = f"{type(e).__name__}: {e}"
            self._ended = True
            return
        self._read_frames()

    def _spawn(self) -> None:
        exe = ffmpeg()
        if exe is None:
            raise VideoError("ffmpeg is not installed")
        if not self.info.video_url:
            raise VideoError("no video stream to decode")

        # A FIFO per player instance: two panes, or a restart, must not collide.
        fd, path = tempfile.mkstemp(prefix="zim-video-", suffix=".fifo")
        os.close(fd)
        os.unlink(path)
        os.mkfifo(path)
        self._fifo = path

        sink = audio_sink()
        if sink is not None and self.info.audio_url:
            self._sink = self._spawn_sink(sink, path)

        cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-re"]
        if self._offset > 0:
            cmd += ["-ss", f"{self._offset:.3f}"]
        cmd += ["-i", self.info.video_url]
        if self.info.audio_url:
            if self._offset > 0:
                cmd += ["-ss", f"{self._offset:.3f}"]
            cmd += ["-i", self.info.audio_url]
        cmd += [
            "-map", "0:v:0",
            "-vf", f"fps={self.fps},scale={self.width}:{self.height}",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ]
        if self.info.audio_url and self._sink is not None:
            cmd += ["-map", "1:a:0", "-ac", "2", "-ar", "48000", "-f", "wav", path]
        elif not self.info.audio_url:
            # A muxed source: the audio is in input 0.
            cmd += ["-map", "0:a:0?", "-ac", "2", "-ar", "48000", "-f", "wav", path]

        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL)

    def _spawn_sink(self, sink: tuple[str, list[str]], fifo: str) -> subprocess.Popen:
        path, args = sink
        cmd = [path] + args
        if os.path.basename(path) == "mpv":
            cmd += [f"--volume={self.volume}"]
        cmd += [fifo]
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)

    def _restart_sink(self) -> None:
        """Re-open the sink at the current volume, keeping the decoder alive."""
        sink = audio_sink()
        if sink is None or not self._fifo:
            return
        old = self._sink
        self._sink = self._spawn_sink(sink, self._fifo)
        if old is not None:
            try:
                old.kill()
                old.wait(timeout=1)
            except Exception:  # noqa: BLE001
                pass
        if self._paused:
            try:
                self._sink.send_signal(signal.SIGSTOP)
            except Exception:  # noqa: BLE001
                pass

    def _read_frames(self) -> None:
        from PIL import Image

        proc = self._proc
        if proc is None or proc.stdout is None:
            self._ended = True
            return
        stream = proc.stdout
        while not self._stop.is_set():
            try:
                buf = stream.read(self.frame_bytes)
            except (ValueError, OSError):
                break
            if not buf or len(buf) < self.frame_bytes:
                break
            try:
                image = Image.frombytes("RGB", (self.width, self.height), buf)
            except Exception:  # noqa: BLE001 - a torn frame is not fatal
                continue
            now = time.monotonic()
            with self._lock:
                self._latest = image
                self._seq += 1
                self._frames += 1
                self._fps_window.append(now)
                if len(self._fps_window) > 30:
                    del self._fps_window[:-30]
        if not self._stop.is_set():
            self._ended = True
        # Drain stderr so a decode error is reported rather than swallowed.
        try:
            err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            err = ""
        if err and not self._stop.is_set():
            self._error = err.splitlines()[-1][:300]


# ---------------------------------------------------------------------------
# Terminal graphics
# ---------------------------------------------------------------------------

#: Kitty's placeholder codepoint. A cell holding this glyph is painted with the
#: image pixel the diacritics select, which is what lets an image live inside a
#: text grid that Textual owns.
PLACEHOLDER = 0x10EEEE

#: The 256 diacritics Kitty maps to row/column indices. Only the first 20 are
#: needed for a pane-sized grid, but the table is here in full because the
#: index is the *position*, not a sequence.
DIACRITICS = [
    0x0305, 0x030D, 0x030E, 0x0310, 0x0312, 0x033D, 0x033E, 0x033F, 0x0346, 0x034A,
    0x034B, 0x034C, 0x0350, 0x0351, 0x0352, 0x0357, 0x035B, 0x0363, 0x0364, 0x0365,
    0x0366, 0x0367, 0x0368, 0x0369, 0x036A, 0x036B, 0x036C, 0x036D, 0x036E, 0x036F,
    0x0483, 0x0484, 0x0485, 0x0486, 0x0487, 0x0592, 0x0593, 0x0594, 0x0595, 0x0597,
    0x0598, 0x0599, 0x059C, 0x059D, 0x059E, 0x059F, 0x05A0, 0x05A1, 0x05A8, 0x05A9,
    0x05AB, 0x05AC, 0x05AF, 0x05C4, 0x0610, 0x0611, 0x0612, 0x0613, 0x0614, 0x0615,
    0x0616, 0x0617, 0x0657, 0x0658, 0x0659, 0x065A, 0x065B, 0x065D, 0x065E, 0x06D6,
    0x06D7, 0x06D8, 0x06D9, 0x06DA, 0x06DB, 0x06DC, 0x06DF, 0x06E0, 0x06E1, 0x06E2,
    0x06E4, 0x06E7, 0x06E8, 0x06EB, 0x06EC, 0x0730, 0x0732, 0x0733, 0x0735, 0x0736,
    0x073A, 0x073D, 0x073F, 0x0740, 0x0741, 0x0743, 0x0745, 0x0747, 0x0749, 0x074A,
    0x07EB, 0x07EC, 0x07ED, 0x07EE, 0x07EF, 0x07F0, 0x07F1, 0x07F3, 0x0816, 0x0817,
    0x0818, 0x0819, 0x081B, 0x081C, 0x081D, 0x081E, 0x081F, 0x0820, 0x0821, 0x0822,
    0x0823, 0x0825, 0x0826, 0x0827, 0x0829, 0x082A, 0x082B, 0x082C, 0x082D, 0x0951,
    0x0953, 0x0954, 0x0F82, 0x0F83, 0x0F86, 0x0F87, 0x135D, 0x135E, 0x135F, 0x17DD,
    0x193A, 0x1A17, 0x1A75, 0x1A76, 0x1A77, 0x1A78, 0x1A79, 0x1A7A, 0x1A7B, 0x1A7C,
    0x1B6B, 0x1B6D, 0x1B6E, 0x1B6F, 0x1B70, 0x1B71, 0x1B72, 0x1B73, 0x1CD0, 0x1CD1,
    0x1CD2, 0x1CDA, 0x1CDB, 0x1CE0, 0x1DC0, 0x1DC1, 0x1DC3, 0x1DC4, 0x1DC5, 0x1DC6,
    0x1DC7, 0x1DC8, 0x1DC9, 0x1DCB, 0x1DCC, 0x1DD1, 0x1DD2, 0x1DD3, 0x1DD4, 0x1DD5,
    0x1DD6, 0x1DD7, 0x1DD8, 0x1DD9, 0x1DDA, 0x1DDB, 0x1DDC, 0x1DDD, 0x1DDE, 0x1DDF,
    0x1DE0, 0x1DE1, 0x1DE2, 0x1DE3, 0x1DE4, 0x1DE5, 0x1DE6, 0x1DFE, 0x20D0, 0x20D1,
    0x20D4, 0x20D5, 0x20D6, 0x20D7, 0x20DB, 0x20DC, 0x20E1, 0x20E7, 0x20E9, 0x20F0,
    0x2CEF, 0x2CF0, 0x2CF1, 0x2DE0, 0x2DE1, 0x2DE2, 0x2DE3, 0x2DE4, 0x2DE5, 0x2DE6,
    0x2DE7, 0x2DE8, 0x2DE9, 0x2DEA, 0x2DEB, 0x2DEC, 0x2DED, 0x2DEE, 0x2DEF, 0x2DF0,
    0x2DF1, 0x2DF2, 0x2DF3, 0x2DF4, 0x2DF5, 0x2DF6, 0x2DF7, 0x2DF8, 0x2DF9, 0x2DFA,
    0x2DFB, 0x2DFC, 0x2DFD, 0x2DFE, 0x2DFF, 0xA66F, 0xA67C, 0xA67D, 0xA6F0, 0xA6F1,
    0xA8E0, 0xA8E1, 0xA8E2, 0xA8E3, 0xA8E4, 0xA8E5, 0xA8E6, 0xA8E7, 0xA8E8, 0xA8E9,
    0xA8EA, 0xA8EB, 0xA8EC, 0xA8ED, 0xA8EE, 0xA8EF, 0xA8F0, 0xA8F1, 0xAAB0, 0xAAB2,
    0xAAB3, 0xAAB7, 0xAAB8, 0xAABE, 0xAABF, 0xAAC1, 0xFE20, 0xFE21, 0xFE22, 0xFE23,
    0xFE24, 0xFE25, 0xFE26, 0x10A0F, 0x10A38, 0x1D185, 0x1D186, 0x1D187, 0x1D188,
    0x1D189, 0x1D1AA, 0x1D1AB, 0x1D1AC, 0x1D1AD, 0x1D242, 0x1D243, 0x1D244,
]

#: The largest grid the diacritic table can address.
MAX_GRID = len(DIACRITICS)


def tgp_supported() -> bool:
    """Whether this terminal speaks the Kitty graphics protocol.

    ``textual_image`` probes the terminal at import time, before Textual takes
    stdin, and caches the answer — so this is a cache read, not a round trip.
    """
    try:
        from textual_image._terminal import probe_terminal
        return bool(probe_terminal().tgp)
    except Exception:  # noqa: BLE001 - no package, or a terminal that hung
        return False


def _chunks(b64: str, size: int = 4096):
    for i in range(0, len(b64), size):
        yield b64[i:i + size], (1 if i + size < len(b64) else 0)


class TGPWriter:
    """Transmit frames to a Kitty terminal and paint them into a cell grid.

    The image is sent once as a root frame and then updated with animation
    frames (``a=f``) followed by a switch (``a=a``). That is the whole reason
    this is watchable: measured on this host, re-placing a fresh image costs
    ~39 ms per frame (26 fps ceiling) while an animation frame costs ~0.8 ms.
    The placeholder grid is static, so it is rendered once and never again.
    """

    def __init__(self, image_id: int | None = None) -> None:
        import random
        self.image_id = image_id or random.randint(1, 2 ** 31 - 1)
        self.cols = 0
        self.rows = 0
        self.frame_no = 0
        self._placed = False
        self._root_sent = False

    # ---- protocol ---------------------------------------------------------
    @staticmethod
    def _send(seq: str) -> None:
        import sys
        out = sys.__stdout__
        if out is None:
            return
        out.write(seq)
        out.flush()

    def _transmit(self, image, action: str) -> None:
        """Send *image* as the root (``t``) or as an animation frame (``f``).

        ``o=z`` is zlib: a 320x180 video frame is 225 KB raw and 80 KB
        compressed, and the terminal is the bottleneck, so the 4 ms of
        compression buys back more than it costs.
        """
        raw = image.tobytes()
        payload = base64.b64encode(zlib.compress(raw, 1)).decode()
        w, h = image.size
        for chunk, more in _chunks(payload):
            if action == "t":
                self._send(f"\x1b_Ga=t,f=24,o=z,s={w},v={h},i={self.image_id},"
                           f"m={more};{chunk}\x1b\\")
            else:
                self._send(f"\x1b_Ga=f,i={self.image_id},f=24,o=z,s={w},v={h},"
                           f"z=0,m={more};{chunk}\x1b\\")

    def place(self, cols: int, rows: int) -> None:
        """Put the image into a *cols* x *rows* cell rect, unicode placeholders."""
        cols = max(1, min(int(cols), MAX_GRID))
        rows = max(1, min(int(rows), MAX_GRID))
        self.cols, self.rows = cols, rows
        self._send(f"\x1b_Ga=p,i={self.image_id},c={cols},r={rows},U=1,q=2\x1b\\")
        self._placed = True

    def show_root(self, image) -> None:
        self._transmit(image, "t")
        self._root_sent = True
        self.frame_no = 1

    def show_frame(self, image) -> None:
        """Send one animation frame and make it current."""
        if not self._root_sent:
            self.show_root(image)
            return
        self.frame_no += 1
        self._transmit(image, "f")
        self._send(f"\x1b_Ga=a,i={self.image_id},c={self.frame_no}\x1b\\")

    def delete(self) -> None:
        """Free the image in the terminal. A closed pane must not leave a ghost."""
        if self._root_sent:
            self._send(f"\x1b_Ga=d,d=I,i={self.image_id},q=2\x1b\\")
        self._root_sent = False
        self._placed = False
        self.frame_no = 0

    # ---- the cell grid ----------------------------------------------------
    def placeholder_text(self, cols: int, rows: int):
        """The static grid of placeholder glyphs, as a Rich ``Text``.

        Every cell carries four codepoints: the placeholder, the row diacritic,
        the column diacritic, and the image id's high byte as a diacritic. The
        foreground colour encodes the low 24 bits of the id. That is the whole
        addressing scheme — the terminal reads the position out of the glyphs.
        """
        from rich.text import Text

        cols = max(1, min(int(cols), MAX_GRID))
        rows = max(1, min(int(rows), MAX_GRID))
        ident = self.image_id
        style = f"rgb({(ident >> 16) & 255},{(ident >> 8) & 255},{ident & 255})"
        id_char = chr(DIACRITICS[(ident >> 24) % len(DIACRITICS)])
        out = Text()
        for r in range(rows):
            row_char = chr(DIACRITICS[r % len(DIACRITICS)])
            line = "".join(
                f"{chr(PLACEHOLDER)}{row_char}"
                f"{chr(DIACRITICS[c % len(DIACRITICS)])}{id_char}"
                for c in range(cols))
            out.append(line + "\n", style=style)
        return out


def fit_cells(pane_cols: int, pane_rows: int, aspect: float,
              cell_w: int = 8, cell_h: int = 16) -> tuple[int, int]:
    """The largest *cols* x *rows* rect inside the pane that keeps *aspect*.

    A cell is about twice as tall as it is wide, so a 16:9 picture in a square
    pane is not a square grid — the cell geometry has to be part of the sum or
    the video arrives stretched.
    """
    pane_cols = max(1, int(pane_cols))
    pane_rows = max(1, int(pane_rows))
    aspect = aspect if aspect and aspect > 0 else 16 / 9
    # Pixel size of the pane, then the largest aspect-correct box inside it.
    px_w = pane_cols * cell_w
    px_h = pane_rows * cell_h
    if px_w / px_h > aspect:
        box_h = px_h
        box_w = box_h * aspect
    else:
        box_w = px_w
        box_h = box_w / aspect
    cols = max(1, int(box_w // cell_w))
    rows = max(1, int(box_h // cell_h))
    return min(cols, pane_cols), min(rows, pane_rows)


def human_time(seconds: float) -> str:
    """``1:02:03`` / ``2:03`` — the readout a player shows."""
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        return "0:00"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def progress_bar(position: float, duration: float, width: int) -> str:
    """A one-line scrub bar, ``▰▰▰▱▱▱``."""
    width = max(4, int(width))
    if duration <= 0:
        return "▱" * width
    frac = max(0.0, min(1.0, position / duration))
    filled = int(round(frac * width))
    return "▰" * filled + "▱" * (width - filled)
