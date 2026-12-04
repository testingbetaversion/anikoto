"""Reproduce missing-fragment behavior on CLI, base wrapper, and candidate.

Run from a checkout with ``python3 tests/compare_baseline.py``. The upstream
base version is loaded read-only with ``git show``; no live provider is contacted.
"""

from argparse import Namespace
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_reliable_download import FixtureHandler, make_fixture, video_hashes
from anikoto.reliable_download import download_hls

BASE_COMMIT = "feecd909f79eab69ff4fd1ac49cc92160e1e9fe6"


def describe(path):
    return {"published": path.is_file(),
            "frames": len(video_hashes(path)) if path.is_file() else 0}


def main():
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        make_fixture(root)
        expected = len(video_hashes(root / "fixture.m3u8"))
        policy = {"lock": threading.Lock(), "seen": 0, "fail_count": 10000}
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(FixtureHandler, directory=str(root), policy=policy),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/fixture.m3u8"
            cli_path = root / "cli.mp4"
            cli = subprocess.run([
                sys.executable, "-m", "yt_dlp", "--quiet", "--no-warnings",
                "--no-progress", "-N", "10", "-o", str(cli_path), url,
            ], capture_output=True, text=True, timeout=60)

            source = subprocess.run(
                ["git", "show", f"{BASE_COMMIT}:anikoto/anikoto.py"], cwd=repo,
                capture_output=True, text=True, check=True).stdout
            old = types.ModuleType("anikoto_at_base")
            exec(compile(source, "anikoto_at_base.py", "exec"), old.__dict__)
            old_dir = root / "old"
            old_dir.mkdir()
            args = Namespace(downloader="yt-dlp", debug=False, quality=None)
            previous = Path.cwd()
            try:
                os.chdir(root)  # old wrapper writes its shared "temp" here
                with contextlib.redirect_stdout(io.StringIO()), \
                     contextlib.redirect_stderr(io.StringIO()):
                    old_result = old.download(url, "http://localhost/", str(old_dir),
                                              "Fixture", "Episode", 1, args)
            finally:
                os.chdir(previous)
            old_path = old_dir / "Fixture" / "Fixture E1 Episode.mp4"

            candidate_path = root / "candidate.mp4"
            candidate_result = download_hls(
                url, {"quiet": True, "noprogress": True, "no_warnings": True},
                candidate_path, connections=10, adaptive=False)
            print(json.dumps({
                "expected_frames": expected,
                "cli": {"exit": cli.returncode, **describe(cli_path)},
                "base_wrapper": {"return": old_result, **describe(old_path)},
                "candidate": {"return": candidate_result, **describe(candidate_path)},
            }, indent=2))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
