"""Bounded QuickTime date extraction. Unknown layouts defer to ExifTool."""
from datetime import datetime, timedelta
from xml.etree import ElementTree as ET

from copyer_native_dates import _boxes, _read

XMP_DATES = {
    "{http://ns.adobe.com/xap/1.0/}CreateDate": "XMP-xmp:CreateDate",
    "{http://ns.adobe.com/exif/1.0/}DateTimeOriginal": "XMP-exif:DateTimeOriginal",
    "{http://ns.adobe.com/photoshop/1.0/}DateCreated": "XMP-photoshop:DateCreated",
}


def _put(tags, key, value):
    if key in tags and tags[key] != value:
        raise ValueError("Conflicting dates")
    tags[key] = value


def _apple(stream, start, end, tags):
    if _read(stream, start, 4, end) == bytes(4):
        start += 4
    boxes = list(_boxes(stream, start, end))
    for kind, a, b in boxes:
        if kind != b"keys":
            continue
        count = int.from_bytes(_read(stream, a+4, 4, b), "big")
        entries = list(_boxes(stream, a+8, b))
        if count != len(entries):
            raise ValueError("Invalid key table")
        for index, (namespace, p, q) in enumerate(entries, 1):
            if namespace != b"mdta" or q-p > 128 or _read(stream, p, q-p, q) != b"com.apple.quicktime.creationdate":
                continue
            for name, x, y in boxes:
                if name != b"ilst":
                    continue
                for key, i, j in _boxes(stream, x, y):
                    if int.from_bytes(key, "big") == index:
                        (typ, lo, hi), = _boxes(stream, i, j)
                        if typ != b"data" or hi-lo > 128 or _read(stream, lo, 4, hi) != bytes([0, 0, 0, 1]):
                            raise ValueError("Unsupported date encoding")
                        _put(tags, "Keys:CreationDate", _read(stream, lo+8, hi-lo-8, hi).decode("ascii"))
            if "Keys:CreationDate" not in tags:
                raise ValueError("Missing creation date")


def video_tags(path):
    tags = {}
    movies = tracks = 0
    budget = 1024 * 1024
    containers = {b"root": (b"moov",), b"moov": (b"trak", b"udta"),
                  b"trak": (b"mdia", b"udta")}
    headers = {b"mvhd": "QuickTime:CreateDate", b"tkhd": "TrackCreateDate", b"mdhd": "MediaCreateDate"}

    def walk(parent, start, end):
        nonlocal movies, tracks, budget
        for kind, a, b in _boxes(stream, start, end):
            if kind in containers.get(parent, ()):
                if kind == b"moov":
                    movies += 1
                if kind == b"trak":
                    tracks += 1
                walk(kind, a, b)
            elif kind in headers:
                if {b"mvhd": b"moov", b"tkhd": b"trak", b"mdhd": b"mdia"}[kind] != parent:
                    raise ValueError("Unexpected date header")
                version = _read(stream, a, 1, b)[0]
                if version > 1:
                    raise ValueError("Unsupported header")
                seconds = int.from_bytes(_read(stream, a+4, 8 if version else 4, b), "big")
                if seconds:
                    date = datetime(1904, 1, 1) + timedelta(seconds=seconds)
                    key = headers[kind] if kind == b"mvhd" else f"Track{tracks}:{headers[kind]}"
                    _put(tags, key, date.strftime("%Y:%m:%d %H:%M:%S"))
            elif kind == b"meta":
                _apple(stream, a, b, tags)
            elif kind in (b"XMP_", b"uuid"):
                if kind == b"uuid":
                    if _read(stream, a, 16, b).hex() != "be7acfcb97a942e89c71999491e3afac":
                        raise ValueError("Unknown vendor metadata")
                    a += 16
                budget -= b-a
                if budget < 0:
                    raise ValueError("Large metadata")
                xml = _read(stream, a, b-a, b).rstrip(b"\0")
                if b"<!DOCTYPE" in xml:
                    raise ValueError("Unsupported XML")
                for node in ET.fromstring(xml).iter():
                    for key, value in (*node.attrib.items(), (node.tag, node.text)):
                        if key in XMP_DATES:
                            _put(tags, XMP_DATES[key], value)
            elif kind in (b"\xa9day", b"date", b"ID32", b"Exif", b"CNTH", b"FIRM", b"ncdt"):
                raise ValueError("Other date metadata")

    try:
        with path.open("rb") as stream:
            walk(b"root", 0, stream.seek(0, 2))
        return tags if movies == 1 else {}
    except (OSError, ValueError, OverflowError, ET.ParseError, LookupError):
        return {}
