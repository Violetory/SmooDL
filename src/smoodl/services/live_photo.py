"""Pair a still image with its motion clip the way iOS recognises a Live Photo.

iOS treats two files as one Live Photo when both carry the same identifier: the
photo in Apple's maker note (tag 17), the movie as QuickTime metadata. ffmpeg writes
that metadata where iOS does not look for it, so both are edited here directly.
"""

import plistlib
import re
import struct
import zipfile
from pathlib import Path

_MAKER_HEADER = b"Apple iOS\x00\x00\x01MM"
_UUID = rb"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}"
_MOVIE_KEY = b"com.apple.quicktime.content.identifier"
_EXIF_POINTER = 0x8769
_MAKER_NOTE = 0x927C
_MAX_EXIF_BYTES = 65_000


def read_identifier(image: Path) -> str | None:
    """Return the identifier an iPhone original (HEIC or JPEG) already carries."""
    with image.open("rb") as file:
        head = file.read(1024 * 1024)
    start = head.find(_MAKER_HEADER)
    if start < 0:
        return None
    count = int.from_bytes(head[start + 14 : start + 16], "big")
    for position in range(start + 16, start + 16 + min(count, 200) * 12, 12):
        entry = head[position : position + 12]
        if len(entry) == 12 and entry[:4] == b"\x00\x11\x00\x02":
            offset = start + int.from_bytes(entry[8:], "big")
            match = re.match(_UUID, head[offset : offset + 36])
            return match[0].decode() if match else None
    return None


def tag_jpeg(image: Path, identifier: str) -> None:
    """Add the identifier to a JPEG, keeping its other EXIF data and its pixels."""
    data = image.read_bytes()
    if data[:2] != b"\xff\xd8":
        raise ValueError("Not a JPEG file")
    position, tiff, kept = 2, b"", bytearray(b"\xff\xd8")
    while data[position : position + 1] == b"\xff" and 0xE0 <= data[position + 1] <= 0xEF:
        end = position + 2 + int.from_bytes(data[position + 2 : position + 4], "big")
        if data[position + 4 : position + 10] == b"Exif\x00\x00":
            tiff = data[position + 10 : end]
        else:
            kept += data[position:end]
        position = end
    try:
        exif = _exif_with_identifier(tiff, identifier)
    except (struct.error, ValueError):
        exif = b""
    if not exif or len(exif) > _MAX_EXIF_BYTES:
        exif = _exif_with_identifier(b"", identifier)
    block = b"Exif\x00\x00" + exif
    segment = b"\xff\xe1" + struct.pack(">H", len(block) + 2) + block
    image.write_bytes(bytes(kept[:2]) + segment + bytes(kept[2:]) + data[position:])


def tag_movie(movie: Path, identifier: str) -> None:
    """Add the identifier to a MOV whose index ("moov") is the last box in the file."""
    value = identifier.encode()
    handler = _box(b"hdlr", bytes(8) + b"mdta" + bytes(14))
    keys = _box(b"keys", struct.pack(">II", 0, 1) + _box(b"mdta", _MOVIE_KEY))
    item = _box(b"\x00\x00\x00\x01", _box(b"data", struct.pack(">II", 1, 0) + value))
    metadata = _box(b"meta", handler + keys + _box(b"ilst", item))
    size = movie.stat().st_size
    with movie.open("r+b") as file:
        position = 0
        while position + 8 <= size:
            file.seek(position)
            header = file.read(16)
            length = int.from_bytes(header[:4], "big")
            if length == 1:
                length = int.from_bytes(header[8:16], "big")
            if header[4:8] == b"moov" and position + length == size:
                # Growing the last box moves no media data, so no offset changes.
                file.seek(position)
                file.write(struct.pack(">I", length + len(metadata)))
                file.seek(size)
                file.write(metadata)
                return
            if length < 8:
                break
            position += length
    raise ValueError("The movie index is not at the end of the file")


def pack(bundle: Path) -> Path:
    """Zip a folder "x.pvt" with one photo and its movie into "x.pvt.zip"."""
    archive = bundle.with_name(f"{bundle.name}.zip")
    manifest = plistlib.dumps({"PFVideoComplementMetadataVersionKey": "1"})
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as package:
        for path in sorted(bundle.iterdir()):
            package.write(path, f"{bundle.name}/{path.name}")
        package.writestr(f"{bundle.name}/metadata.plist", manifest)
    return archive


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + kind + payload


def _exif_with_identifier(tiff: bytes, identifier: str) -> bytes:
    order = "<" if tiff[:2] == b"II" else ">"
    # An earlier maker note stays in the data unused, so make it unrecognisable.
    tiff = tiff.replace(_MAKER_HEADER, bytes(len(_MAKER_HEADER)))
    blob = bytearray(tiff or b"MM\x00*\x00\x00\x00\x00")
    first = struct.unpack_from(order + "I", blob, 4)[0]
    main = _entries(blob, first, order) if first else {}
    pointer = main.get(_EXIF_POINTER)
    exif = _entries(blob, struct.unpack(order + "I", pointer[8:])[0], order) if pointer else {}

    value = identifier.encode() + b"\x00"
    note = _MAKER_HEADER + struct.pack(">HHHIII", 1, 0x11, 2, len(value), 32, 0) + value
    start = _append(blob, note)
    exif[_MAKER_NOTE] = struct.pack(order + "HHII", _MAKER_NOTE, 7, len(note), start)
    start = _append(blob, _directory(exif, order))
    main[_EXIF_POINTER] = struct.pack(order + "HHII", _EXIF_POINTER, 4, 1, start)
    struct.pack_into(order + "I", blob, 4, _append(blob, _directory(main, order)))
    return bytes(blob)


def _entries(blob: bytearray, offset: int, order: str) -> dict[int, bytes]:
    count = struct.unpack_from(order + "H", blob, offset)[0]
    end = offset + 2 + count * 12
    if end > len(blob):
        raise ValueError("Truncated EXIF directory")
    rows = [bytes(blob[i : i + 12]) for i in range(offset + 2, end, 12)]
    return {struct.unpack(order + "H", row[:2])[0]: row for row in rows}


def _directory(entries: dict[int, bytes], order: str) -> bytes:
    rows = b"".join(entries[tag] for tag in sorted(entries))
    return struct.pack(order + "H", len(entries)) + rows + bytes(4)


def _append(blob: bytearray, data: bytes) -> int:
    if len(blob) % 2:
        blob.append(0)
    start = len(blob)
    blob += data
    return start
