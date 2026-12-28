"""Publish one verified image set to one new branch. No image processing or force pushes."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile

REPOSITORY = "aksenevich2003-prog/bitapple-photos"
REPOSITORY_URL = "https://github.com/" + REPOSITORY + ".git"
BUILD_BRANCH = "build-photo-library-3-framed-20261228"
OUTPUT_BRANCH = "photo-library-3-framed-20261228"
SOURCE_REF = "17b36dea7564bc5e38eccd19811661b87d197abc"
EXPECTED = 4935
RAW_BATCH_LIMIT = 120_000_000
PACK_LIMIT = 150_000_000
CONVERTER_SHA256 = 'a463e2216a22f58140fe41837a1780179761e15acf73e618015e8805e365456b'
CONFIG_SHA256 = '9008d07573363eeba47948249f5603f7e1731841329a480916ee92d7abed3939'
GEOMETRY_SHA256 = '8ed4d4b0f729a6242ed51d790394bac274dda6a3d981934e0fe6cb06e2f7ddc1'
INDEX_SHA256 = '1e8a5629d5946a085a8eb07f6f44c2159e253a9a94a6d745cc1fb6f46c9b87d3'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def guard_environment():
    require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "Unexpected repository")
    require(os.environ.get("GITHUB_REF") == "refs/heads/" + BUILD_BRANCH, "Unexpected build branch")
    require(os.environ.get("GITHUB_EVENT_NAME") == "push", "Only the dedicated push event is allowed")
    require(bool(os.environ.get("GITHUB_TOKEN")), "GitHub token is unavailable")


def git(arguments, directory, *, network=False, stdin=None):
    # Credentials never appear in a URL, command argument, config file or log.
    env = {key: value for key, value in os.environ.items()
           if key not in {"GITHUB_TOKEN", "GH_TOKEN"} and not key.startswith("GIT_CONFIG_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_TRACE="0", GIT_TRACE_CURL="0", GIT_CURL_VERBOSE="0",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    if network:
        auth = base64.b64encode(("x-access-token:" + os.environ["GITHUB_TOKEN"]).encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + auth)
    result = subprocess.run(["git", *arguments], cwd=directory, input=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    # Git stderr is deliberately not echoed: transport failures must not expose auth headers.
    require(result.returncode == 0, f"git {arguments[0]} failed (exit {result.returncode})")
    return result.stdout


def remote_tip(directory):
    raw = git(["ls-remote", "--heads", REPOSITORY_URL, "refs/heads/" + OUTPUT_BRANCH], directory, network=True)
    rows = [row.split() for row in raw.decode().splitlines() if row.strip()]
    require(len(rows) <= 1, "Ambiguous output ref")
    if not rows:
        return None
    require(len(rows[0]) == 2 and rows[0][1] == "refs/heads/" + OUTPUT_BRANCH, "Unexpected remote ref")
    return rows[0][0]


def file_hashes(path):
    size = path.stat().st_size
    digest = hashlib.sha256()
    blob = hashlib.sha1(f"blob {size}\0".encode())
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            blob.update(chunk)
    return size, digest.hexdigest(), blob.hexdigest()


def verify_output(output, index_path, config_path, script_path, geometry_path):
    require(file_hashes(geometry_path)[1] == GEOMETRY_SHA256, "Frozen geometry checksum mismatch")
    require(file_hashes(index_path)[1] == INDEX_SHA256, "Pinned source-index checksum mismatch")
    require(file_hashes(config_path)[1] == CONFIG_SHA256, "Frozen config checksum mismatch")
    require(file_hashes(script_path)[1] == CONVERTER_SHA256, "Frozen converter checksum mismatch")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    index = json.loads(index_path.read_text(encoding="utf-8"))
    source = index.get("source") or {}
    require(source.get("repository") == REPOSITORY and source.get("ref") == SOURCE_REF
            and source.get("directory") == "img", "Unexpected source index")
    names = {}
    for entry in index["images"]:
        path = PurePosixPath(entry["path"])
        require(not path.is_absolute() and ".." not in path.parts and len(path.parts) >= 2
                and path.parts[0] == "img" and path.suffix.lower() in (".jpg", ".jpeg"), "Unsafe indexed path")
        relative = PurePosixPath(*path.parts[1:]).as_posix()
        require(relative not in names, "Duplicate indexed filename")
        names[relative] = entry
    require(len(names) == EXPECTED, "Source index must contain all 4935 names")
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    require(report.get("complete") is True and report.get("expected") == EXPECTED
            and report.get("completed") == EXPECTED and report.get("failed") == 0
            and report.get("missing_outputs") == [] and report.get("errors") == []
            and report.get("config") == config, "Processing is incomplete or has errors")
    rows = [json.loads(line) for line in (output / "journal.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    require(len(rows) == EXPECTED and {row.get("filename") for row in rows} == set(names), "Incomplete output journal")
    actual = {path.relative_to(output).as_posix() for path in output.rglob("*")
              if path.suffix.lower() in (".jpg", ".jpeg")}
    require(actual == set(names), "Output filenames differ from the source index")
    verified = []
    for row in sorted(rows, key=lambda value: value["filename"]):
        name = row["filename"]
        path = output / name
        require(path.is_file() and not path.is_symlink(), "Output must contain regular image files")
        require(row.get("status") == "ok" and row.get("source_git_blob_sha") == names[name]["git_blob_sha"]
                and row.get("source_bytes") == names[name]["size_bytes"], "Source provenance mismatch")
        geometry = row.get("geometry") or {}
        width, height = row.get("source_width"), row.get("source_height")
        require(isinstance(width, int) and isinstance(height, int) and min(width, height) > 0,
                "Missing original image dimensions")
        crop_width, crop_height = round(width * 0.88), round(height * 0.88)
        left, top = (width - crop_width) // 2, (height - crop_height) // 2
        require(config.get("geometry") == {"retained_dimension_fraction": 0.88, "rotation_clockwise_degrees": 1.2}
                and geometry.get("input_width") == width and geometry.get("input_height") == height
                and geometry.get("output_width") == row.get("width") == crop_width
                and geometry.get("output_height") == row.get("height") == crop_height
                and geometry.get("retained_dimension_fraction") == 0.88
                and geometry.get("rotation_clockwise_degrees") == 1.2
                and geometry.get("rotation_resampling") == "BICUBIC"
                and geometry.get("crop_box") == [left, top, left + crop_width, top + crop_height]
                and geometry.get("resize_after_crop") is False
                and geometry.get("verified_source_margin_px") == 2.0,
                "Image does not record the approved framing geometry")
        size, digest, blob = file_hashes(path)
        require(size == row.get("output_bytes") and digest == row.get("output_sha256"), "Output checksum mismatch")
        require(size < RAW_BATCH_LIMIT, "An individual image exceeds the publication batch limit")
        verified.append({"name": name, "path": path, "size": size, "blob": blob})
    return verified


def write_status(repo, state, completed):
    status = {"state": state, "expected": EXPECTED, "completed": completed,
              "source_repository": REPOSITORY, "source_ref": SOURCE_REF,
              "processing_revision": "framing-v2",
              "build_commit": os.environ.get("GITHUB_SHA"),
              "updated_utc": datetime.now(timezone.utc).isoformat()}
    (repo / "STATUS.json").write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def commit(repo, message):
    git(["commit", "--quiet", "-m", message], repo)
    return git(["rev-parse", "HEAD"], repo).decode().strip()


def push_batch(repo, previous):
    require(remote_tip(repo) == previous, "Output ref already exists or changed outside this build")
    current = git(["rev-parse", "HEAD"], repo).decode().strip()
    revisions = current + "\n" + ("^" + previous + "\n" if previous else "")
    pack_size = len(git(["pack-objects", "--stdout", "--revs", "--quiet"], repo, stdin=revisions.encode()))
    require(pack_size < PACK_LIMIT, "Outgoing pack would exceed 150 MB; publication stopped")
    # Normal ref update only. A divergent/concurrently created branch is never overwritten.
    git(["push", "--porcelain", "origin", "HEAD:refs/heads/" + OUTPUT_BRANCH], repo, network=True)
    require(remote_tip(repo) == current, "Remote output ref was not confirmed")
    print(json.dumps({"branch": OUTPUT_BRANCH, "commit": current, "pack_bytes": pack_size}), flush=True)
    return current


def verify_tree(repo, images):
    raw = git(["ls-tree", "-r", "-z", "HEAD", "--", "img"], repo)
    found = {}
    for row in raw.split(b"\0"):
        if not row:
            continue
        details, name = row.split(b"\t", 1)
        mode, kind, blob = details.decode().split()
        require(kind == "blob" and mode == "100644", "Unexpected image tree entry")
        found[name.decode()] = blob
    require(found == {"img/" + image["name"]: image["blob"] for image in images},
            "Committed image tree is not the complete verified 4935-file set")


def publish(args):
    images = verify_output(args.output_dir, args.source_index, args.config, args.source_script, args.geometry_script)
    with tempfile.TemporaryDirectory(prefix="photo-base3-publish-", dir=os.environ["RUNNER_TEMP"]) as folder:
        repo = Path(folder)
        require(remote_tip(repo) is None, "Output branch already exists; refusing to update it")
        git(["init", "--quiet", "--object-format=sha1", "-b", OUTPUT_BRANCH], repo)
        for key, value in {"user.name": "github-actions[bot]", "user.email": "41898282+github-actions[bot]@users.noreply.github.com",
                           "core.hooksPath": os.devnull, "core.autocrlf": "false", "gc.auto": "0"}.items():
            git(["config", key, value], repo)
        git(["remote", "add", "origin", REPOSITORY_URL], repo)
        write_status(repo, "BUILDING", 0)
        (repo / "README.md").write_text("# Photo library 3\n\nBUILDING — incomplete; do not use this branch yet.\n", encoding="utf-8")
        git(["add", "--", "STATUS.json", "README.md"], repo)
        commit(repo, "Start isolated editorial photo library build (BUILDING)")
        previous = push_batch(repo, None)
        completed = 0
        batch, batch_bytes = [], 0

        def flush_batch():
            nonlocal completed, previous, batch, batch_bytes
            if not batch:
                return
            for image in batch:
                target = repo / "img" / image["name"]
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(image["path"], target)
                except OSError:
                    with image["path"].open("rb") as source, target.open("xb") as destination:
                        shutil.copyfileobj(source, destination)
            completed += len(batch)
            write_status(repo, "BUILDING", completed)
            git(["add", "--", "img", "STATUS.json"], repo)
            commit(repo, f"Add editorial images {completed}/{EXPECTED} (BUILDING)")
            previous = push_batch(repo, previous)
            batch, batch_bytes = [], 0

        for image in images:
            if batch_bytes + image["size"] > RAW_BATCH_LIMIT:
                flush_batch()
            batch.append(image)
            batch_bytes += image["size"]
        flush_batch()
        verify_tree(repo, images)
        for source, name in ((args.source_index, "source_index.json"), (args.config, "processing-config.json"),
                             (args.output_dir / "report.json", "report.json"), (args.output_dir / "journal.jsonl", "journal.jsonl")):
            shutil.copyfile(source, repo / name)
        processing = repo / "processing"
        processing.mkdir()
        shutil.copyfile(args.source_script, processing / "framing_batch.py")
        shutil.copyfile(args.geometry_script, processing / "geometry.py")
        write_status(repo, "READY", EXPECTED)
        (repo / "README.md").write_text(
            "# База фотографий №3 — исправленное кадрирование\n\n"
            "READY: все 4935 исходных имён сохранены в папке `img/`.\n\n"
            f"Источник: `{REPOSITORY}`, commit `{SOURCE_REF}`.\n\n"
            "Обработка: поворот 1,2° по часовой стрелке, центральное кадрирование до 88% каждой стороны "
            "(примерно 6% с каждого края), затем фиксированная лёгкая коррекция яркости. "
            "Размеры уменьшаются после кадрирования; обратного увеличения нет. JPEG quality 97. "
            "Цветовой профиль ICC и EXIF сохранены. Прозрачные изображения не принимаются. "
            "Исходные PNG с именами .jpg кодируются в JPEG 4:4:4. Генерации деталей и случайных вариаций нет.\n\n"
            "`source_index.json`, `processing-config.json`, `journal.jsonl` и `report.json` содержат "
            "происхождение, размеры, углы, окна кадрирования, контрольные суммы и полноту обработки. "
            "В `processing/` сохранён фактически использованный обработчик.\n\n"
            "Исходный архив, main и build-ветка этим publisher не изменены.\n",
            encoding="utf-8")
        git(["add", "--", "STATUS.json", "README.md", "source_index.json", "processing-config.json",
             "report.json", "journal.jsonl", "processing"], repo)
        commit(repo, "Verify all 4935 editorial images and mark library READY")
        verify_tree(repo, images)
        previous = push_batch(repo, previous)
        print(json.dumps({"state": "READY", "branch": OUTPUT_BRANCH, "count": EXPECTED, "commit": previous}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-output-absent", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--source-index", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--source-script", type=Path)
    parser.add_argument("--geometry-script", type=Path)
    args = parser.parse_args()
    guard_environment()
    if args.check_output_absent:
        require(remote_tip(Path(os.environ["RUNNER_TEMP"])) is None, "Output branch already exists; stopped")
        print(json.dumps({"output_branch": OUTPUT_BRANCH, "exists": False}))
        return
    require(all((args.output_dir, args.source_index, args.config, args.source_script, args.geometry_script)), "Publication paths are required")
    publish(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"state": "FAILED", "error_type": type(error).__name__, "error": str(error)}), flush=True)
        raise SystemExit(1)
