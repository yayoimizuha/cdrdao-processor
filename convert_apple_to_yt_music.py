"""Convert out_apple_music (ALAC/M4A) to 192 kbps AAC/M4A for YouTube Music.

Run from the project root:
    uv run convert_apple_to_yt_music.py

The default is a full regeneration.  Pass --resume to retain already completed
destination files, or --workers N to override the logical-CPU worker count.
"""

from __future__ import annotations

import argparse
import copy
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from mutagen.mp4 import MP4


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_SOURCE = PROJECT_ROOT / "out_apple_music"
DEFAULT_DESTINATION = PROJECT_ROOT / "out_yt_music"


def convert_one(
    source: Path,
    source_root: Path,
    output_root: Path,
    resume: bool,
) -> tuple[str, str, int]:
    relative = source.relative_to(source_root)
    destination = output_root / relative
    temporary = destination.with_name(destination.stem + ".partial.m4a")
    destination.parent.mkdir(parents=True, exist_ok=True)

    if resume and destination.exists():
        return "skipped", str(relative), destination.stat().st_size

    temporary.unlink(missing_ok=True)
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-map",
        "0:a",
        "-map",
        "0:v?",
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-c:v",
        "copy",
        "-disposition:v",
        "attached_pic",
        "-movflags",
        "+faststart",
        str(temporary),
    ]

    try:
        result = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"ffmpeg exited {result.returncode}")

        # FFmpeg preserves standard MP4 tags, but drops some free-form and sort
        # atoms. Copying with Mutagen retains every original MP4 tag and cover.
        original = MP4(source)
        converted = MP4(temporary)
        if converted.tags is None:
            converted.add_tags()
        else:
            converted.tags.clear()
        if original.tags:
            for key, value in original.tags.items():
                converted.tags[key] = copy.deepcopy(value)
        converted.save()

        verified = MP4(temporary)
        if dict(original.tags or {}) != dict(verified.tags or {}):
            raise RuntimeError("MP4 tags differ after copy")
        if not verified.info or verified.info.codec != "mp4a.40.2":
            codec = getattr(verified.info, "codec", None)
            raise RuntimeError(f"unexpected output codec: {codec}")

        # Only expose the final name after encoding and verification succeeds.
        os.replace(temporary, destination)
        shutil.copystat(source, destination)
        return "converted", str(relative), destination.stat().st_size
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workers",
        type=int,
        default=os.cpu_count() or 1,
        help="parallel ffmpeg processes (default: logical CPU count)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="skip destination files that already exist",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.workers < 1:
        raise ValueError("--workers must be at least 1")
    source_root = DEFAULT_SOURCE.resolve()
    output_root = DEFAULT_DESTINATION.resolve()
    files = sorted(source_root.rglob("*.m4a"))
    if not files:
        raise RuntimeError(f"no .m4a files found under {source_root}")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg was not found on PATH")
    output_root.mkdir(parents=True, exist_ok=True)

    # Remove only abandoned temporary files created by this script.
    for partial in output_root.rglob("*.partial.m4a"):
        partial.unlink()

    started = time.monotonic()
    converted_count = 0
    skipped_count = 0
    output_bytes = 0
    failures: list[tuple[str, str]] = []

    print(
        f"START total={len(files)} workers={args.workers} resume={args.resume}",
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(
                convert_one,
                path,
                source_root,
                output_root,
                args.resume,
            ): path
            for path in files
        }
        for completed_count, future in enumerate(as_completed(futures), 1):
            path = futures[future]
            try:
                state, _, size = future.result()
                output_bytes += size
                if state == "converted":
                    converted_count += 1
                else:
                    skipped_count += 1
            except Exception as exc:
                failures.append((str(path.relative_to(source_root)), str(exc)))
                print(f"ERROR {path.relative_to(source_root)}: {exc}", flush=True)
            if completed_count % 25 == 0 or completed_count == len(files):
                elapsed = time.monotonic() - started
                rate = completed_count / elapsed if elapsed else 0
                eta = (len(files) - completed_count) / rate if rate else 0
                print(
                    f"PROGRESS {completed_count}/{len(files)} "
                    f"converted={converted_count} skipped={skipped_count} "
                    f"failed={len(failures)} elapsed_min={elapsed / 60:.1f} "
                    f"eta_min={eta / 60:.1f}",
                    flush=True,
                )

    elapsed = time.monotonic() - started
    print(
        f"DONE total={len(files)} converted={converted_count} "
        f"skipped={skipped_count} failed={len(failures)} "
        f"output_bytes={output_bytes} elapsed_min={elapsed / 60:.1f}",
        flush=True,
    )
    if failures:
        print("FAILURES", flush=True)
        for path, message in failures:
            print(f"{path}\t{message}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
