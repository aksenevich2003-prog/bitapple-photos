"""Fixed editorial crop, clockwise rotation and mild lighting. No network or randomization."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path, PurePosixPath

from PIL import Image, JpegImagePlugin
from geometry import apply_geometry


def tone_lut(points):
    points = [tuple(map(int, pair)) for pair in points]
    if points[0] != (0, 0) or points[-1] != (255, 255):
        raise ValueError("Curve endpoints must remain 0 and 255")
    if any(x1 >= x2 or y1 > y2 for (x1, y1), (x2, y2) in zip(points, points[1:])):
        raise ValueError("Curve must be monotonic")
    lut = []
    for value in range(256):
        x1, y1, x2, y2 = next((x1, y1, x2, y2) for (x1, y1), (x2, y2)
                              in zip(points, points[1:]) if x1 <= value <= x2)
        lut.append(round(y1 + (value - x1) * (y2 - y1) / (x2 - x1)))
    if any(not 0 <= target - source <= 3 for source, target in enumerate(lut)):
        raise ValueError("This preset permits only a lift of 0–3 levels")
    return lut


def adjusted_jpeg(raw, config):
    """Transform original pixels once; preserve ICC/EXIF and return exact geometry."""
    with Image.open(BytesIO(raw)) as source:
        if source.format not in ("JPEG", "PNG") or source.mode not in ("RGB", "L"):
            raise ValueError("Only opaque RGB/L JPEG or PNG is supported; no implicit color conversion")
        if source.format == "PNG" and "transparency" in source.info:
            raise ValueError("PNG transparency is unsupported; no background is added")
        source.load()
        info, source_size, mode = dict(source.info), source.size, source.mode
        source_format = source.format
        geometry_config = config["geometry"]
        framed, geometry = apply_geometry(
            source,
            retained_fraction=float(geometry_config["retained_dimension_fraction"]),
            clockwise_degrees=float(geometry_config["rotation_clockwise_degrees"]),
        )
        output_size = framed.size
        lut = tone_lut(config["tone_curve"])
        try:
            edited = framed.point(lut * (3 if mode == "RGB" else 1))
        finally:
            framed.close()
        options = {"quality": int(config["jpeg_quality"]), "optimize": False,
                   "progressive": bool(info.get("progressive")),
                   "subsampling": JpegImagePlugin.get_sampling(source) if source_format == "JPEG" else 0}
        for key in ("icc_profile", "exif", "dpi"):
            if key in info:
                options[key] = info[key]
        buffer = BytesIO()
        try:
            edited.save(buffer, format="JPEG", **options)
        finally:
            edited.close()
    result = buffer.getvalue()
    with Image.open(BytesIO(result)) as check:
        if check.size != output_size or check.mode != mode:
            raise ValueError("Output differs from the approved crop geometry or color mode")
        if any(check.info.get(key) != info.get(key) for key in ("icc_profile", "exif")):
            raise ValueError("ICC/EXIF metadata was not preserved")
    return result, {"width": output_size[0], "height": output_size[1],
                    "source_width": source_size[0], "source_height": source_size[1],
                    "mode": mode, "geometry": geometry,
                    "source_format": source_format, "output_format": "JPEG",
                    "format_converted": source_format != "JPEG"}


def separate_paths(source, output):
    source, output = source.resolve(), output.resolve()
    if source == output or source in output.parents or output in source.parents:
        raise ValueError("Source and output must be separate, non-nested directories")
    return source, output


def indexed_sources(index, config):
    metadata = index.get("source") or {}
    if (metadata.get("repository") != config["source_repository"]
            or metadata.get("ref") != config["source_commit"] or metadata.get("directory") != "img"):
        raise ValueError("Source index belongs to a different repository/ref/directory")
    expected = {}
    for entry in index["images"]:
        path = PurePosixPath(entry["path"])
        if path.is_absolute() or ".." in path.parts or len(path.parts) < 2 or path.parts[0] != "img":
            raise ValueError("Unsafe source-index path")
        relative = PurePosixPath(*path.parts[1:]).as_posix()
        if relative in expected:
            raise ValueError("Duplicate source-index filename")
        expected[relative] = entry
    if len(expected) != int(config["expected_jpegs"]):
        raise ValueError("Source-index count mismatch")
    return expected


def run_batch(source, output, config, index):
    source, output = separate_paths(source, output)
    if not source.is_dir():
        raise ValueError("Source directory does not exist")
    paths = sorted(path for path in source.rglob("*") if path.suffix.lower() in (".jpg", ".jpeg"))
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise ValueError("Source JPEG entries must be regular files, not symlinks")
    if len(paths) != int(config["expected_jpegs"]):
        raise ValueError(f"Source count mismatch: expected {config['expected_jpegs']}, found {len(paths)}")
    indexed = indexed_sources(index, config)
    if {path.relative_to(source).as_posix() for path in paths} != set(indexed):
        raise ValueError("Source filenames differ from the complete pinned index")
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be empty; existing results are never overwritten")
    output.mkdir(parents=True, exist_ok=True)
    tone_lut(config["tone_curve"])
    if not 95 <= int(config["jpeg_quality"]) <= 100:
        raise ValueError("JPEG quality must be between 95 and 100")
    successful, errors = [], []

    def process(path):
        relative = path.relative_to(source)
        record = {"filename": relative.as_posix()}
        try:
            raw = path.read_bytes()
            record.update(source_sha256=hashlib.sha256(raw).hexdigest(), source_bytes=len(raw))
            expected = indexed[relative.as_posix()]
            blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            if len(raw) != expected["size_bytes"] or blob != expected["git_blob_sha"]:
                raise ValueError("Source bytes do not match the pinned Git blob")
            record["source_git_blob_sha"] = blob
            rendered, dimensions = adjusted_jpeg(raw, config)
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive creation: the input and any existing file are never overwritten.
            with target.open("xb") as stream:
                stream.write(rendered)
            record.update(status="ok", output_sha256=hashlib.sha256(rendered).hexdigest(),
                          output_bytes=len(rendered), **dimensions)
        except Exception as error:
            record.update(status="error", error=f"{type(error).__name__}: {error}")
        return record

    started = datetime.now(timezone.utc).isoformat()
    with (output / "journal.jsonl").open("x", encoding="utf-8") as journal:
        with ThreadPoolExecutor(max_workers=max(1, min(8, int(config.get("workers", 4))))) as workers:
            for record in workers.map(process, paths):
                journal.write(json.dumps(record, ensure_ascii=False) + "\n")
                journal.flush()
                (successful if record["status"] == "ok" else errors).append(record["filename"] if record["status"] == "ok" else record)
    expected = {path.relative_to(source).as_posix() for path in paths}
    missing = sorted(expected - set(successful))
    report = {"started_utc": started, "finished_utc": datetime.now(timezone.utc).isoformat(),
              "config": config, "expected": len(expected), "completed": len(successful),
              "failed": len(errors), "complete": not missing and not errors,
              "missing_outputs": missing, "errors": errors,
              "source_ref_note": "Paths and source Git blob IDs are checked against the supplied pinned index; no network verification is performed."}
    with (output / "report.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    return report


def self_test(config):
    """Eight small checks using synthetic pixel arrays only; no source photos or output files."""
    lut = tone_lut(config["tone_curve"])
    assert len(lut) == 256 and lut == sorted(lut) and lut[0] == 0 and lut[-1] == 255
    assert max(target - source for source, target in enumerate(lut)) == 3
    pixels = bytes(v for y in range(120) for x in range(160) for v in (x % 256, y % 256, (x + y) % 256))
    synthetic = Image.frombytes("RGB", (160, 120), pixels)
    exif = Image.Exif(); exif[274] = 6
    buffer = BytesIO()
    synthetic.save(buffer, "JPEG", quality=98, subsampling=2, exif=exif,
                   icc_profile=b"synthetic-profile-preservation-test")
    raw = buffer.getvalue(); before = hashlib.sha256(raw).hexdigest()
    result, dimensions = adjusted_jpeg(raw, config)
    assert {key: dimensions[key] for key in ("width", "height", "mode")} == {"width": 141, "height": 106, "mode": "RGB"}
    with Image.open(BytesIO(result)) as check:
        assert check.getexif()[274] == 6 and check.info["icc_profile"] == b"synthetic-profile-preservation-test"
    assert hashlib.sha256(raw).hexdigest() == before and adjusted_jpeg(raw, config)[0] == result
    try:
        separate_paths(Path("/synthetic/source"), Path("/synthetic/source/output"))
    except ValueError:
        pass
    else:
        raise AssertionError("Nested output was allowed")
    tiny_config = dict(config, expected_jpegs=2)
    index = {"source": {"repository": config["source_repository"], "ref": config["source_commit"], "directory": "img"},
             "images": [{"path": "img/a.jpg"}, {"path": "img/nested/b.jpg"}]}
    assert set(indexed_sources(index, tiny_config)) == {"a.jpg", "nested/b.jpg"}
    index["images"][1]["path"] = "img/a.jpg"
    try:
        indexed_sources(index, tiny_config)
    except ValueError:
        pass
    else:
        raise AssertionError("Duplicate source-index filename was accepted")
    cmyk = BytesIO(); Image.new("CMYK", (2, 2)).save(cmyk, "JPEG")
    try:
        adjusted_jpeg(cmyk.getvalue(), config)
    except ValueError:
        pass
    else:
        raise AssertionError("Unsupported color conversion was allowed")
    png = BytesIO()
    synthetic.save(png, "PNG", exif=exif, icc_profile=b"synthetic-png-profile-test")
    converted, metadata = adjusted_jpeg(png.getvalue(), config)
    assert metadata["source_format"] == "PNG" and metadata["output_format"] == "JPEG" and metadata["format_converted"]
    with Image.open(BytesIO(converted)) as check:
        assert check.format == "JPEG" and check.size == (141, 106) and check.mode == "RGB"
        assert check.info["icc_profile"] == b"synthetic-png-profile-test" and check.getexif()[274] == 6
        assert JpegImagePlugin.get_sampling(check) == 0
    transparent = BytesIO()
    synthetic.save(transparent, "PNG", transparency=(0, 0, 0))
    try:
        adjusted_jpeg(transparent.getvalue(), config)
    except ValueError as error:
        assert "transparency" in str(error)
    else:
        raise AssertionError("Transparent PNG was accepted")
    return {"synthetic_checks": 8, "status": "passed", "real_photos_processed": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--source-index", type=Path, help="Existing source_index.json for the pinned img tree")
    parser.add_argument("--apply", action="store_true", help="Run only after explicit choice of script processing")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if args.self_test:
        print(json.dumps(self_test(config)))
        return 0
    if not args.apply or args.source_dir is None or args.output_dir is None or args.source_index is None:
        parser.error("Processing is off. After approval, supply --apply, --source-dir, --output-dir and --source-index.")
    report = run_batch(args.source_dir, args.output_dir, config,
                       json.loads(args.source_index.read_text(encoding="utf-8")))
    print(json.dumps({key: report[key] for key in ("expected", "completed", "failed", "complete")}))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
