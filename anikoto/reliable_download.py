"""Isolated, integrity-first yt-dlp downloads.

Each invocation owns its temporary directory.  A failed attempt is never used as
resume input for another invocation, and only a validated MP4 is published.
"""

import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import yt_dlp


def _retry_delay(n):
    return min(0.25 * 2 ** n, 2.0)


def validate_mp4(filename):
    """Check container metadata and decode every stream without transcoding."""
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams",
             "-of", "json", str(filename)],
            capture_output=True, text=True, check=True,
        )
        metadata = json.loads(probe.stdout)
        if not metadata.get("streams") or float(metadata["format"].get("duration", 0)) <= 0:
            return False
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(filename),
             "-map", "0:v?", "-map", "0:a?", "-f", "null", "-"],
            capture_output=True, check=True,
        )
        return True
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        logging.warning("Media validation failed: %s", exc)
        return False


def download_hls(url, options, destination, connections=4, adaptive=True):
    """Download and atomically publish an MP4; return whether it succeeded.

    Strict fragment handling is mandatory: a missing fragment cannot become a
    completed output.  Failed attempts use fresh state and fewer connections.
    """
    destination = Path(destination)
    if connections < 1:
        raise ValueError("connections must be at least 1")
    if destination.exists():
        logging.error("Output already exists; completeness cannot be verified: %s", destination)
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".anikoto-", dir=destination.parent))
    interrupted = False
    try:
        current = connections
        retry_count = 0
        while True:
            attempt = work / f"attempt-{current}"
            attempt.mkdir()
            ydl_options = dict(options)
            ydl_options.update({
                "paths": {"home": str(attempt), "temp": str(attempt)},
                "outtmpl": "download.%(ext)s",
                "external_downloader": {"default": "aria2c", "m3u8": "native", "dash": "native"},
                "concurrent_fragment_downloads": current,
                "skip_unavailable_fragments": False,
                "fragment_retries": 3,
                "file_access_retries": 3,
                "retries": 3,
                "retry_sleep_functions": {
                    "http": _retry_delay,
                    "fragment": _retry_delay,
                    "file_access": _retry_delay,
                },
                "ignoreerrors": False,
                "continuedl": False,
                "overwrites": False,
            })
            logging.info("Downloading with %d fragment connection(s)", current)
            try:
                with yt_dlp.YoutubeDL(ydl_options) as ydl:
                    status = ydl.download([url])
                candidate = attempt / "download.mp4"
                if status == 0 and candidate.is_file() and validate_mp4(candidate):
                    # link() publishes without replacing a file another process created.
                    try:
                        os.link(candidate, destination)
                    except FileExistsError:
                        logging.error("Output appeared during download: %s", destination)
                        return False
                    return True
                logging.error("Download attempt failed validation or returned status %s", status)
            except (yt_dlp.utils.DownloadError, OSError) as exc:
                # yt-dlp messages may contain signed URLs, so log only the type.
                logging.error("yt-dlp download failed (%s)", type(exc).__name__)
            if not adaptive or current == 1:
                return False
            next_connections = max(1, current // 2)
            if next_connections == current:
                next_connections = 1
            logging.warning("Retrying with %d fragment connection(s)", next_connections)
            time.sleep(_retry_delay(retry_count))
            retry_count += 1
            current = next_connections
    except KeyboardInterrupt:
        interrupted = True
        logging.warning("Interrupted; isolated work files retained at %s", work)
        raise
    finally:
        if not interrupted:
            shutil.rmtree(work)
