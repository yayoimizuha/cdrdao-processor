from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.parse
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from dataclasses import dataclass, replace
from pathlib import Path

import requests_cache
import ua_generator
import win32com.client
from bs4 import BeautifulSoup
from mutagen import MutagenError
from mutagen.mp4 import MP4
from mutagen.mp4 import MP4Cover
from mutagen.mp4 import MP4FreeForm
from openpyxl import load_workbook

REGISTRY_XLSX = Path("hp_release_registry.xlsx")
SOURCE_DIR = Path(r"\\192.168.250.1\hdd\ripped\CD\bin&toc")
OUTPUT_DIR = Path("out")
APPLE_OUTPUT_DIR = Path("out_apple_music")
CACHE_PATH = Path(".cache/hp_release_bin_processor")
MANUAL_ASSET_DIR = Path("manual_assets")

BYTES_PER_FRAME = 2352
SAMPLE_RATE = 44100
CHANNELS = 2
MAX_WORKERS = 12

CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
session = requests_cache.CachedSession(str(CACHE_PATH), backend="sqlite")


@dataclass
class TocTrack:
    number: int
    file_name: str
    offset_frames: int
    length_frames: int
    isrc: str | None
    pregap_frames: int

    @property
    def audio_offset_frames(self) -> int:
        return self.offset_frames + self.pregap_frames

    @property
    def audio_length_frames(self) -> int:
        return self.length_frames - self.pregap_frames


@dataclass
class Toc:
    catalog: str | None
    tracks: list[TocTrack]


@dataclass
class ReleaseTrack:
    disc_number: str
    disc_order: int
    track_number: int
    title: str
    singer: str
    lyricist: str
    composer: str
    arranger: str
    exists: str
    utanet_url: str
    isrc: str | None = None


@dataclass
class Disc:
    disc_number: str
    release_name: str
    group: str
    label: str
    release_date: str
    release_type: str
    edition: str
    disc_order: int
    total_discs: int
    itunes_url: str
    catalog: str | None
    tracks: list[ReleaseTrack]


@dataclass(frozen=True)
class TrackJob:
    disc: Disc
    track: ReleaseTrack
    bin_path: Path
    output_path: Path
    start_byte: int
    end_byte: int
    total_tracks: int
    artwork_future: Future[bytes | None]


@dataclass(frozen=True)
class SourceTrack:
    disc: Disc
    track: ReleaseTrack
    bin_path: Path
    start_byte: int
    end_byte: int
    order_key: tuple[int, int, str]


@dataclass(frozen=True)
class AppleMusicJob:
    source: SourceTrack
    album_name: str
    album_artist: str
    output_path: Path
    track_number: int
    track_total: int
    disc_number: int
    disc_total: int
    artwork_future: Future[bytes | None]


def _str(value) -> str:
    return "" if value is None else str(value).strip()


def _int(value) -> int:
    return int(float(value))


def _msf_to_frames(value: str) -> int:
    if value == "0":
        return 0
    minutes, seconds, frames = value.split(":")
    return (int(minutes) * 60 + int(seconds)) * 75 + int(frames)


def _safe_filename(value: str) -> str:
    for char in r'\/:*?"<>|':
        value = value.replace(char, "_")
    return value.strip()


def _has_content(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


def manual_lyrics_path(track: ReleaseTrack) -> Path:
    return MANUAL_ASSET_DIR / f"{_safe_filename(track.title)} - {_safe_filename(track.singer)}.txt"


def manual_artwork_path(disc: Disc) -> Path:
    return MANUAL_ASSET_DIR / f"{_safe_filename(disc.release_name)} - {_safe_filename(disc.group)}.jpg"


def ensure_empty_file(path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def read_manual_lyrics(track: ReleaseTrack) -> str:
    path = manual_lyrics_path(track)
    if not _has_content(path):
        return ""
    return path.read_text(encoding="utf-8").strip()


def read_manual_artwork(disc: Disc) -> bytes | None:
    path = manual_artwork_path(disc)
    if not _has_content(path):
        return None
    return path.read_bytes()


def parse_toc(path: Path) -> Toc:
    catalog: str | None = None
    tracks: list[TocTrack] = []
    current_isrc: str | None = None
    current_file: tuple[str, int, int] | None = None
    current_start = 0
    track_number = 0

    def flush_track() -> None:
        nonlocal current_isrc, current_file, current_start
        if current_file is not None:
            tracks.append(
                TocTrack(
                    number=track_number,
                    file_name=current_file[0],
                    offset_frames=current_file[1],
                    length_frames=current_file[2],
                    isrc=current_isrc,
                    pregap_frames=current_start,
                )
            )
        current_isrc = None
        current_file = None
        current_start = 0

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if match := re.match(r'^CATALOG\s+"([^"]+)"', line):
            catalog = match.group(1)
        elif line == "TRACK AUDIO":
            flush_track()
            track_number += 1
        elif match := re.match(r'^ISRC\s+"([^"]+)"', line):
            current_isrc = match.group(1)
        elif match := re.match(r'^FILE\s+"([^"]+)"\s+(\S+)\s+(\S+)', line):
            current_file = (match.group(1), _msf_to_frames(match.group(2)), _msf_to_frames(match.group(3)))
        elif match := re.match(r"^START\s+(\S+)", line):
            current_start = _msf_to_frames(match.group(1))

    flush_track()
    return Toc(catalog=catalog, tracks=tracks)


def fetch_html(url: str) -> str:
    return session.get(url, headers={"User-Agent": ua_generator.generate(device="desktop").text}, timeout=30).text


def fetch_bytes(url: str) -> bytes:
    return session.get(url, headers={"User-Agent": ua_generator.generate(device="desktop").text}, timeout=60).content


def fetch_artwork(itunes_url: str) -> bytes | None:
    if not itunes_url:
        return None
    soup = BeautifulSoup(fetch_html(itunes_url), "lxml")
    image = soup.select_one('meta[property="og:image"]')
    if image is None:
        return None
    parsed = urllib.parse.urlsplit(str(image["content"]))
    path = str(Path(parsed.path).parent / "5000x5000-999.jpg").replace("\\", "/")
    image_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    return fetch_bytes(image_url)


def fetch_lyrics(url: str) -> str:
    soup = BeautifulSoup(fetch_html(url), "lxml")
    area = soup.select_one("div#kashi_area")
    for br in area.find_all("br"):
        br.replace_with("\n")
    return area.get_text().strip()


def resolve_lyrics(track: ReleaseTrack) -> str:
    manual_lyrics = read_manual_lyrics(track)
    if manual_lyrics:
        return manual_lyrics

    if track.utanet_url == "#N/A":
        return ""

    if track.utanet_url == "#NULL!":
        path = manual_lyrics_path(track)
        ensure_empty_file(path)
        print(
            f"[Warning] manual lyrics required: "
            f"{track.disc_number} #{track.track_number:02d} {track.title} -> {path}"
        )
        return ""

    if not track.utanet_url:
        return ""

    return fetch_lyrics(track.utanet_url)


def resolve_artwork(disc: Disc, artwork_future: Future[bytes | None]) -> bytes | None:
    manual_artwork = read_manual_artwork(disc)
    if manual_artwork:
        return manual_artwork

    fetched_artwork = artwork_future.result()
    if fetched_artwork:
        return fetched_artwork

    path = manual_artwork_path(disc)
    ensure_empty_file(path)
    print(f"[Warning] manual artwork required: {disc.disc_number} {disc.release_name} -> {path}")
    return None


def encode_alac(bin_path: Path, start_byte: int, end_byte: int, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    input_url = f"subfile,,start,{start_byte},end,{end_byte},,:{bin_path}"
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f", "s16be",
            "-ar", str(SAMPLE_RATE),
            "-ac", str(CHANNELS),
            "-i", input_url,
            "-c:a",
            "alac",
            "-threads",
            "1",
            str(output_path),
        ],
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace"))


def write_tags(output_path: Path, disc: Disc, track: ReleaseTrack, total_tracks: int, artwork: bytes | None, lyrics: str) -> None:
    file = MP4(str(output_path))
    if file.tags is None:
        file.add_tags()
    file.tags.clear()

    file.tags["©nam"] = [track.title]
    file.tags["©ART"] = [track.singer]
    file.tags["©alb"] = [disc.release_name]
    file.tags["aART"] = [disc.group]
    file.tags["©day"] = [disc.release_date[:4] if disc.release_date else ""]
    file.tags["©wrt"] = [track.composer]
    file.tags["©gen"] = ["J-Pop"]
    file.tags["trkn"] = [(track.track_number, total_tracks)]
    file.tags["disk"] = [(disc.disc_order, disc.total_discs)]
    file.tags["soar"] = [track.singer]
    file.tags["©grp"] = ["Hello!Project"]
    file.tags["cpil"] = False
    file.tags["tmpo"] = [0]
    if lyrics:
        file.tags["©lyr"] = [lyrics]
    if artwork:
        file.tags["covr"] = [MP4Cover(artwork, imageformat=MP4Cover.FORMAT_JPEG)]

    extended = {
        "LABEL": disc.label,
        "DISC_TYPE": disc.edition,
        "RELEASE_TYPE": disc.release_type,
        "CATALOGNUMBER": disc.disc_number,
        "ISRC": track.isrc,
        "LYRICIST": track.lyricist,
        "ARRANGER": track.arranger,
        "UTANET_URL": track.utanet_url,
        "ITUNES_URL": disc.itunes_url,
    }
    extended = {key: value for key, value in extended.items() if value}
    if extended:
        file.tags["----:com.apple.iTunes:EXTENDED_TAGS"] = [
            MP4FreeForm(json.dumps(extended, ensure_ascii=False).encode("utf-8"))
        ]

    file.save()


def load_discs() -> list[Disc]:
    workbook = load_workbook(REGISTRY_XLSX, data_only=True, read_only=True)
    disks_sheet = workbook["disks"]
    releases_sheet = workbook["Releases"]

    target_rows: dict[str, tuple[str, str, str, str]] = {}
    for row in disks_sheet.iter_rows(values_only=True):
        disc_number = _str(row[0])
        if not disc_number:
            break
        release_name = _str(row[1])
        group = _str(row[2])
        edition = _str(row[3])
        itunes_url = _str(row[4])
        if release_name and group:
            target_rows[disc_number] = (release_name, group, edition, itunes_url)

    release_rows: dict[str, list[ReleaseTrack]] = {}
    release_meta: dict[str, tuple[str, str, str, str, str, str]] = {}
    total_discs_by_release: dict[tuple[str, str, str, str, str], int] = {}
    for row in releases_sheet.iter_rows(min_row=2, values_only=True):
        disc_number = _str(row[7])
        if disc_number not in target_rows:
            continue
        track = ReleaseTrack(
            disc_number=disc_number,
            disc_order=_int(row[8]),
            track_number=_int(row[9]),
            title=_str(row[10]),
            singer=_str(row[11]),
            lyricist=_str(row[12]),
            composer=_str(row[13]),
            arranger=_str(row[14]),
            exists=_str(row[15]),
            utanet_url=_str(row[16]),
        )
        release_rows.setdefault(disc_number, []).append(track)
        release_name = _str(row[1])
        group = _str(row[2])
        label = _str(row[3])
        release_date = _str(row[4])
        release_type = _str(row[5])
        edition = _str(row[6])
        release_meta[disc_number] = (release_name, group, label, release_date, release_type, edition)
        key = (release_name, group, label, release_date, release_type)
        total_discs_by_release[key] = max(total_discs_by_release.get(key, 1), track.disc_order)

    workbook.close()

    discs: list[Disc] = []
    for disc_number, tracks in release_rows.items():
        release_name, group, label, release_date, release_type, edition = release_meta[disc_number]
        _, _, disk_edition, itunes_url = target_rows[disc_number]
        toc = parse_toc(SOURCE_DIR / f"{disc_number}.toc")
        toc_tracks = {track.number: track for track in toc.tracks}
        for track in tracks:
            track.isrc = toc_tracks[track.track_number].isrc

        total_key = (release_name, group, label, release_date, release_type)
        total_discs = 1 if release_type == "single" else total_discs_by_release[total_key]
        discs.append(
            Disc(
                disc_number=disc_number,
                release_name=release_name,
                group=group,
                label=label,
                release_date=release_date,
                release_type=release_type,
                edition=disk_edition or edition,
                disc_order=tracks[0].disc_order,
                total_discs=total_discs,
                itunes_url=itunes_url,
                catalog=toc.catalog,
                tracks=sorted(tracks, key=lambda item: item.track_number),
            )
        )
    return discs


def make_track_jobs(disc: Disc, artwork_future: Future[bytes | None]) -> list[TrackJob]:
    toc_path = SOURCE_DIR / f"{disc.disc_number}.toc"
    bin_path = SOURCE_DIR / f"{disc.disc_number}.bin"
    toc = parse_toc(toc_path)
    toc_tracks = {track.number: track for track in toc.tracks}
    output_dir = OUTPUT_DIR / _safe_filename(disc.disc_number)
    total_tracks = len(disc.tracks)
    jobs: list[TrackJob] = []

    print(f"[{disc.disc_number}] {disc.group} - {disc.release_name}")
    for track in disc.tracks:
        toc_track = toc_tracks[track.track_number]
        start = toc_track.audio_offset_frames * BYTES_PER_FRAME
        end = start + toc_track.audio_length_frames * BYTES_PER_FRAME
        output_path = output_dir / f"{track.track_number:02d} - {_safe_filename(track.title)}.m4a"
        jobs.append(
            TrackJob(
                disc=disc,
                track=track,
                bin_path=bin_path,
                output_path=output_path,
                start_byte=start,
                end_byte=end,
                total_tracks=total_tracks,
                artwork_future=artwork_future,
            )
        )

    return jobs


def make_source_tracks(disc: Disc) -> list[SourceTrack]:
    toc_path = SOURCE_DIR / f"{disc.disc_number}.toc"
    bin_path = SOURCE_DIR / f"{disc.disc_number}.bin"
    toc = parse_toc(toc_path)
    toc_tracks = {track.number: track for track in toc.tracks}
    sources: list[SourceTrack] = []

    for track in disc.tracks:
        toc_track = toc_tracks[track.track_number]
        start = toc_track.audio_offset_frames * BYTES_PER_FRAME
        end = start + toc_track.audio_length_frames * BYTES_PER_FRAME
        sources.append(
            SourceTrack(
                disc=disc,
                track=track,
                bin_path=bin_path,
                start_byte=start,
                end_byte=end,
                order_key=(disc.disc_order, track.track_number, disc.disc_number),
            )
        )

    return sources


def is_instrumental(title: str) -> bool:
    return "instrumental" in title.lower()


def vocal_title(title: str) -> str:
    return re.sub(r"\s*\(instrumental\)\s*$", "", title, flags=re.IGNORECASE)


def unique_by_title(sources: list[SourceTrack]) -> list[SourceTrack]:
    chosen_by_title: dict[str, SourceTrack] = {}
    for source in sorted(sources, key=lambda item: item.order_key):
        chosen_by_title.setdefault(source.track.title, source)
    return list(chosen_by_title.values())


def order_merged_disc_tracks(chosen: list[SourceTrack]) -> list[SourceTrack]:
    vocals = [source for source in chosen if not is_instrumental(source.track.title)]
    instrumentals = [source for source in chosen if is_instrumental(source.track.title)]

    vocals.sort(key=lambda item: (item.track.track_number, item.disc.disc_order, item.disc.disc_number))
    vocal_positions = {source.track.title: index for index, source in enumerate(vocals)}

    def instrumental_key(source: SourceTrack) -> tuple[int, int, int, str]:
        position = vocal_positions.get(vocal_title(source.track.title), len(vocal_positions))
        return (position, source.track.track_number, source.disc.disc_order, source.disc.disc_number)

    instrumentals.sort(key=instrumental_key)
    return vocals + instrumentals


def build_apple_music_jobs(
    discs: list[Disc],
    artwork_futures: dict[str, Future[bytes | None]],
) -> list[AppleMusicJob]:
    sources_by_release_disc: dict[tuple[str, int], list[SourceTrack]] = {}
    disc_orders_by_release: dict[str, set[int]] = {}
    for disc in discs:
        disc_orders_by_release.setdefault(disc.release_name, set()).add(disc.disc_order)
        for source in make_source_tracks(disc):
            sources_by_release_disc.setdefault((disc.release_name, disc.disc_order), []).append(source)

    jobs: list[AppleMusicJob] = []
    for release_name in sorted(disc_orders_by_release):
        disc_orders = sorted(disc_orders_by_release[release_name])
        disc_total = len(disc_orders)
        for disc_order in disc_orders:
            sources = sources_by_release_disc[(release_name, disc_order)]
            chosen = order_merged_disc_tracks(unique_by_title(sources))
            representative = min(sources, key=lambda item: (item.disc.disc_order, item.disc.disc_number)).disc
            track_total = len(chosen)
            output_dir = APPLE_OUTPUT_DIR / _safe_filename(release_name)

            for track_number, source in enumerate(chosen, start=1):
                output_path = (
                    output_dir
                    / f"{disc_order:02d}-{track_number:02d}-{_safe_filename(source.track.title)}.m4a"
                )
                jobs.append(
                    AppleMusicJob(
                        source=source,
                        album_name=release_name,
                        album_artist=representative.group,
                        output_path=output_path,
                        track_number=track_number,
                        track_total=track_total,
                        disc_number=disc_order,
                        disc_total=disc_total,
                        artwork_future=artwork_futures[representative.disc_number],
                    )
                )

    return jobs


def finalize_track(job: TrackJob) -> None:
    lyrics = resolve_lyrics(job.track)
    artwork = resolve_artwork(job.disc, job.artwork_future)
    write_tags(job.output_path, job.disc, job.track, job.total_tracks, artwork, lyrics)


def write_apple_music_tags(job: AppleMusicJob, artwork: bytes | None, lyrics: str) -> None:
    disc = job.source.disc
    track = job.source.track
    file = MP4(str(job.output_path))
    if file.tags is None:
        file.add_tags()
    file.tags.clear()

    file.tags["©nam"] = [track.title]
    file.tags["©ART"] = [track.singer]
    file.tags["©alb"] = [job.album_name]
    file.tags["aART"] = [job.album_artist]
    file.tags["©day"] = [disc.release_date[:4] if disc.release_date else ""]
    file.tags["©wrt"] = [track.composer]
    file.tags["©gen"] = ["J-Pop"]
    file.tags["trkn"] = [(job.track_number, job.track_total)]
    file.tags["disk"] = [(job.disc_number, job.disc_total)]
    file.tags["soar"] = [track.singer]
    file.tags["©grp"] = ["Hello!Project"]
    file.tags["cpil"] = False
    file.tags["tmpo"] = [0]
    if lyrics:
        file.tags["©lyr"] = [lyrics]
    if artwork:
        file.tags["covr"] = [MP4Cover(artwork, imageformat=MP4Cover.FORMAT_JPEG)]

    extended = {
        "LABEL": disc.label,
        "RELEASE_TYPE": disc.release_type,
        "ISRC": track.isrc,
        "LYRICIST": track.lyricist,
        "ARRANGER": track.arranger,
        "UTANET_URL": track.utanet_url,
        "ITUNES_URL": disc.itunes_url,
        "SOURCE_CATALOGNUMBER": disc.disc_number,
        "SOURCE_EDITION": disc.edition,
        "SOURCE_TRACK_NUMBER": track.track_number,
    }
    extended = {key: value for key, value in extended.items() if value}
    if extended:
        file.tags["----:com.apple.iTunes:EXTENDED_TAGS"] = [
            MP4FreeForm(json.dumps(extended, ensure_ascii=False).encode("utf-8"))
        ]

    file.save()


def finalize_apple_music_track(job: AppleMusicJob) -> None:
    track = job.source.track
    lyrics = resolve_lyrics(track)
    artwork = resolve_artwork(job.source.disc, job.artwork_future)
    write_apple_music_tags(job, artwork, lyrics)


def completed_alac(
    path: Path,
    title: str,
    album: str,
    track: tuple[int, int],
    disc: tuple[int, int],
    audio_bytes: int,
) -> bool:
    if not _has_content(path):
        return False
    try:
        file = MP4(path)
        expected_seconds = audio_bytes / (SAMPLE_RATE * CHANNELS * 2)
        return (
            file.info.codec == "alac"
            and abs(file.info.length - expected_seconds) < 0.1
            and file.tags is not None
            and file.tags.get("©nam") == [title]
            and file.tags.get("©alb") == [album]
            and file.tags.get("trkn") == [track]
            and file.tags.get("disk") == [disc]
            and bool(file.tags.get("----:com.apple.iTunes:EXTENDED_TAGS"))
        )
    except (OSError, ValueError, RuntimeError, MutagenError):
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate tagged ALAC files from the release registry.")
    parser.add_argument("--resume", action="store_true", help="skip completed, tagged ALAC files")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    excel = win32com.client.Dispatch("Excel.Application")
    workbook = excel.Workbooks.Open(REGISTRY_XLSX.absolute())
    try:
        excel.CalculateFullRebuild()
        workbook.Save()
    finally:
        workbook.Close()
        excel.Quit()

    try:
        discs = load_discs()

        with (
            ThreadPoolExecutor(max_workers=MAX_WORKERS) as encode_executor,
            ThreadPoolExecutor(max_workers=MAX_WORKERS) as io_executor,
        ):
            artwork_futures: dict[str, Future[bytes | None]] = {
                disc.disc_number: Future() for disc in discs
            }

            jobs: list[TrackJob] = []
            for disc in discs:
                jobs.extend(make_track_jobs(disc, artwork_futures[disc.disc_number]))

            apple_jobs = build_apple_music_jobs(discs, artwork_futures)
            if args.resume:
                total_jobs, total_apple_jobs = len(jobs), len(apple_jobs)
                jobs = [job for job in jobs if not completed_alac(
                    job.output_path, job.track.title, job.disc.release_name,
                    (job.track.track_number, job.total_tracks),
                    (job.disc.disc_order, job.disc.total_discs),
                    job.end_byte - job.start_byte,
                )]
                apple_jobs = [job for job in apple_jobs if not completed_alac(
                    job.output_path, job.source.track.title, job.album_name,
                    (job.track_number, job.track_total), (job.disc_number, job.disc_total),
                    job.source.end_byte - job.source.start_byte,
                )]
                print(f"[resume] disc files: skipped={total_jobs - len(jobs)} pending={len(jobs)}")
                print(f"[resume] apple files: skipped={total_apple_jobs - len(apple_jobs)} pending={len(apple_jobs)}")

            needed_artwork = {job.disc.disc_number for job in jobs}
            needed_artwork.update(job.source.disc.disc_number for job in apple_jobs)
            for disc in discs:
                if disc.disc_number in needed_artwork:
                    artwork_futures[disc.disc_number] = io_executor.submit(fetch_artwork, disc.itunes_url)
            jobs = [replace(job, artwork_future=artwork_futures[job.disc.disc_number]) for job in jobs]
            apple_jobs = [replace(job, artwork_future=artwork_futures[job.source.disc.disc_number]) for job in apple_jobs]

            encode_futures = {
                encode_executor.submit(
                    encode_alac,
                    job.bin_path,
                    job.start_byte,
                    job.end_byte,
                    job.output_path,
                ): job
                for job in jobs
            }

            tag_futures: list[Future[None]] = []
            for future in as_completed(encode_futures):
                job = encode_futures[future]
                try:
                    future.result()
                except Exception as exc:
                    raise RuntimeError(
                        f"encode failed: {job.disc.disc_number} "
                        f"#{job.track.track_number:02d} {job.track.title}"
                    ) from exc

                print(
                    f"[encode done] {job.disc.disc_number} "
                    f"{job.track.track_number:02d}/{job.total_tracks} {job.output_path.name}"
                )
                tag_futures.append(io_executor.submit(finalize_track, job))

            for future in as_completed(tag_futures):
                future.result()

            apple_encode_futures = {
                encode_executor.submit(
                    encode_alac,
                    job.source.bin_path,
                    job.source.start_byte,
                    job.source.end_byte,
                    job.output_path,
                ): job
                for job in apple_jobs
            }

            apple_tag_futures: list[Future[None]] = []
            for future in as_completed(apple_encode_futures):
                job = apple_encode_futures[future]
                try:
                    future.result()
                except Exception as exc:
                    raise RuntimeError(
                        f"apple music encode failed: {job.source.disc.disc_number} "
                        f"#{job.source.track.track_number:02d} {job.source.track.title}"
                    ) from exc

                print(
                    f"[apple encode done] {job.source.disc.disc_number} "
                    f"{job.disc_number:02d}-{job.track_number:02d}/{job.track_total} "
                    f"{job.output_path.name}"
                )
                apple_tag_futures.append(io_executor.submit(finalize_apple_music_track, job))

            for future in as_completed(apple_tag_futures):
                future.result()
    finally:
        session.close()


if __name__ == "__main__":
    main()
