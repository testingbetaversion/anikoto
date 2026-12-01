"""Controlled localhost benchmark: python3 tests/benchmark_hls.py.

Requires FFmpeg and yt-dlp. Prints seconds and exact frame continuity for
three fresh downloads at each requested fragment concurrency level.
"""

from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
import json
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_reliable_download import FixtureHandler, make_fixture, video_hashes
from anikoto.reliable_download import download_hls, validate_mp4


def main():
    with tempfile.TemporaryDirectory() as root:
        root = Path(root)
        fixture = root / "fixture"
        fixture.mkdir()
        make_fixture(fixture)
        expected = video_hashes(fixture / "fixture.m3u8")
        policy = {"lock": threading.Lock(), "seen": 0, "fail_count": 0}
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(FixtureHandler, directory=str(fixture), policy=policy),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/fixture.m3u8"
            rows = []
            for connections in (1, 2, 4, 8, 10):
                for trial in range(1, 4):
                    output = root / f"result-{connections}-{trial}.mp4"
                    start = time.perf_counter()
                    success = download_hls(
                        url, {"quiet": True, "noprogress": True, "no_warnings": True},
                        output, connections=connections, adaptive=False)
                    elapsed = time.perf_counter() - start
                    rows.append({
                        "connections": connections, "trial": trial,
                        "seconds": round(elapsed, 3), "success": success,
                        "valid": validate_mp4(output) if success else False,
                        "frames": len(video_hashes(output)) if success else 0,
                        "markers_match": video_hashes(output) == expected if success else False,
                    })
            print(json.dumps({"expected_frames": len(expected), "results": rows}, indent=2))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
