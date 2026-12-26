"""Read capture dates directly and batch files that need ExifTool."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copyer_video_dates import video_tags
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
from threading import Event, Thread
import time

from PIL import Image

from copyer_native_dates import HEIF, JPEG, read_original_date_fields

RAW_FORMATS = {
    "Canon": (".crw", ".cr2", ".cr3"),
    "Nikon": (".nef", ".nrw"),
    "Sony": (".arw", ".srf", ".sr2"),
    "Fujifilm": (".raf",),
    "OM SYSTEM / Olympus": (".orf",),
    "Panasonic": (".rw2", ".raw"),
    "Pentax": (".pef",),
    "Samsung": (".srw",),
    "Hasselblad": (".3fr", ".fff"),
    "Leica": (".rwl",),
    "Sigma": (".x3f",),
    "Minolta": (".mrw",),
    "Phase One / Leaf": (".iiq", ".mos"),
    "Kodak": (".dcr", ".kdc", ".k25"),
    "通用 DNG（含 DJI / Apple ProRAW）": (".dng",),
}
RAW_EXTENSIONS = frozenset(ext for group in RAW_FORMATS.values() for ext in group)
JPEG_EXTENSIONS = JPEG
PHOTO_EXTENSIONS = JPEG_EXTENSIONS | HEIF
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v"})


class Cancelled(Exception):
    pass


class MetadataError(Exception):
    pass


@dataclass(frozen=True)
class CaptureDate:
    value: datetime | None
    source: str
    detail: str = ""


def parse_datetime(value) -> datetime | None:
    if not isinstance(value, (str, bytes)):
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="replace")
    text = value.strip("\x00 \t\r\n")
    text = re.sub(r"^(\d{4}):(\d{2}):(\d{2})", r"\1-\2-\3", text)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?", text):
        return None
    try:
        result = datetime.fromisoformat(text)
        if result.year <= 1904 or result.replace(tzinfo=None) == datetime(1970, 1, 1):
            return None
        return result
    except ValueError:
        return None


def choose_capture_date(tags: dict, *, video: bool, quicktime_utc: bool = True) -> CaptureDate:
    """Prefer original shooting dates, then content creation; never filesystem tags."""
    candidates = [
        ("Composite:SubSecDateTimeOriginal", "EXIF 拍摄时间"),
        ("ExifIFD:DateTimeOriginal", "EXIF 拍摄时间"),
        ("IFD0:DateTimeOriginal", "EXIF 拍摄时间"),
        ("XMP-exif:DateTimeOriginal", "XMP 拍摄时间"),
        ("Keys:CreationDate", "视频拍摄时间" if video else "照片拍摄时间"),
        ("UserData:DateTimeOriginal", "视频拍摄时间"),
        ("QuickTime:DateTimeOriginal", "视频拍摄时间"),
        ("XMP-photoshop:DateCreated", "XMP 拍摄时间"),
        ("XMP-xmp:CreateDate", "XMP 创建时间"),
        ("Composite:SubSecCreateDate", "EXIF 数字化时间"),
        ("ExifIFD:CreateDate", "EXIF 数字化时间"),
        ("Canon:DateTimeOriginal", "相机拍摄时间"),
    ]
    # MakerNote formats such as X3F/MRW/IIQ can expose their own original date.
    for key in tags:
        if key.rsplit(":", 1)[-1] == "DateTimeOriginal" and key not in {item[0] for item in candidates}:
            candidates.insert(3, (key, "相机拍摄时间"))
    if video:
        candidates.append(("QuickTime:CreateDate", "视频创建时间"))
        for suffix in ("MediaCreateDate", "TrackCreateDate"):
            candidates.extend((key, "视频轨道创建时间") for key in sorted(tags) if key.endswith(":" + suffix))
    else:
        # Older RAWs can store capture date as IFD0/XMP creation information.
        candidates.extend((key, "相机创建时间") for key in tags
                          if key.endswith(":CreateDate") and not key.startswith(("File:", "System:", "QuickTime:")))
        candidates.append(("IFD0:ModifyDate", "EXIF 图像时间"))
    for key, label in candidates:
        parsed = parse_datetime(tags.get(key))
        if parsed is None:
            continue
        note = ""
        if video and (key == "QuickTime:CreateDate" or key.endswith((":TrackCreateDate", ":MediaCreateDate"))):
            if parsed.tzinfo is None and quicktime_utc:
                parsed = parsed.replace(tzinfo=timezone.utc).astimezone()
                note = "；按 UTC 转为本机时区"
            elif parsed.tzinfo is None:
                note = "；按设备原值（未标注时区）"
        return CaptureDate(parsed, label, f"{key} = {tags[key]}{note}\n归档时间：{parsed.isoformat(sep=' ')}")
    error = tags.get("ExifTool:Error") or tags.get("Error")
    return CaptureDate(None, "文件修改时间（读取失败）" if error else "文件修改时间（无拍摄日期）",
                       str(error) if error else "文件未提供有效的拍摄或内容创建日期。")


SCAN_WORKERS = 0


def read_native_date(path: Path, quicktime_utc=True) -> CaptureDate | None:
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        tags = video_tags(path)
        if not tags or any(parse_datetime(value) is None for value in tags.values()):
            return None
        return choose_capture_date(tags, video=True, quicktime_utc=quicktime_utc)
    fields = read_original_date_fields(path)
    if fields is None:
        return None
    group, original, subsecond, offset = fields
    if not re.fullmatch(r"[0-9]{4}:[0-9]{2}:[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", original):
        return None
    if ((subsecond and not re.fullmatch(r"[0-9]{1,9}", subsecond))
            or (offset and not re.fullmatch(r"[+-](?:0[0-9]|1[0-4]):[0-5][0-9]", offset))):
        return None
    tags = {f"{group}:DateTimeOriginal": original}
    if subsecond or offset:
        fraction = f".{subsecond}" if subsecond else ""
        tags["Composite:SubSecDateTimeOriginal"] = original + fraction + offset
    captured = choose_capture_date(tags, video=False)
    return captured if captured.value is not None else None


def read_jpeg_date(path: Path) -> CaptureDate:
    """Fallback when the optional development runtime is unavailable."""
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            details = exif.get_ifd(34665) if 34665 in exif else {}
            for tag, label in ((36867, "EXIF 拍摄时间"), (36868, "EXIF 数字化时间"), (306, "EXIF 图像时间")):
                value = details.get(tag) or exif.get(tag)
                parsed = parse_datetime(value)
                if parsed:
                    return CaptureDate(parsed, label, f"EXIF {tag} = {value}")
    except (OSError, ValueError, TypeError, KeyError, OverflowError, SyntaxError, Image.DecompressionBombError):
        pass
    return CaptureDate(None, "文件修改时间（无拍摄日期）")


def runtime_command() -> list[str]:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    folder = root / ("exiftool" if getattr(sys, "frozen", False) else "vendor/exiftool") / "exiftool_files"
    perl, script = folder / "perl.exe", folder / "exiftool.pl"
    if not perl.is_file() or not script.is_file():
        raise MetadataError("拍摄时间读取组件缺失，请重新完整解压 Copyer。")
    # Invoke Perl directly so cancellation terminates the actual reader, not a launcher.
    return [str(perl), "-I" + str(folder / "lib"), str(script)]


class MetadataReader:
    def __init__(self, cancel: Event | None = None, *, timeout: float = 15, quicktime_utc: bool = True,
                 command: list[str] | None = None, cache: dict | None = None,
                 source_identity: tuple[int, int] | None = None):
        self.cancel = cancel or Event()
        self.timeout, self.quicktime_utc = timeout, quicktime_utc
        self.command = command
        self.pool = None
        self.workers = SCAN_WORKERS
        self.process = None
        self.thread = None
        self.messages = Queue()
        self.sequence = 0
        self.fatal_error = ""
        self.prefetched = {}
        self.cache = cache if cache is not None else {}
        self.source_identity = source_identity

    def cache_key(self, info: os.stat_result):
        return (self.source_identity, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                info.st_ctime_ns, self.quicktime_utc)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _check_cancel(self):
        if self.cancel.is_set():
            self.close()
            raise Cancelled()

    def _start(self):
        self._check_cancel()
        if self.fatal_error:
            raise MetadataError(self.fatal_error)
        if self.process is not None:
            return
        try:
            command = self.command if self.command is not None else runtime_command()
            environment = os.environ.copy()
            for key in ("PERL5OPT", "PERL5LIB", "PERLLIB"):
                environment.pop(key, None)
            environment["LC_ALL"] = "C"
            self.process = subprocess.Popen(command + ["-config", "", "-stay_open", "True", "-@", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0, env=environment)
        except (OSError, MetadataError) as exc:
            self.fatal_error = str(exc)
            raise MetadataError(self.fatal_error) from exc
        self.messages = Queue()
        stream, messages = self.process.stdout, self.messages
        def receive():
            try:
                for line in iter(stream.readline, b""):
                    messages.put(line)
            finally:
                messages.put(None)
        self.thread = Thread(target=receive, daemon=True, name="Copyer metadata reader")
        self.thread.start()

    def tags(self, path: Path) -> dict:
        return self.tags_many([path])[0]

    def tags_many(self, paths: list[Path]) -> list[dict]:
        self._start()
        filenames = [str(path.absolute()) for path in paths]
        if any("\n" in filename or "\r" in filename for filename in filenames):
            raise MetadataError("文件名含换行，无法读取元数据。")
        self.sequence += 1
        marker = f"{{ready{self.sequence}}}".encode("ascii")
        arguments = ["-j", "-G1", "-a", "-s", "-charset", "filename=UTF8", "-api", "QuickTimeUTC=0",
            "-api", "LargeFileSupport=1", "-api", "IgnoreTags=all",
            "-SubSecTimeOriginal", "-SubSecTimeDigitized",
            "-DateTimeOriginal", "-CreateDate", "-CreationDate", "-DateCreated",
            "-SubSecDateTimeOriginal", "-SubSecCreateDate", "-OffsetTimeOriginal", "-OffsetTimeDigitized",
            "-TrackCreateDate", "-MediaCreateDate", "-IFD0:ModifyDate", "-FileType", "-Error", "-Warning",
            *filenames, f"-execute{self.sequence}"]
        try:
            self.process.stdin.write(("\n".join(arguments) + "\n").encode("utf-8"))
            self.process.stdin.flush()
            deadline = time.monotonic() + self.timeout
            chunks, length = [], 0
            while True:
                self._check_cancel()
                if time.monotonic() >= deadline:
                    raise MetadataError("拍摄时间读取超时；已使用文件修改时间。")
                try:
                    line = self.messages.get(timeout=.05)
                except Empty:
                    continue
                if line is None:
                    raise MetadataError("拍摄时间读取器异常退出。")
                if line.strip() == marker:
                    break
                length += len(line)
                if length > 2 * 1024 * 1024 * len(paths):
                    raise MetadataError("元数据输出过大。")
                chunks.append(line)
            result = json.loads(b"".join(chunks).decode("utf-8-sig"))
            if (not isinstance(result, list) or len(result) != len(paths)
                    or any(not isinstance(item, dict) for item in result)):
                raise MetadataError("拍摄时间读取器返回了无效结果。")
            # Do not rely on response order to assign one photo's date to another.
            by_path = {os.path.normcase(os.path.normpath(item.get('SourceFile', ''))): item for item in result}
            if set(by_path) != {os.path.normcase(filename) for filename in filenames}:
                raise MetadataError("拍摄时间读取器返回了不匹配的文件路径。")
            return [by_path[os.path.normcase(filename)] for filename in filenames]
        except (OSError, UnicodeError, ValueError, MetadataError) as exc:
            self.close()
            raise MetadataError(str(exc)) from exc

    def read(self, path: Path, info: os.stat_result | None = None) -> CaptureDate:
        self._check_cancel()
        try:
            key = self.cache_key(info if info is not None else path.stat())
        except OSError:
            key = None
        existing = self.cache.get(path)
        if existing is not None and existing[0] == key:
            return existing[1]
        cached = self.prefetched.pop(path, None)
        if cached is not None and cached[0] == key:
            return self.remember(path, key, cached[1])
        native = read_native_date(path, self.quicktime_utc)
        if native is not None:
            return self.remember(path, key, native)
        try:
            return self.remember(path, key, self.capture_tags(path, self.tags(path)))
        except MetadataError as exc:
            if path.suffix.lower() in JPEG_EXTENSIONS:
                fallback = read_jpeg_date(path)
                if fallback.value:
                    return fallback
            return CaptureDate(None, "文件修改时间（读取失败）", str(exc))

    def remember(self, path, key, value):
        if key is not None and '读取失败' not in value.source:
            if len(self.cache) >= 20000:
                self.cache.pop(next(iter(self.cache)))
            self.cache[path] = (key, value)
        return value

    def capture_tags(self, path: Path, tags: dict) -> CaptureDate:
        supported_types = {ext[1:].upper() for ext in RAW_EXTENSIONS | PHOTO_EXTENSIONS | VIDEO_EXTENSIONS} | {"TIFF"}
        detected = tags.get("File:FileType")
        if detected and detected not in supported_types:
            return CaptureDate(None, "文件修改时间（读取失败）", f"扩展名与文件内容不符：读取器识别为 {detected}。")
        return choose_capture_date(tags, video=path.suffix.lower() in VIDEO_EXTENSIONS,
                                   quicktime_utc=self.quicktime_utc)

    def prefetch(self, paths: list[Path], stats: dict[Path, os.stat_result] | None = None) -> None:
        """Read native dates first, then send only unresolved files to ExifTool."""
        self.prefetched.clear()
        pending = {}
        snapshots = {}
        for path in paths:
            self._check_cancel()
            try:
                key = self.cache_key(stats[path] if stats is not None else path.stat())
            except OSError:
                continue
            existing = self.cache.get(path)
            if existing is not None and existing[0] == key:
                continue
            pending[path] = key
        if not pending:
            return

        def read_chunk(chunk):
            values = []
            for path in chunk:
                if self.cancel.is_set():
                    raise Cancelled()
                try:
                    values.append(read_native_date(path, self.quicktime_utc))
                except (OSError, ValueError, OverflowError):
                    values.append(None)
            return values

        paths = list(pending)
        if self.workers > 1 and len(paths) >= 4:
            if self.pool is None:
                self.pool = ThreadPoolExecutor(max_workers=self.workers)
            size = (len(paths) + self.workers - 1) // self.workers
            chunks = [paths[i:i+size] for i in range(0, len(paths), size)]
            dates = [date for group in self.pool.map(read_chunk, chunks) for date in group]
        else:
            started = time.perf_counter()
            dates = read_chunk(paths)
            if not self.workers and len(paths) >= 8:
                self.workers = 4 if time.perf_counter()-started > len(paths)*0.0005 else 1
        for path, native in zip(paths, dates):
            key = pending[path]
            if native is None:
                snapshots[path] = key
            else:
                self.prefetched[path] = (key, native)
        if not snapshots:
            return
        try:
            values = self.tags_many(list(snapshots))
        except MetadataError:
            # Unusual filenames or a damaged batch keep the established per-file
            # fallback and diagnostics; cancellation still propagates immediately.
            return
        for path, tags in zip(snapshots, values):
            self.prefetched[path] = (snapshots[path], self.capture_tags(path, tags))

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(cancel_futures=True)
            self.pool = None
        process, thread = self.process, self.thread
        self.process, self.thread = None, None
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            if thread is not None:
                thread.join(timeout=3)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()
