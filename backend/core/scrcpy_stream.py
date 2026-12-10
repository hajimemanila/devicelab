"""scrcpy-server 5.0.1 WebSocket streaming relay (H.264 for WebCodecs & MJPEG fallback)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import shutil
import struct
import subprocess
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from backend.core.drivers.android_adb import resolve_adb_bin
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.security import validate_serial

SCRCPY_SERVER_VERSION = "5.0.1"
DEVICE_SCRCPY_JAR = "/data/local/tmp/scrcpy-server.jar"
_FLAG_CONFIG = 1 << 63
_FLAG_KEYFRAME = 1 << 62
_PTS_MASK = (1 << 62) - 1


def find_scrcpy_server_jar() -> Path | None:
    """Locate the host scrcpy-server JAR without relying on PATH."""
    candidates = [
        os.environ.get("SCRCPY_SERVER_PATH", "").strip(),
        "/opt/homebrew/share/scrcpy/scrcpy-server",
        "/usr/local/share/scrcpy/scrcpy-server",
    ]
    for raw in candidates:
        if raw and Path(raw).is_file():
            return Path(raw)
    return None


def find_ffmpeg_bin() -> str | None:
    """Locate ffmpeg binary for H.264 -> MJPEG transcoding."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(candidate).is_file():
            return candidate
    return None


def build_scrcpy_server_args(
    scid: str,
    *,
    max_size: int = 720,
    max_fps: int = 30,
) -> list[str]:
    """Build argument list for scrcpy-server 5.0.1 over adb shell."""
    return [
        "shell",
        f"CLASSPATH={DEVICE_SCRCPY_JAR}",
        "app_process",
        "/",
        "com.genymobile.scrcpy.Server",
        SCRCPY_SERVER_VERSION,
        f"scid={scid}",
        "log_level=info",
        f"max_size={int(max_size)}",
        f"max_fps={int(max_fps)}",
        "audio=false",
        "control=false",
        "tunnel_forward=true",
        "send_device_meta=false",
        "send_dummy_byte=false",
        "send_frame_meta=true",
        "cleanup=false",
    ]


def _starts_with_sps(nal_bytes: bytes) -> bool:
    if len(nal_bytes) >= 5 and nal_bytes[:4] == b"\x00\x00\x00\x01":
        return (nal_bytes[4] & 0x1F) == 7
    if len(nal_bytes) >= 4 and nal_bytes[:3] == b"\x00\x00\x01":
        return (nal_bytes[3] & 0x1F) == 7
    return False


def pack_h264_ws_frame(pts_flags: int, nal_bytes: bytes) -> bytes:
    """Pack a scrcpy H.264 packet into a compact binary WS frame.

    Layout: [1 byte flags: bit0=config, bit1=keyframe][8-byte uint64 BE pts_us][Annex-B NALs]
    """
    is_config = bool(pts_flags & _FLAG_CONFIG) or _starts_with_sps(nal_bytes)
    is_key = bool(pts_flags & _FLAG_KEYFRAME)
    flags = (1 if is_config else 0) | (2 if is_key else 0)
    pts_us = pts_flags & _PTS_MASK
    return struct.pack(">BQ", flags, pts_us) + nal_bytes


def extract_jpegs_from_buffer(buf: bytearray) -> list[bytes]:
    """Extract complete JPEG frames (SOI 0xFFD8 .. EOI 0xFFD9) from a rolling buffer."""
    frames: list[bytes] = []
    while True:
        start = buf.find(b"\xff\xd8")
        if start == -1:
            buf.clear()
            break
        if start > 0:
            del buf[:start]
        end = buf.find(b"\xff\xd9", 2)
        if end == -1:
            break
        frames.append(bytes(buf[: end + 2]))
        del buf[: end + 2]
    return frames


async def _stream_mock_frames(
    driver: MockFleetDriver,
    serial: str,
    mode: Literal["h264", "mjpeg"],
) -> AsyncIterator[tuple[Literal["text", "bytes"], str | bytes]]:
    dev = await driver.get_device(serial)
    yield (
        "text",
        json.dumps(
            {
                "type": "meta",
                "mode": mode,
                "codec": "mock",
                "width": dev.width,
                "height": dev.height,
            }
        ),
    )
    frame_idx = 0
    while True:
        png = await driver.take_screenshot(serial)
        if mode == "mjpeg":
            with Image.open(io.BytesIO(png)) as img:
                out = io.BytesIO()
                img.convert("RGB").save(out, format="JPEG", quality=75)
                yield ("bytes", out.getvalue())
            await asyncio.sleep(0.08)
        else:
            flags = _FLAG_KEYFRAME if frame_idx % 10 == 0 else 0
            yield ("bytes", pack_h264_ws_frame(flags | (frame_idx * 33333), png[:512]))
            await asyncio.sleep(0.05)
        frame_idx += 1


async def _stream_android_scrcpy(
    adb_bin: str,
    serial: str,
    mode: Literal["h264", "mjpeg"],
    max_size: int = 720,
    max_fps: int = 30,
) -> AsyncIterator[tuple[Literal["text", "bytes"], str | bytes]]:
    clean_serial = validate_serial(serial)
    jar_path = find_scrcpy_server_jar()
    if jar_path is None:
        raise FileNotFoundError("scrcpy-server JAR not found on host")

    # Push scrcpy-server jar safely (shell=False)
    push_proc = await asyncio.to_thread(
        subprocess.run,
        [adb_bin, "-s", clean_serial, "push", str(jar_path), DEVICE_SCRCPY_JAR],
        capture_output=True,
        text=True,
        timeout=20.0,
        shell=False,
    )
    if push_proc.returncode != 0:
        raise RuntimeError(f"Failed to push scrcpy-server: {push_proc.stderr.strip()}")

    scid = f"{secrets.randbelow(0x7FFFFFFF):08x}"
    fwd_proc = await asyncio.to_thread(
        subprocess.run,
        [adb_bin, "-s", clean_serial, "forward", "tcp:0", f"localabstract:scrcpy_{scid}"],
        capture_output=True,
        text=True,
        timeout=10.0,
        shell=False,
    )
    if fwd_proc.returncode != 0:
        raise RuntimeError(f"adb forward failed: {fwd_proc.stderr.strip()}")
    local_port = int(fwd_proc.stdout.strip().splitlines()[-1])

    server_args = build_scrcpy_server_args(scid, max_size=max_size, max_fps=max_fps)
    server_proc = await asyncio.create_subprocess_exec(
        adb_bin,
        "-s",
        clean_serial,
        *server_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    ffmpeg_proc: asyncio.subprocess.Process | None = None
    feeder_task: asyncio.Task[None] | None = None

    try:
        if server_proc.stdout is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(server_proc.stdout.readline(), timeout=5.0)
        await asyncio.sleep(0.15)

        codec_hdr = b""
        for _ in range(30):
            r = None
            w = None
            try:
                r, w = await asyncio.open_connection("127.0.0.1", local_port)
                codec_hdr = await asyncio.wait_for(r.readexactly(16), timeout=2.0)
                reader, writer = r, w
                break
            except (OSError, asyncio.IncompleteReadError, TimeoutError):
                if w is not None:
                    w.close()
                    with suppress(Exception):
                        await w.wait_closed()
                await asyncio.sleep(0.1)

        if reader is None or writer is None:
            raise TimeoutError(f"scrcpy-server did not open socket on port {local_port}")

        codec_raw, _extra_flags, width, height = struct.unpack(">4sIII", codec_hdr)
        codec_name = codec_raw.decode("ascii", errors="ignore")
        yield (
            "text",
            json.dumps(
                {
                    "type": "meta",
                    "mode": mode,
                    "codec": codec_name,
                    "width": width,
                    "height": height,
                }
            ),
        )

        if mode == "h264":
            while True:
                meta = await reader.readexactly(12)
                pts_flags, pkt_size = struct.unpack(">QI", meta)
                nal = await reader.readexactly(pkt_size)
                yield ("bytes", pack_h264_ws_frame(pts_flags, nal))
        else:
            ffmpeg_bin = find_ffmpeg_bin()
            if ffmpeg_bin is None:
                raise FileNotFoundError("ffmpeg binary not found for MJPEG fallback")
            ffmpeg_proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-probesize",
                "32",
                "-analyzeduration",
                "0",
                "-fpsprobesize",
                "0",
                "-f",
                "h264",
                "-i",
                "pipe:0",
                "-threads",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-strict",
                "unofficial",
                "-q:v",
                "5",
                "-flush_packets",
                "1",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async def _feed_h264() -> None:
                assert ffmpeg_proc is not None and ffmpeg_proc.stdin is not None
                assert reader is not None
                primed_idr = False
                try:
                    while True:
                        meta = await reader.readexactly(12)
                        pts_flags, pkt_size = struct.unpack(">QI", meta)
                        nal = await reader.readexactly(pkt_size)
                        ffmpeg_proc.stdin.write(nal)
                        is_cfg = bool(pts_flags & _FLAG_CONFIG) or _starts_with_sps(nal)
                        if not is_cfg:
                            # Flush H.264 parser immediately on static screens using an AUD NAL
                            ffmpeg_proc.stdin.write(b"\x00\x00\x00\x01\x09\xf0")
                            if not primed_idr:
                                # Prime ffmpeg's initial probe so static screens emit frame 1
                                ffmpeg_proc.stdin.write(nal + b"\x00\x00\x00\x01\x09\xf0")
                                primed_idr = True
                        await ffmpeg_proc.stdin.drain()
                except (asyncio.IncompleteReadError, BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    with suppress(Exception):
                        ffmpeg_proc.stdin.close()

            feeder_task = asyncio.create_task(_feed_h264())
            assert ffmpeg_proc.stdout is not None
            jpeg_buf = bytearray()
            while True:
                chunk = await ffmpeg_proc.stdout.read(65536)
                if not chunk:
                    break
                jpeg_buf.extend(chunk)
                for frame in extract_jpegs_from_buffer(jpeg_buf):
                    yield ("bytes", frame)
    finally:
        if feeder_task and not feeder_task.done():
            feeder_task.cancel()
        if ffmpeg_proc is not None:
            with suppress(ProcessLookupError):
                ffmpeg_proc.terminate()
        if writer is not None:
            writer.close()
        with suppress(ProcessLookupError):
            server_proc.terminate()
        with suppress(Exception):
            await asyncio.to_thread(
                subprocess.run,
                [adb_bin, "-s", clean_serial, "forward", "--remove", f"tcp:{local_port}"],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
            )
        if feeder_task and not feeder_task.done():
            with suppress(Exception):
                await feeder_task
        if ffmpeg_proc is not None:
            try:
                await asyncio.wait_for(ffmpeg_proc.wait(), timeout=0.5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    ffmpeg_proc.kill()
                with suppress(Exception):
                    await ffmpeg_proc.wait()
        try:
            await asyncio.wait_for(server_proc.wait(), timeout=0.5)
        except TimeoutError:
            with suppress(ProcessLookupError):
                server_proc.kill()
            with suppress(Exception):
                await server_proc.wait()


async def stream_device_frames(
    driver: Any,
    serial: str,
    *,
    mode: Literal["h264", "mjpeg"] = "h264",
    max_size: int = 720,
    max_fps: int = 30,
) -> AsyncIterator[tuple[Literal["text", "bytes"], str | bytes]]:
    """Yield live video stream frames (text metadata + binary video chunks) for `serial`."""
    clean_serial = validate_serial(serial)
    if isinstance(driver, MockFleetDriver):
        async for item in _stream_mock_frames(driver, clean_serial, mode):
            yield item
        return

    adb_bin = getattr(driver, "adb_bin", None) or resolve_adb_bin("adb")
    async for item in _stream_android_scrcpy(
        adb_bin, clean_serial, mode=mode, max_size=max_size, max_fps=max_fps
    ):
        yield item
