"""Compare clean scans, verified imports and cleanup against the v1.5.4 Git tag."""
import hashlib
import json
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
RAW = ["CanonRaw.cr3", "DNG.dng", "Nikon.nef"]
MOV = ["QuickTime.mov"]


def measure(modules, base):
    sys.path.insert(0, str(modules))
    sys._MEIPASS = str(ROOT)
    import copyer_core as core
    import copyer_metadata as meta
    native = meta.read_native_date

    def delayed(*args):
        time.sleep(.002)
        return native(*args)

    def scan(folder):
        return core.scan(str(folder), core.RAW_EXTENSIONS | core.VIDEO_EXTENSIONS | core.PHOTO_EXTENSIONS)

    times, signatures = {}, {}
    for name in ["raw", "mov", "mixed", "delay"]:
        folder = base / ("raw" if name == "delay" else name)
        meta.read_native_date = delayed if name == "delay" else native
        for n in ([0, 1, 2, 4, 8] if modules == ROOT and name in ("raw", "delay") else [0]):
            meta.SCAN_WORKERS = n
            start = time.perf_counter()
            result = scan(folder)
            times[name+str(n)] = time.perf_counter()-start
            assert not result.issues and len(result.files) == 300
            data = sorted((f.path.name, f.date_text, f.date_source, f.date_detail) for f in result.files)
            signature = hashlib.sha256(repr(data).encode()).hexdigest()
            assert signatures.setdefault(name, signature) == signature
    meta.read_native_date = native
    meta.SCAN_WORKERS = 0
    for name, count, size in [("small", 150, 6188), ("large", 12, 16*1024**2)]:
        with tempfile.TemporaryDirectory(dir=base) as temp:
            source = Path(temp)/"src"
            source.mkdir()
            data = (ROOT/"tests/fixtures/exiftool/Nikon.nef").read_bytes().ljust(size, b"x")
            digest = hashlib.sha256(data).hexdigest()
            for i in range(count):
                (source/f"{i}.nef").write_bytes(data)
            scanned = scan(source)
            job = core.build_job(scanned, str(Path(temp)/"out"), {f.path for f in scanned.files}, {})
            start = time.perf_counter()
            result = core.run_import(job)
            times[name] = time.perf_counter()-start
            assert len(result.files) == count and all(f.status == "copied" and f.verified_sha256 == digest for f in result.files)
            start = time.perf_counter()
            cleaned = core.run_cleanup(job, result.files)
            times[name+"Cleanup"] = time.perf_counter()-start
            assert len(cleaned.deleted) == count
    print(json.dumps([times, signatures]))


def main():
    with tempfile.TemporaryDirectory(prefix="copyer-perf-") as temp:
        base = Path(temp)
        old = base/"old"
        old.mkdir()
        for file in ("copyer_core.py", "copyer_metadata.py", "copyer_native_dates.py"):
            (old/file).write_bytes(subprocess.check_output(["git", "show", "v1.5.4:"+file], cwd=ROOT))
        for name, fixtures in [("raw", RAW), ("mov", MOV), ("mixed", RAW+MOV+["QuickTime.heic"])]:
            folder = base/name
            folder.mkdir()
            for i in range(300):
                fixture = fixtures[i % len(fixtures)]
                shutil.copyfile(ROOT/"tests/fixtures/exiftool"/fixture, folder/(str(i)+Path(fixture).suffix))
        runs = {old: [], ROOT: []}
        reference = None
        for _ in range(3):
            for modules, results in runs.items():
                times, signatures = json.loads(subprocess.check_output([sys.executable, "-B", __file__, modules, base]))
                reference = reference or signatures
                assert reference == signatures
                results.append(times)
        for modules, results in runs.items():
            print(modules.name, {k: round(median(r[k] for r in results), 4) for k in results[0]})


if __name__ == "__main__":
    if len(sys.argv) == 3:
        measure(*map(Path, sys.argv[1:]))
    else:
        main()
