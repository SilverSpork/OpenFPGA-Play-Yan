#!/usr/bin/env python3
"""Build the deferred Virtual SD (.pym) bundle for the Play-Yan Pocket core.

Analogue Pocket's APF framework exposes byte-range reads against a single
selected data-slot file rather than raw SD directory enumeration, and the
Cyclone V FPGA cannot decode MP3/MPEG-4/AAC in real time alongside the full
GBA core.  This tool scans a normal folder of MP3/ASF/MP4 files (and an
optional play_yanmicro.ini) and produces a single .pym bundle containing:

  0x00000  Original Play-Yan video list  (0x67AC bytes, 268-byte entries)
  0x07000  Original Play-Yan music list  (0x67AC bytes, 268-byte entries)
  0x0E000  Play-Yan Micro video list     (0x6938 bytes, 272-byte entries)
  0x15000  Play-Yan Micro music list     (0x6938 bytes, 272-byte entries)
  0x1C000  Optional play_yanmicro.ini    (8-byte header + up to 256 bytes)
  0x20000  65,536-row hash index         (32 bytes/row = 2 MiB)
  0x220000 Aligned ID3 blocks, 60x40 thumbnails, planar 16,384 Hz 8-bit PCM
           audio blocks, and 240x160 BGR555 video frames (up to 4 GiB total).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import struct
import subprocess
import sys

ORIG_VIDEO = 0x00000
ORIG_MUSIC = 0x07000
MICRO_VIDEO = 0x0E000
MICRO_MUSIC = 0x15000
MICRO_INI_OFFSET = 0x1C000
MICRO_INI_MAGIC = 0x494E4931  # "INI1"
HASH_INDEX = 0x20000
HASH_ROWS = 65536
HASH_ROW_SIZE = 32
PAYLOAD_OFFSET = HASH_INDEX + HASH_ROWS * HASH_ROW_SIZE  # 0x220000

ORIG_ENTRY = 268
MICRO_ENTRY = 272
ORIG_LIST_SIZE = 0x67AC
MICRO_LIST_SIZE = 0x6938
ALIGNMENT = 4096

AUDIO_FRAMES = 576
AUDIO_BLOCK = AUDIO_FRAMES * 2  # 0x480 = 1,152 bytes (576 R + 576 L)
ID3_BLOCK_SIZE = 0x90           # 0x8C native ID3 struct padded to 4-byte boundary

VIDEO_FPS = 10
VIDEO_FRAME = 240 * 160 * 2     # 0x12C00 = 76,800 bytes
THUMBNAIL = 60 * 40 * 2         # 0x12C0 = 4,800 bytes

KIND_AUDIO = 1
KIND_VIDEO = 2

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus", ".wma"}
VIDEO_EXTS = {
    ".mp4", ".asf", ".mkv", ".avi", ".mov", ".webm",
    ".m4v", ".wmv", ".flv", ".mpg", ".mpeg", ".ts",
}


def align(value: int, amount: int = ALIGNMENT) -> int:
    return (value + amount - 1) & -amount


def encoded_name(name: str) -> bytes:
    return name.encode("shift_jis", "replace")[:255]


def name_hash(name: str) -> int:
    value = 5381
    for byte in encoded_name(name):
        value = (((value << 5) + value) ^ byte) & 0xFFFFFFFF
    return value or 1


def make_list(entries: list[tuple[str, int]], entry_size: int,
              type_offset: int, total_size: int) -> bytes:
    result = bytearray(total_size)
    struct.pack_into("<II", result, 0, 0, min(len(entries), 99))
    for index, (name, file_type) in enumerate(entries[:99]):
        offset = 8 + index * entry_size
        raw_name = encoded_name(name)
        result[offset:offset + len(raw_name)] = raw_name
        result[offset + type_offset] = file_type
    return bytes(result)


def prepare_micro_ini(ini_path: pathlib.Path) -> bytes:
    """Normalize play_yanmicro.ini for Micro's 16-bit halfword copy parser."""
    raw = ini_path.read_bytes()
    # Decode UTF-16LE BOM if present, otherwise ASCII/Shift-JIS
    if raw.startswith(b"\xff\xfe"):
        text = raw[2:].decode("utf-16-le", "ignore")
    else:
        text = raw.decode("ascii", "ignore")
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip()]
    normalized = ("\r\n".join(lines) + "\r\n").encode("ascii", "ignore")[:254]
    if len(normalized) % 2 == 1:
        # Micro copies halfwords (len // 2); ensure even length with trailing LF
        normalized += b"\n"
    header = struct.pack("<II", MICRO_INI_MAGIC, len(normalized))
    block = bytearray(0x108)
    block[0:8] = header
    block[8:8 + len(normalized)] = normalized
    return bytes(block)


def probe_id3(path: pathlib.Path) -> tuple[str, str]:
    """Read title and artist tags via ffprobe, falling back to filename stem."""
    title = path.stem
    artist = ""
    if shutil.which("ffprobe") is None:
        return title, artist
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_entries", "format_tags=title,artist", str(path),
            ],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if proc.returncode == 0 and proc.stdout:
            info = json.loads(proc.stdout)
            tags = info.get("format", {}).get("tags", {}) or {}
            # Case-insensitive tag lookup
            lower_tags = {k.lower(): v for k, v in tags.items() if isinstance(v, str)}
            if lower_tags.get("title"):
                title = lower_tags["title"]
            if lower_tags.get("artist"):
                artist = lower_tags["artist"]
    except Exception:
        pass
    return title, artist


def make_id3_block(title: str, artist: str, duration_sec: int) -> bytes:
    """Build Play-Yan's 0x8C-byte ID3 struct (padded to 0x90 bytes)."""
    block = bytearray(ID3_BLOCK_SIZE)
    raw_title = title.encode("shift_jis", "replace")[:0x40]
    raw_artist = artist.encode("shift_jis", "replace")[:0x42]
    block[0x04:0x04 + len(raw_title)] = raw_title
    block[0x45:0x45 + len(raw_artist)] = raw_artist
    struct.pack_into("<I", block, 0x88, max(duration_sec, 1))
    return bytes(block)


def scan(root: pathlib.Path) -> list[tuple[str, pathlib.Path, int]]:
    found: list[tuple[str, pathlib.Path, int]] = []
    used_names: set[str] = set()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        suffix = path.suffix.lower()
        if suffix in AUDIO_EXTS:
            kind = KIND_AUDIO
            native_ext = ".mp3" if suffix != ".mp3" else suffix
        elif suffix in VIDEO_EXTS:
            kind = KIND_VIDEO
            native_ext = suffix if suffix in {".mp4", ".asf"} else ".mp4"
        else:
            continue

        rel_path = path.relative_to(root)
        display_path = rel_path.with_suffix(native_ext)
        relative = display_path.as_posix().replace("/", "\\")
        if relative.lower() in used_names:
            # Disambiguate e.g. clip.mp4 and clip.mkv in the same folder
            tag = suffix.lstrip(".")
            display_path = rel_path.with_name(f"{rel_path.stem}_{tag}{native_ext}")
            relative = display_path.as_posix().replace("/", "\\")
        used_names.add(relative.lower())
        found.append((relative, path, kind))
    return found


def ffmpeg_process(arguments: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", *arguments],
        stdout=subprocess.PIPE,
    )


def read_exact(stream, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        part = stream.read(size - len(chunks))
        if not part:
            break
        chunks.extend(part)
    return bytes(chunks)


def encode_audio(path: pathlib.Path, bundle, position: int) -> tuple[int, int, int, int, int]:
    id3_offset = align(position)
    bundle.seek(id3_offset)
    bundle.write(bytes(ID3_BLOCK_SIZE))

    payload_offset = align(id3_offset + ID3_BLOCK_SIZE)
    bundle.seek(payload_offset)

    process = ffmpeg_process([
        "-i", str(path), "-map", "0:a:0", "-vn", "-ac", "2",
        "-ar", "16384", "-acodec", "pcm_s8", "-f", "s8", "pipe:1",
    ])
    assert process.stdout is not None
    blocks = 0
    while raw := read_exact(process.stdout, AUDIO_BLOCK):
        if len(raw) < AUDIO_BLOCK:
            raw += bytes(AUDIO_BLOCK - len(raw))
        # ffmpeg is interleaved L,R. Play-Yan expects planar Right then Left.
        bundle.write(raw[1::2])
        bundle.write(raw[0::2])
        blocks += 1
    if process.wait() != 0 or blocks == 0:
        raise SystemExit(f"ffmpeg could not decode audio: {path}")

    end_pos = bundle.tell()
    duration_ms = blocks * AUDIO_FRAMES * 1000 // 16384
    duration_sec = max(1, (duration_ms + 500) // 1000)
    title, artist = probe_id3(path)
    bundle.seek(id3_offset)
    bundle.write(make_id3_block(title, artist, duration_sec))
    bundle.seek(end_pos)

    trackbar_step_fp = min(0xFFFFFFFF, (0x6400 << 16) // max(blocks, 1))
    return payload_offset, blocks, duration_ms, id3_offset, trackbar_step_fp


def make_thumbnail(frame: bytes) -> bytes:
    result = bytearray()
    for y in range(40):
        for x in range(60):
            source = ((y * 4) * 240 + x * 4) * 2
            result.extend(frame[source:source + 2])
    return bytes(result)


def has_audio_stream(path: pathlib.Path) -> bool:
    """Return True if path contains at least one audio stream."""
    if shutil.which("ffprobe") is None:
        return True
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
            ],
            capture_output=True, text=True, check=False, timeout=15,
        )
        return proc.returncode == 0 and "audio" in proc.stdout
    except Exception:
        return True


def encode_video(path: pathlib.Path, bundle, position: int) -> tuple[int, int, int, int, int, int, int]:
    thumbnail_offset = align(position)
    bundle.seek(thumbnail_offset)
    bundle.write(bytes(THUMBNAIL))
    frame_offset = align(thumbnail_offset + THUMBNAIL)
    bundle.seek(frame_offset)
    # Apply true display aspect ratio (iw * sar / ih) before fitting into 240x160
    # so anamorphic Play-Yan MP4/ASF files (e.g. 240x176 with 16:9 SAR) never
    # squish or shift aspect ratio.
    dar = "iw*if(gt(sar,0),sar,1)/ih"
    vf = (
        f"fps={VIDEO_FPS},"
        f"scale='if(gte({dar},1.5),240,min(240,max(2,trunc(160*{dar}/2)*2)))':"
        f"'if(gte({dar},1.5),min(160,max(2,trunc(240/({dar})/2)*2)),160)':flags=lanczos,"
        "setsar=1,pad=240:160:(ow-iw)/2:(oh-ih)/2:black"
    )
    process = ffmpeg_process([
        "-i", str(path), "-map", "0:v:0", "-an",
        "-vf", vf,
        "-pix_fmt", "bgr555le", "-f", "rawvideo", "pipe:1",
    ])
    assert process.stdout is not None
    frames = 0
    thumb_frame = None
    while raw := read_exact(process.stdout, VIDEO_FRAME):
        if len(raw) != VIDEO_FRAME:
            process.kill()
            raise SystemExit(f"ffmpeg returned a partial video frame: {path}")
        if thumb_frame is None or frames == VIDEO_FPS:
            thumb_frame = raw
        bundle.write(raw)
        frames += 1
    if process.wait() != 0 or not frames:
        raise SystemExit(f"ffmpeg could not decode video: {path}")

    video_end = bundle.tell()
    bundle.seek(thumbnail_offset)
    assert thumb_frame is not None
    bundle.write(make_thumbnail(thumb_frame))

    # Extract synchronized 8,192 Hz stereo 8-bit PCM soundtrack for Play-Yan's
    # video audio stage (volume=0.66 compensates for GBA's built-in 1.5x video
    # audio gain so playback has full dynamic range without clipping).
    vaudio_offset = 0
    vaudio_blocks = 0
    end_pos = video_end
    if has_audio_stream(path):
        vaudio_offset = align(video_end)
        bundle.seek(vaudio_offset)
        aprocess = ffmpeg_process([
            "-i", str(path), "-map", "0:a:0", "-vn",
            "-af", "lowpass=f=3800,aresample=async=1:first_pts=0:dither_method=triangular,volume=0.66",
            "-ac", "2", "-ar", "8192", "-acodec", "pcm_s8", "-f", "s8", "pipe:1",
        ])
        assert aprocess.stdout is not None
        while raw := read_exact(aprocess.stdout, AUDIO_BLOCK):
            if len(raw) < AUDIO_BLOCK:
                raw += bytes(AUDIO_BLOCK - len(raw))
            bundle.write(raw[1::2])
            bundle.write(raw[0::2])
            vaudio_blocks += 1
        if aprocess.wait() != 0 or vaudio_blocks == 0:
            vaudio_offset = 0
            vaudio_blocks = 0
            bundle.seek(video_end)
            bundle.truncate(video_end)
            end_pos = video_end
        else:
            end_pos = bundle.tell()
    else:
        bundle.seek(video_end)

    return frame_offset, frames, frames * (1000 // VIDEO_FPS), thumbnail_offset, vaudio_offset, vaudio_blocks, end_pos


def insert_hash_row(table: list[bytes | None], row: bytes, hash_value: int) -> None:
    slot = hash_value & 0xFFFF
    for _ in range(HASH_ROWS):
        if table[slot] is None:
            table[slot] = row
            return
        existing = struct.unpack_from("<I", table[slot], 0)[0]
        if existing == hash_value:
            raise SystemExit(f"32-bit media-name hash collision: 0x{hash_value:08x}")
        slot = (slot + 1) & 0xFFFF
    raise SystemExit("virtual-SD hash index is full")


def build(source: pathlib.Path, output: pathlib.Path, ini_path: pathlib.Path | None) -> None:
    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg is required to prepare Play-Yan playback data")

    if ini_path is None:
        candidate = source / "play_yanmicro.ini"
        if candidate.is_file():
            ini_path = candidate

    files = scan(source)
    music = [(name, 2) for name, _, kind in files if kind == KIND_AUDIO][:99]
    # Original Play-Yan ROM supports both .asf and .mp4 (as with playan.fup)
    # because the GBA passes list entries verbatim to the cartridge HLE.
    orig_video = [(name, 1) for name, _, kind in files if kind == KIND_VIDEO][:99]
    micro_video = [(name, 1) for name, _, kind in files if kind == KIND_VIDEO][:99]
    selected_names = {name for name, _ in music + orig_video + micro_video}
    selected = [item for item in files if item[0] in selected_names]

    output.parent.mkdir(parents=True, exist_ok=True)
    index: list[bytes | None] = [None] * HASH_ROWS
    with output.open("wb") as bundle:
        bundle.truncate(PAYLOAD_OFFSET)
        bundle.seek(ORIG_VIDEO)
        bundle.write(make_list(orig_video, ORIG_ENTRY, 0x108, ORIG_LIST_SIZE))
        bundle.seek(ORIG_MUSIC)
        bundle.write(make_list(music, ORIG_ENTRY, 0x108, ORIG_LIST_SIZE))
        bundle.seek(MICRO_VIDEO)
        bundle.write(make_list(micro_video, MICRO_ENTRY, 0x10C, MICRO_LIST_SIZE))
        bundle.seek(MICRO_MUSIC)
        bundle.write(make_list(music, MICRO_ENTRY, 0x10C, MICRO_LIST_SIZE))

        if ini_path is not None:
            bundle.seek(MICRO_INI_OFFSET)
            bundle.write(prepare_micro_ini(ini_path))
            print(f"Embedded Micro key file: {ini_path}", file=sys.stderr)

        position = PAYLOAD_OFFSET
        for number, (name, path, kind) in enumerate(selected, 1):
            print(f"[{number}/{len(selected)}] preparing {name}", file=sys.stderr)
            if kind == KIND_AUDIO:
                offset, count, duration, aux_off, word6 = encode_audio(path, bundle, position)
                word7 = 0
                position = offset + count * AUDIO_BLOCK
            else:
                offset, count, duration, aux_off, word6, word7, position = encode_video(path, bundle, position)
            if position > 0xFFFFFFFF:
                raise SystemExit("bundle exceeds APF's 4 GiB range limit")
            hash_value = name_hash(name)
            row = struct.pack(
                "<IIIIIIII", hash_value, kind, offset, count,
                duration, aux_off, word6, word7,
            )
            insert_hash_row(index, row, hash_value)

        for slot, row in enumerate(index):
            if row is not None:
                bundle.seek(HASH_INDEX + slot * HASH_ROW_SIZE)
                bundle.write(row)

    print(f"Created {output} ({output.stat().st_size} bytes)")
    print(f"Music: {len(music)}, original video: {len(orig_video)}, Micro video: {len(micro_video)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a Play-Yan Pocket Virtual SD (.pym) bundle")
    parser.add_argument(
        "source", type=pathlib.Path,
        help="folder containing media files (MP3/WAV/FLAC/OGG/M4A/AAC/OPUS/WMA and MP4/ASF/MKV/AVI/MOV/WEBM/M4V/WMV/FLV/MPG/TS)",
    )
    parser.add_argument("output", type=pathlib.Path, help="output playyan_media.pym path")
    parser.add_argument("--ini", type=pathlib.Path, default=None,
                        help="optional play_yanmicro.ini path (auto-detected in source folder if omitted)")
    args = parser.parse_args()
    if not args.source.is_dir():
        parser.error(f"source is not a directory: {args.source}")
    if args.ini is not None and not args.ini.is_file():
        parser.error(f"ini file does not exist: {args.ini}")
    build(args.source.resolve(), args.output.resolve(), args.ini.resolve() if args.ini else None)


if __name__ == "__main__":
    main()
