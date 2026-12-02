"""Extract book-level metadata from an uploaded MP3 or M4B."""

from __future__ import annotations

import json
import logging
import math
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .db import Db
from .storage import StorageBackend

LOGGER = logging.getLogger(__name__)
ARCHIVE = "https://archive.org"
ARCHIVE_HEADERS = {"User-Agent": "ReadsakeIngestion/1.0 (support@readsake.io)"}
MAX_ARCHIVE_COVER_BYTES = 2 * 1024 * 1024


def process_uploaded_audio(
    book_id: str, source_key: str, fmt: str, *, db: Db, storage: StorageBackend, work_dir: Path
) -> dict:
    source = work_dir / f"original.{fmt}"
    storage.download(source_key, str(source))
    demuxer = "mp3" if fmt == "mp3" else "mov"
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", demuxer,
            "-show_entries", "format=duration:format_tags:stream=index:stream_disposition=attached_pic",
            "-of", "json", str(source),
        ],
        capture_output=True, check=True, text=True, timeout=45,
    )
    info = json.loads(probe.stdout)
    media = info.get("format", {})
    tags = {key.casefold(): value.strip() for key, value in media.get("tags", {}).items() if value.strip()}
    # Chapter files generally put the work title in album and the chapter in title.
    title = tags.get("album") or tags.get("title")
    if title and re.fullmatch(r"(?:chapter|part|track)?\s*\d+", title, re.IGNORECASE):
        title = None
    author = tags.get("author") or tags.get("composer") or tags.get("album_artist") or tags.get("artist")
    narrator = tags.get("narrator") or tags.get("performer")
    year = re.match(r"^(\d{4})\b", tags.get("date") or tags.get("year") or "")
    try:
        duration = float(media.get("duration", 0) or 0)
    except ValueError:
        duration = 0
    isbn = re.sub(r"[\s-]", "", tags.get("isbn", ""))
    result = {
        "title": title,
        "author": author,
        "narrator": narrator,
        "publisher": tags.get("publisher"),
        "published_year": int(year[1]) if year else None,
        "isbn13": isbn if re.fullmatch(r"[0-9]{13}", isbn) else None,
        "description": tags.get("description") or tags.get("synopsis"),
        "duration_sec": round(duration) if math.isfinite(duration) and duration > 0 else None,
    }
    archive_item = _librivox_archive_item(tags, title)
    if archive_item is not None:
        identifier, metadata = archive_item
        creator = metadata.get("creator")
        if isinstance(creator, str) and creator.strip():
            result["author"] = creator.strip()
        description = metadata.get("description")
        if not result["description"] and isinstance(description, str):
            result["description"] = description
        result["source_url"] = f"{ARCHIVE}/details/{identifier}"

    cover = work_dir / "cover.jpg"
    artwork = next(
        (stream["index"] for stream in info.get("streams", [])
         if stream.get("disposition", {}).get("attached_pic") == 1),
        None,
    )
    if artwork is not None:
        extraction = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                "-f", demuxer, "-i", str(source), "-map", f"0:{artwork}",
                "-frames:v", "1", "-vf", "scale=w='min(800,iw)':h=-2", str(cover),
            ],
            capture_output=True, timeout=45,
        )
        if extraction.returncode != 0:
            cover.unlink(missing_ok=True)

    if not cover.is_file() and archive_item is not None:
        _download_archive_cover(archive_item[0], cover)

    if cover.is_file() and cover.stat().st_size:
        cover_key = f"books/{book_id}/audio-metadata-v1/cover.jpg"
        storage.upload(str(cover), cover_key, "image/jpeg")
        result.update(cover_key=cover_key, cover_url=f"/covers/books/{book_id}")

    db.mark_audio_metadata_processed(book_id, source_key, result)
    return result


def _librivox_archive_item(tags: dict[str, str], title: str | None) -> tuple[str, dict] | None:
    if not title:
        return None
    for field in ("comment", "purl", "url"):
        try:
            uri = urlsplit(tags.get(field, ""))
        except ValueError:
            continue
        match = re.fullmatch(r"/details/([a-zA-Z0-9_-]+_librivox)/?", uri.path)
        if uri.scheme in {"http", "https"} and uri.netloc in {"archive.org", "www.archive.org"} and match:
            break
    else:
        return None

    identifier = match[1]
    try:
        response = requests.get(
            f"{ARCHIVE}/metadata/{identifier}/metadata",
            headers=ARCHIVE_HEADERS, timeout=(3, 6),
        )
        response.raise_for_status()
        payload = response.json()
        item = payload.get("result") if isinstance(payload, dict) else None
    except (requests.RequestException, ValueError):
        LOGGER.info("LibriVox metadata unavailable for %s", identifier)
        return None
    if not isinstance(item, dict):
        return None
    collection = item.get("collection")
    collections = [collection] if isinstance(collection, str) else collection
    archive_title = item.get("title")
    if not isinstance(collections, list) or "librivoxaudio" not in collections or not isinstance(archive_title, str):
        return None
    if re.findall(r"\w+", archive_title.casefold()) != re.findall(r"\w+", title.casefold()):
        return None
    return identifier, item


def _download_archive_cover(identifier: str, destination: Path) -> None:
    try:
        with requests.get(
            f"{ARCHIVE}/services/img/{identifier}",
            headers=ARCHIVE_HEADERS, timeout=(3, 6), stream=True,
        ) as response:
            response.raise_for_status()
            if response.headers.get("Content-Type", "").split(";")[0] != "image/jpeg":
                return
            body = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                if len(body) + len(chunk) > MAX_ARCHIVE_COVER_BYTES:
                    return
                body.extend(chunk)
            if body.startswith(b"\xff\xd8\xff") and body.endswith(b"\xff\xd9"):
                destination.write_bytes(body)
    except requests.RequestException:
        LOGGER.info("LibriVox cover unavailable for %s", identifier)
