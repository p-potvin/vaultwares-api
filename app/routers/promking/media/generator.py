"""
Prom-King OnlyFans Media Generator.
Invokes ffmpeg and ffprobe via asyncio subprocess to generate animated previews,
tiled sprite sheets, and WebVTT scrubbing tracks from source MP4 streams.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import tempfile
from pathlib import Path

from .storage import get_video_media_dir, get_media_url

logger = logging.getLogger("promking.media.generator")

FFMPEG_HEADERS = "Referer: https://notfans.com/\r\nUser-Agent: Mozilla/5.0\r\n"


async def _communicate(proc: asyncio.subprocess.Process, timeout: float) -> tuple[bytes, bytes]:
    """`proc.communicate()` with a deadline that also kills the process.

    `asyncio.wait_for` alone only stops waiting: the encoder would keep running (and writing its
    output file) after a timeout or a cancelled request.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        raise


def _format_vtt_time(seconds: float) -> str:
    """Formats seconds into WebVTT timestamp format: HH:MM:SS.mmm."""
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int(round((seconds - int(seconds)) * 1000))
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{millis:03d}"


async def probe_video_duration(video_url: str) -> float | None:
    """Probes the remote video using ffprobe to obtain duration in seconds."""
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-headers", FFMPEG_HEADERS,
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_url,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(proc, 30.0)
        if proc.returncode == 0:
            text = stdout.decode().strip()
            val = float(text)
            if val > 0:
                return val
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", video_url, exc)
    return None


async def has_audio_stream(video_url: str) -> bool:
    """Probes whether the video contains an audio stream."""
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-headers", FFMPEG_HEADERS,
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_url,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await _communicate(proc, 15.0)
        return proc.returncode == 0 and "audio" in stdout.decode().lower()
    except Exception:
        return False


def compute_staggered_capture_offsets(
    duration: float | None,
    captures_count: int = 7,
    capture_duration: float = 1.5,
    default_start_offset: float = 15.0,
) -> list[float]:
    """Calculates staggered start offsets evenly distributed throughout a video."""
    total_time = captures_count * capture_duration
    if not duration or duration <= 0:
        base = max(0.0, default_start_offset)
        return [round(base + i * capture_duration, 2) for i in range(captures_count)]
    if duration <= (total_time + 2):
        # Short video: spread the starts over what exists (captures may overlap) instead of
        # starting past the end.
        last = max(0.0, duration - capture_duration)
        step = last / (captures_count - 1) if captures_count > 1 else 0.0
        return [round(i * step, 2) for i in range(captures_count)]

    start_margin = max(3.0, min(20.0, duration * 0.05))
    end_margin = max(3.0, min(20.0, duration * 0.05))
    usable = duration - start_margin - end_margin - capture_duration

    if usable > 0:
        step = usable / (captures_count - 1)
        return [round(start_margin + i * step, 2) for i in range(captures_count)]

    step = max(0.0, (duration - capture_duration) / (captures_count - 1))
    return [round(i * step, 2) for i in range(captures_count)]


async def generate_animated_preview(
    video_id: int,
    video_url: str,
    duration: float,
    captures_count: int = 7,
    capture_duration: float = 1.5,
    volume: float = 0.5,
    clip_seconds: float | None = None,
) -> str | None:
    """
    Generates a 7-capture staggered highlight preview MP4 clip (1.5s each, 10.5s total)
    spliced together with audio volume reduced to ~0.5.
    Returns the public API URL (/api/promking/media/onlyfans/{video_id}/preview.mp4).
    """
    try:
        v_dir = get_video_media_dir(video_id)
        preview_file = (v_dir / "preview.mp4").resolve()
        splice_tmp = (v_dir / "preview.splice.tmp.mp4").resolve()
        single_tmp = (v_dir / "preview.single.tmp.mp4").resolve()
        if not preview_file.is_relative_to(v_dir) or not splice_tmp.is_relative_to(v_dir) or not single_tmp.is_relative_to(v_dir):
            return None
    except ValueError:
        return None

    if preview_file.exists() and preview_file.is_file() and preview_file.stat().st_size > 1000:
        return get_media_url(video_id, "preview.mp4")

    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    audio_available = await has_audio_stream(video_url)
    offsets = compute_staggered_capture_offsets(duration, captures_count, capture_duration)
    # Each attempt writes its own file; preview.mp4 only ever appears complete (os.replace).

    def publish(tmp: Path) -> bool:
        if tmp.exists() and tmp.stat().st_size > 1000:
            os.replace(tmp, preview_file)
            return True
        tmp.unlink(missing_ok=True)
        return False

    def build_splice_cmd(offs: list[float]) -> list[str]:
        cmd = [ffmpeg_bin, "-y"]
        filter_parts: list[str] = []
        concat_str = ""
        for i, off in enumerate(offs):
            cmd.extend([
                "-headers", FFMPEG_HEADERS,
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
                "-ss", f"{off:.2f}",
                "-t", f"{capture_duration:.2f}",
                "-i", video_url,
            ])
            filter_parts.append(
                f"[{i}:v]scale=320:-2,setsar=1,fps=30,trim=duration={capture_duration:.2f},setpts=PTS-STARTPTS[v{i}]"
            )
            if audio_available:
                filter_parts.append(
                    f"[{i}:a]atrim=duration={capture_duration:.2f},asetpts=PTS-STARTPTS,volume={volume},aformat=sample_rates=44100:channel_layouts=stereo[a{i}]"
                )
                concat_str += f"[v{i}][a{i}]"
            else:
                concat_str += f"[v{i}]"
        a_count = 1 if audio_available else 0
        filter_parts.append(f"{concat_str}concat=n={len(offs)}:v=1:a={a_count}[outv]{'[outa]' if audio_available else ''}")
        cmd.extend(["-filter_complex", "; ".join(filter_parts), "-map", "[outv]"])
        if audio_available:
            cmd.extend(["-map", "[outa]", "-c:a", "aac", "-b:a", "64k"])
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "28",
            "-movflags", "+faststart",
            str(splice_tmp),
        ])
        return cmd

    # Two spliced attempts before the single-clip fallback (I-04): the usual
    # failures are a slow CDN (timeout) and a cut past the real end when the
    # stored duration is too long, so the retry gets more time and stays in the
    # first 85% of the video.
    attempts = [(offsets, 90.0)]
    if duration and duration > captures_count * capture_duration * 2:
        attempts.append((compute_staggered_capture_offsets(duration * 0.85, captures_count, capture_duration), 150.0))
    for attempt_no, (offs, timeout_s) in enumerate(attempts, start=1):
        try:
            proc = await asyncio.create_subprocess_exec(
                *build_splice_cmd(offs),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await _communicate(proc, timeout_s)
            if proc.returncode == 0 and publish(splice_tmp):
                logger.info("Generated spliced preview.mp4 for video %s (%s bytes, attempt %d)", video_id, preview_file.stat().st_size, attempt_no)
                return get_media_url(video_id, "preview.mp4")
            logger.warning(
                "ffmpeg multi-clip preview attempt %d failed for video %s (code %s): %s",
                attempt_no,
                video_id,
                proc.returncode,
                stderr.decode(errors="replace")[-300:],
            )
        except Exception as exc:
            logger.warning("Exception during multi-clip preview attempt %d for video %s: %s", attempt_no, video_id, exc)
        splice_tmp.unlink(missing_ok=True)
    logger.warning("Multi-clip preview failed for video %s, attempting single-clip fallback", video_id)
    splice_tmp.unlink(missing_ok=True)

    # Fallback to single continuous clip with volume reduction
    try:
        total_len = clip_seconds if clip_seconds is not None else (captures_count * capture_duration)
        if duration > 20:
            start_time = max(5.0, duration * 0.1)
        else:
            # Short (or unknown-length) video: start early enough to get a whole clip when possible.
            start_time = min(5.0, max(0.0, (duration or 0) - total_len))
        fallback_cmd = [
            ffmpeg_bin,
            "-y",
            "-headers", FFMPEG_HEADERS,
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-ss", f"{start_time:.2f}",
            "-t", f"{total_len:.2f}",
            "-i", video_url,
            "-vf", "scale=320:-2",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "28",
        ]
        if audio_available:
            fallback_cmd.extend(["-af", f"volume={volume}", "-c:a", "aac", "-b:a", "64k"])
        else:
            fallback_cmd.append("-an")
        fallback_cmd.extend(["-movflags", "+faststart", str(single_tmp)])

        proc = await asyncio.create_subprocess_exec(
            *fallback_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(proc, 60.0)
        if proc.returncode == 0 and publish(single_tmp):
            logger.info("Generated fallback preview.mp4 for video %s (%s bytes)", video_id, preview_file.stat().st_size)
            return get_media_url(video_id, "preview.mp4")
    except Exception as exc:
        logger.error("Exception generating fallback preview for video %s: %s", video_id, exc)
    single_tmp.unlink(missing_ok=True)

    return None


_SPRITE_SEEK_CONCURRENCY = 6


async def _extract_sprite_tile(
    ffmpeg_bin: str,
    video_url: str,
    seek_seconds: float,
    out_path: Path,
    tile_width: int,
    tile_height: int,
    sem: asyncio.Semaphore,
) -> bool:
    """Extracts one padded sprite tile frame via an HTTP range seek."""
    vf_tile = (
        f"scale={tile_width}:{tile_height}:force_original_aspect_ratio=decrease,"
        f"pad={tile_width}:{tile_height}:(ow-iw)/2:(oh-ih)/2:black"
    )
    cmd = [ffmpeg_bin, "-y", "-v", "error", "-threads", "1"]
    if video_url.startswith(("http://", "https://")):
        cmd.extend(["-headers", FFMPEG_HEADERS])
    cmd.extend([
        "-ss", f"{seek_seconds:.2f}",
        "-noaccurate_seek",
        "-i", video_url,
        "-an",
        "-frames:v", "1",
        "-vf", vf_tile,
        str(out_path),
    ])

    async with sem:
        for attempt in range(2):
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await _communicate(proc, 25.0)
                if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                    return True
            except asyncio.TimeoutError:
                logger.debug("Sprite tile seek timed out at %.2fs", seek_seconds)
            except Exception as exc:
                logger.debug("Sprite tile seek failed at %.2fs: %s", seek_seconds, exc)
            out_path.unlink(missing_ok=True)
            if attempt == 0:
                await asyncio.sleep(0.25)
    return False


async def _stitch_sprite_tiles(
    ffmpeg_bin: str,
    frame_paths: list[Path],
    sprite_file: Path,
    tiles_per_row: int,
    rows: int,
) -> bool:
    """Stitches extracted tile frames into a single JPEG sprite sheet atomically."""
    n = len(frame_paths)
    if n == 0:
        return False
    inputs: list[str] = []
    for fp in frame_paths:
        inputs.extend(["-i", str(fp)])
    concat_refs = "".join(f"[{i}:v]" for i in range(n))
    tmp_sprite = sprite_file.with_name(f"{sprite_file.stem}.tmp{sprite_file.suffix}")
    cmd = [
        ffmpeg_bin,
        "-y",
        "-v", "error",
        *inputs,
        "-filter_complex", f"{concat_refs}concat=n={n}:v=1:a=0,tile={tiles_per_row}x{rows}",
        "-frames:v", "1",
        "-update", "1",
        "-q:v", "3",
        str(tmp_sprite),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(proc, 30.0)
        if proc.returncode == 0 and tmp_sprite.exists() and tmp_sprite.stat().st_size > 1000:
            tmp_sprite.replace(sprite_file)
            return True
        logger.warning(
            "ffmpeg sprite stitch failed for %s (code %s): %s",
            sprite_file.parent.name,
            proc.returncode,
            stderr.decode(errors="replace")[-300:],
        )
    except Exception as exc:
        logger.warning("Exception stitching sprite for %s: %s", sprite_file.parent.name, exc)
    tmp_sprite.unlink(missing_ok=True)
    return False


async def _generate_sprite_via_seeks(
    ffmpeg_bin: str,
    video_id: int,
    video_url: str,
    duration: float,
    interval: float,
    tile_count: int,
    tiles_per_row: int,
    rows: int,
    tile_width: int,
    tile_height: int,
    sprite_file: Path,
) -> bool:
    """Generates a sprite sheet via pooled per-timestamp HTTP range seeks."""
    max_seek = max(0.0, duration - 1.0)
    seeks = [min(max_seek, i * interval) for i in range(tile_count)]
    sem = asyncio.Semaphore(_SPRITE_SEEK_CONCURRENCY)

    with tempfile.TemporaryDirectory(prefix=f"pk_sprite_{video_id}_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        frame_paths = [tmp_root / f"tile_{i:03d}.bmp" for i in range(tile_count)]
        results = await asyncio.gather(
            *(
                _extract_sprite_tile(
                    ffmpeg_bin, video_url, ts, frame_paths[i], tile_width, tile_height, sem
                )
                for i, ts in enumerate(seeks)
            )
        )
        if not all(results):
            logger.warning(
                "Seek-based sprite extraction got %s/%s tiles for video %s; falling back to single-pass",
                sum(results),
                tile_count,
                video_id,
            )
            return False
        if await _stitch_sprite_tiles(ffmpeg_bin, frame_paths, sprite_file, tiles_per_row, rows):
            logger.info(
                "Generated sprite.jpg via seeks for video %s (%s bytes)",
                video_id,
                sprite_file.stat().st_size,
            )
            return True
    return False


async def _generate_sprite_single_pass(
    ffmpeg_bin: str,
    video_id: int,
    video_url: str,
    duration: float,
    interval: float,
    tiles_per_row: int,
    rows: int,
    tile_width: int,
    tile_height: int,
    sprite_file: Path,
) -> bool:
    """Single sequential pass fallback for short clips, local files, or seek failures."""
    vf_filter = (
        f"fps=1/{interval:.4f},"
        f"scale={tile_width}:{tile_height}:force_original_aspect_ratio=decrease,"
        f"pad={tile_width}:{tile_height}:(ow-iw)/2:(oh-ih)/2:black,"
        f"tile={tiles_per_row}x{rows}"
    )
    tmp_sprite = sprite_file.with_name(f"{sprite_file.stem}.tmp{sprite_file.suffix}")
    cmd = [
        ffmpeg_bin,
        "-y",
        "-threads", "2",
        "-headers", FFMPEG_HEADERS,
        "-ss", "00:00:00",
        "-skip_frame", "nokey",
        "-i", video_url,
        "-vf", vf_filter,
        "-frames:v", "1",
        "-update", "1",
        "-q:v", "3",
        str(tmp_sprite),
    ]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(proc, max(120.0, duration * 0.15))
        if proc.returncode == 0 and tmp_sprite.exists() and tmp_sprite.stat().st_size > 1000:
            tmp_sprite.replace(sprite_file)
            logger.info("Generated sprite.jpg for video %s (%s bytes)", video_id, sprite_file.stat().st_size)
            return True
        logger.warning(
            "ffmpeg sprite generation failed for video %s (code %s): %s",
            video_id,
            proc.returncode,
            stderr.decode(errors="replace")[-300:],
        )
    except asyncio.TimeoutError:
        logger.warning("ffmpeg sprite generation timed out for video %s", video_id)
    except Exception as exc:
        logger.error("Exception generating sprite for video %s: %s", video_id, exc)
    tmp_sprite.unlink(missing_ok=True)
    return False


async def generate_sprite_sheet(
    video_id: int,
    video_url: str,
    duration: float,
    tile_count: int = 30,
    tiles_per_row: int = 6,
    tile_width: int = 160,
    tile_height: int = 90,
) -> tuple[str | None, str | None, dict]:
    """
    Extracts equidistant frames across the video and tiles them into a single sprite sheet image.
    Uses pooled per-timestamp HTTP range seeks on remote streams when duration >= tile_count,
    with single-pass sequential extraction as fallback.
    Also produces a WebVTT file with frame time cues for timeline scrubbing.
    Returns: (sprite_url, sprite_vtt_url, metadata_dict).
    """
    meta = {
        "tile_width": tile_width,
        "tile_height": tile_height,
        "tile_count": tile_count,
        "tiles_per_row": tiles_per_row,
        "interval_seconds": 0.0,
    }

    try:
        v_dir = get_video_media_dir(video_id)
        sprite_file = (v_dir / "sprite.jpg").resolve()
        vtt_file = (v_dir / "sprite.vtt").resolve()
        if not sprite_file.is_relative_to(v_dir) or not vtt_file.is_relative_to(v_dir):
            return None, None, meta
    except ValueError:
        return None, None, meta

    if duration <= 0:
        duration = 180.0

    interval = max(1.0, duration / float(tile_count))
    meta["interval_seconds"] = round(interval, 2)
    rows = math.ceil(tile_count / tiles_per_row)

    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    sprite_created = False
    if sprite_file.exists() and sprite_file.stat().st_size > 1000:
        sprite_created = True
    else:
        is_remote = video_url.startswith(("http://", "https://"))
        if is_remote and tile_count > 1 and duration >= float(tile_count):
            sprite_created = await _generate_sprite_via_seeks(
                ffmpeg_bin,
                video_id,
                video_url,
                duration,
                interval,
                tile_count,
                tiles_per_row,
                rows,
                tile_width,
                tile_height,
                sprite_file,
            )
        if not sprite_created:
            sprite_created = await _generate_sprite_single_pass(
                ffmpeg_bin,
                video_id,
                video_url,
                duration,
                interval,
                tiles_per_row,
                rows,
                tile_width,
                tile_height,
                sprite_file,
            )

    sprite_url = get_media_url(video_id, "sprite.jpg") if sprite_created else None

    # Generate WebVTT
    vtt_url = None
    if sprite_created:
        vtt_lines = ["WEBVTT\n"]
        for i in range(tile_count):
            start = i * interval
            end = min(duration, (i + 1) * interval)
            col = i % tiles_per_row
            row = i // tiles_per_row
            x = col * tile_width
            y = row * tile_height

            start_str = _format_vtt_time(start)
            end_str = _format_vtt_time(end)
            cue = f"{start_str} --> {end_str}\nsprite.jpg#xywh={x},{y},{tile_width},{tile_height}\n"
            vtt_lines.append(cue)

        vtt_file.write_text("\n".join(vtt_lines), encoding="utf-8")
        vtt_url = get_media_url(video_id, "sprite.vtt")

    return sprite_url, vtt_url, meta
