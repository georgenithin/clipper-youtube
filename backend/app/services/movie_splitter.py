"""Movie / Series sequential splitter with external SSD storage support."""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from app.config import sanitize_filename
from app.services.checks import detect_video_encoder, find_executable
from app.services.ingest import IngestError, _map_ytdlp_error, _probe_video, extract_video_id
from app.services.metadata import save_metadata_files
from app.services.render import RenderError, _build_video_filter, _encoder_args, _load_pil_font, _run_ffmpeg

logger = logging.getLogger(__name__)

ProgressFn = Optional[Callable[[str, float, str], None]]

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm"}


@dataclass
class SplitPartResult:
    part_number: int
    total_parts: int
    start_sec: float
    end_sec: float
    clip_dir: Path
    metadata: dict[str, Any]


@dataclass
class MovieSplitResult:
    title: str
    duration: float
    output_base_dir: Path
    parts: list[SplitPartResult]


def list_external_volumes() -> list[dict[str, Any]]:
    """Detect mounted external drives under /Volumes (macOS) or /mnt|/media (Linux)."""
    volumes: list[dict[str, Any]] = []
    roots = [Path("/Volumes")] if Path("/Volumes").exists() else [Path("/mnt"), Path("/media")]

    for root in roots:
        if not root.exists():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except PermissionError:
            continue
        for p in entries:
            if p.is_symlink() or p.name.startswith(".") or p.name == "Macintosh HD":
                continue
            if not p.is_dir():
                continue
            try:
                usage = shutil.disk_usage(p)
                writable = os.access(p, os.W_OK)
                volumes.append(
                    {
                        "name": p.name,
                        "path": str(p),
                        "total_bytes": usage.total,
                        "free_bytes": usage.free,
                        "writable": writable,
                    }
                )
            except OSError:
                continue
    return volumes


def clean_local_path(raw: str) -> Path:
    """Strip surrounding quotes and shell-escaped spaces from pasted macOS/Windows paths."""
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    # Unescape macOS Terminal drag-and-drop backslashes (e.g. "\ ", "\[", "\(", "\)")
    if "\\" in s and not Path(s).exists():
        import re

        unescaped = re.sub(r"\\([ \[\]()'\"&;])", r"\1", s)
        if Path(unescaped).exists():
            s = unescaped
    return Path(s).expanduser().resolve()


def list_videos_in_path(dir_path: str, limit: int = 300) -> list[dict[str, Any]]:
    """List video files on an external drive (root + 2 levels deep) for quick picking."""
    base = Path(dir_path)
    if not base.exists() or not base.is_dir():
        return []

    found: list[dict[str, Any]] = []
    skip_dirs = {"ClipForge", "$RECYCLE.BIN", "System Volume Information", ".Spotlight-V100", ".Trashes"}

    def _walk(cur: Path, depth: int) -> None:
        if depth > 2 or len(found) >= limit:
            return
        try:
            items = sorted(cur.iterdir(), key=lambda x: x.name.lower())
        except PermissionError:
            return
        for item in items:
            if len(found) >= limit:
                return
            if item.name.startswith("."):
                continue
            if item.is_dir():
                if item.name not in skip_dirs:
                    _walk(item, depth + 1)
            elif item.is_file() and item.suffix.lower() in VIDEO_EXTS:
                try:
                    sz = item.stat().st_size
                    if sz < 1024 * 1024:  # ignore tiny files < 1 MB
                        continue
                    found.append(
                        {
                            "name": item.name,
                            "path": str(item),
                            "relative_path": str(item.relative_to(base)),
                            "size_bytes": sz,
                        }
                    )
                except OSError:
                    continue

    _walk(base, 0)
    return found


def _probe_duration(ffprobe: str, video_path: Path) -> float:
    res = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(video_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def _create_part_badge_png(text: str, out_path: Path, width: int = 1080) -> Path:
    """Create a clean semi-transparent pill badge PNG ('PART 1 / 120') for top safe area."""
    from PIL import Image, ImageDraw  # type: ignore

    height = 140
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _load_pil_font(44, bold=True)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x, pad_y = 34, 16
    box_w = tw + pad_x * 2
    box_h = th + pad_y * 2
    x0 = (width - box_w) // 2
    y0 = (height - box_h) // 2
    draw.rounded_rectangle(
        [x0, y0, x0 + box_w, y0 + box_h],
        radius=24,
        fill=(10, 12, 20, 195),
        outline=(255, 229, 0, 230),
        width=3,
    )
    draw.text((x0 + pad_x, y0 + pad_y - 4), text, font=font, fill=(255, 255, 255, 255))
    img.save(out_path)
    return out_path


def _part_metadata(title: str, part_num: int, total_parts: int) -> dict[str, Any]:
    clean_title = title.strip() or "Movie"
    tag_word = sanitize_filename(clean_title, max_len=24).replace("_", "").lower() or "movie"
    part_label = f"Part {part_num}/{total_parts}"
    yt_title = f"{clean_title[:75]} | {part_label}"[:100]
    next_hint = f"Watch Part {part_num + 1} next!" if part_num < total_parts else "Final part of the series!"
    yt_tags = ["#Shorts", f"#{tag_word}", f"#part{part_num}", "#movieclips"]
    ig_tags = [f"#{tag_word}", f"#part{part_num}", "#reels", "#moviescenes", "#shortseries"]

    return {
        "youtube_shorts": {
            "title": yt_title,
            "description": f"{clean_title} — {part_label}.\n{next_hint}\n\n{' '.join(yt_tags)}",
            "hashtags": yt_tags,
        },
        "instagram_reels": {
            "caption": f"{clean_title} — {part_label}\n\n{next_hint} Follow so you don't miss the next part!",
            "hashtags": ig_tags,
        },
        "tiktok": {
            "caption": f"{clean_title} {part_label} {' '.join(ig_tags[:4])}",
        },
        "on_screen_hook": f"PART {part_num}",
        "alternative_titles": [
            f"{clean_title[:70]} — Part {part_num}"[:100],
            f"Part {part_num} of {total_parts}: {clean_title[:68]}"[:100],
            yt_title,
        ],
    }


def _download_youtube_to_ssd(url: str, target_dir: Path, quality: str, progress: ProgressFn) -> tuple[Path, str]:
    yt_dlp = find_executable("yt-dlp")
    if not yt_dlp:
        raise IngestError("yt-dlp not found on PATH.")
    video_id = extract_video_id(url)
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    max_h = 720 if str(quality).startswith("720") else 1080
    target_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = target_dir / f"{video_id}_{max_h}p.mp4"

    from app.config import get_yt_dlp_cookie_candidates

    js_args = ["--js-runtimes", "node"] if find_executable("node") else []
    cookies = get_yt_dlp_cookie_candidates()

    title = f"YouTube {video_id}"
    if progress:
        progress("downloading", 2.0, "Fetching YouTube metadata...")
    for c_args in cookies:
        r = subprocess.run(
            [yt_dlp, *js_args, *c_args, "--dump-single-json", "--no-playlist", "--no-warnings", canonical_url],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if r.returncode == 0:
            try:
                title = str(json.loads(r.stdout).get("title") or title)
            except Exception:
                pass
            break

    if not out_mp4.exists():
        if progress:
            progress("downloading", 5.0, f"Downloading full video ({max_h}p) directly to SSD...")
        fmt = (
            f"bestvideo[height<={max_h}][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_h}]+bestaudio/best[height<={max_h}]"
        )
        tmp_tmpl = str(target_dir / f"tmp_{video_id}.%(ext)s")
        last_err = ""
        ok = False
        for c_args in cookies:
            r = subprocess.run(
                [yt_dlp, *js_args, *c_args, "--no-playlist", "--no-warnings", "-f", fmt, "--merge-output-format", "mp4", "-o", tmp_tmpl, canonical_url],
                capture_output=True,
                text=True,
                timeout=7200,
            )
            if r.returncode == 0:
                ok = True
                break
            last_err = r.stderr or r.stdout
        if not ok:
            raise IngestError(_map_ytdlp_error(last_err))
        found = sorted(target_dir.glob(f"tmp_{video_id}*.mp4")) or sorted(target_dir.glob(f"tmp_{video_id}.*"))
        if not found:
            raise IngestError("Download finished but output file was not found on SSD.")
        found[0].rename(out_mp4)
        for extra in target_dir.glob(f"tmp_{video_id}*"):
            extra.unlink(missing_ok=True)

    return out_mp4, title


def run_movie_split(
    job_id: str,
    source_type: str,
    source: str,
    output_root: str,
    part_duration_sec: float = 120.0,
    output_format: str = "9:16",
    crop_mode: str = "blur_fit",
    title: str = "",
    add_part_badge: bool = True,
    quality: str = "720p",
    progress: ProgressFn = None,
) -> MovieSplitResult:
    """Split a long video/movie into equal sequential parts saved directly to the chosen SSD."""
    ffmpeg = find_executable("ffmpeg")
    ffprobe = find_executable("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RenderError("ffmpeg/ffprobe not found on PATH.")

    root_path = Path(output_root).expanduser().resolve()
    if not root_path.exists():
        raise RenderError(f"Selected SSD / output path does not exist: {root_path}")
    if not os.access(root_path, os.W_OK):
        raise RenderError(f"Output path is not writable: {root_path}")

    part_len = max(30.0, min(180.0, float(part_duration_sec)))

    if source_type == "youtube":
        src_path, yt_title = _download_youtube_to_ssd(
            source,
            root_path / "ClipForge" / "_downloads",
            quality=quality,
            progress=progress,
        )
        movie_title = title.strip() or yt_title
    else:
        src_path = clean_local_path(source)
        if not src_path.exists() or not src_path.is_file():
            raise RenderError(f"Source movie file not found: {src_path}")
        movie_title = title.strip() or src_path.stem

    if progress:
        progress("analyzing", 10.0, f"Probing '{movie_title}'...")

    duration = _probe_duration(ffprobe, src_path)
    if duration <= 0:
        raise RenderError("Could not read duration from source movie file.")
    src_w, src_h, _ = _probe_video(ffprobe, src_path)

    # Build sequential [start, end] slices; merge a tiny trailing remainder (<20s) into last part
    segments: list[tuple[float, float]] = []
    t = 0.0
    while t < duration:
        end = min(duration, t + part_len)
        if segments and (end - t) < 20.0:
            prev_s, _ = segments[-1]
            segments[-1] = (prev_s, end)
            break
        segments.append((round(t, 3), round(end, 3)))
        t = end

    total_parts = len(segments)
    if total_parts == 0:
        raise RenderError("No segments could be calculated for this video.")

    safe_movie = sanitize_filename(movie_title, max_len=48)
    out_base = root_path / "ClipForge" / f"{safe_movie}_{job_id[-6:]}"
    meta_dir = out_base / "_meta"
    out_base.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    encoder = detect_video_encoder(ffmpeg)
    badge_w = 1920 if output_format == "16:9" else 1080
    pad_width = max(2, len(str(total_parts)))
    # Use 3 parallel workers on Apple Silicon (VideoToolbox) or 2 on CPU-only machines
    max_workers = 3 if encoder == "h264_videotoolbox" else min(2, max(1, (os.cpu_count() or 2) // 2))
    completed_count = 0
    progress_lock = threading.Lock()

    if progress:
        progress(
            "rendering",
            12.0,
            f"Splitting {total_parts} parts in parallel ({max_workers} workers) to {root_path.name}...",
        )

    with tempfile.TemporaryDirectory(prefix="cf_badge_") as badge_tmp:
        badge_dir = Path(badge_tmp)

        def _render_one_part(idx: int, start_sec: float, end_sec: float) -> SplitPartResult:
            nonlocal completed_count
            seg_dur = max(1.0, round(end_sec - start_sec, 3))
            part_stem = f"Part_{idx:0{pad_width}d}"
            mp4_name = f"{part_stem}.mp4"
            thumb_rel = f"_meta/{part_stem}_thumb.jpg"
            meta_json_rel = f"_meta/{part_stem}_metadata.json"
            meta_txt_rel = f"_meta/{part_stem}_metadata.txt"

            mp4_path = out_base / mp4_name
            thumb_path = out_base / thumb_rel
            tmp_mp4 = out_base / f".{part_stem}.tmp.mp4"

            vfilter, is_complex = _build_video_filter(
                output_format=output_format,
                crop_mode=crop_mode,
                src_w=src_w,
                src_h=src_h,
                face_x_ratio=None,
                ass_path=None,
            )

            badge_path: Optional[Path] = None
            if add_part_badge:
                badge_path = _create_part_badge_png(
                    f"PART {idx} / {total_parts}",
                    badge_dir / f"b_{idx}.png",
                    width=badge_w,
                )

            def _build_cmd(enc: str) -> list[str]:
                cmd = [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                ]
                if enc == "h264_videotoolbox":
                    cmd += ["-hwaccel", "videotoolbox"]
                cmd += [
                    "-ss",
                    f"{start_sec:.3f}",
                    "-t",
                    f"{seg_dur:.3f}",
                    "-i",
                    str(src_path),
                ]
                if badge_path is not None:
                    cmd += ["-i", str(badge_path)]
                    if is_complex:
                        fc = f"{vfilter};[vout][1:v]overlay=0:160[vfinal]"
                    else:
                        fc = f"[0:v]{vfilter}[vbase];[vbase][1:v]overlay=0:160[vfinal]"
                    cmd += ["-filter_complex", fc, "-map", "[vfinal]", "-map", "0:a?"]
                elif is_complex:
                    cmd += ["-filter_complex", vfilter, "-map", "[vout]", "-map", "0:a?"]
                else:
                    cmd += ["-vf", vfilter]

                cmd += _encoder_args(enc)
                cmd += [
                    "-t",
                    f"{seg_dur:.3f}",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-ar",
                    "48000",
                    "-movflags",
                    "+faststart",
                    str(tmp_mp4),
                ]
                return cmd

            try:
                _run_ffmpeg(_build_cmd(encoder), f"split part {idx} ({encoder})")
            except RenderError:
                if encoder != "libx264":
                    _run_ffmpeg(_build_cmd("libx264"), f"split part {idx} (libx264)")
                else:
                    raise
            tmp_mp4.rename(mp4_path)

            # Fast single-frame thumbnail at 2s into the part
            tmp_thumb = meta_dir / f".{part_stem}_thumb.tmp.jpg"
            try:
                _run_ffmpeg(
                    [
                        ffmpeg,
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-ss",
                        "2.0",
                        "-i",
                        str(mp4_path),
                        "-frames:v",
                        "1",
                        "-q:v",
                        "3",
                        str(tmp_thumb),
                    ],
                    f"thumb part {idx}",
                )
                tmp_thumb.rename(thumb_path)
            except Exception:
                tmp_thumb.unlink(missing_ok=True)

            meta = _part_metadata(movie_title, idx, total_parts)
            meta["_files"] = {
                "mp4": mp4_name,
                "mp4_nocaptions": mp4_name,
                "thumb": thumb_rel,
                "meta": meta_txt_rel,
            }
            from app.services.metadata import format_metadata_txt

            (out_base / meta_json_rel).write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
            (out_base / meta_txt_rel).write_text(format_metadata_txt(meta), encoding="utf-8")

            with progress_lock:
                completed_count += 1
                pct = 12.0 + (completed_count / total_parts) * 86.0
                if progress:
                    progress(
                        "rendering",
                        round(pct, 1),
                        f"Completed {completed_count}/{total_parts} parts ({max_workers}× parallel) -> {root_path.name}",
                    )

            return SplitPartResult(
                part_number=idx,
                total_parts=total_parts,
                start_sec=start_sec,
                end_sec=end_sec,
                clip_dir=out_base,
                metadata=meta,
            )

        results_map: dict[int, SplitPartResult] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(_render_one_part, idx, s, e): idx
                for idx, (s, e) in enumerate(segments, start=1)
            }
            for fut in as_completed(futures):
                part_res = fut.result()
                results_map[part_res.part_number] = part_res

        parts = [results_map[i] for i in range(1, total_parts + 1)]

    if progress:
        progress("completed", 100.0, f"Saved {total_parts} parts directly to {out_base}")

    return MovieSplitResult(
        title=movie_title,
        duration=duration,
        output_base_dir=out_base,
        parts=parts,
    )
