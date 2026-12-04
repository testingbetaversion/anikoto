"""Offline regression tests. Run with ``python3 -m unittest discover -s tests``."""

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import importlib.metadata
import io
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from anikoto.anikoto import main, subtitles
from anikoto.reliable_download import download_hls, validate_mp4


def make_fixture(directory):
    """Five two-second segments with time-varying video and a continuous tone."""
    manifest = directory / "fixture.m3u8"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=128x72:rate=25", "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=44100", "-t", "10",
        "-c:v", "mpeg2video", "-g", "50", "-c:a", "aac", "-f", "hls",
        "-hls_time", "2", "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(directory / "segment-%02d.ts"),
        str(manifest),
    ], check=True)
    return manifest


def video_hashes(filename):
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(filename),
        "-map", "0:v:0", "-f", "framemd5", "-",
    ], capture_output=True, text=True, check=True)
    return [line.split(", ")[-1] for line in result.stdout.splitlines()
            if line and not line.startswith("#")]


class FixtureHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, directory=None, policy=None, **kwargs):
        self.policy = policy
        super().__init__(*args, directory=directory, **kwargs)

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("segment-02.ts"):
            with self.policy["lock"]:
                self.policy["seen"] += 1
                fail = self.policy["seen"] <= self.policy["fail_count"]
            if fail:
                self.send_error(503)
                return
        super().do_GET()


class ReliableDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_dir = tempfile.TemporaryDirectory()
        cls.fixture = Path(cls.fixture_dir.name)
        make_fixture(cls.fixture)
        cls.expected_hashes = video_hashes(cls.fixture / "fixture.m3u8")

    @classmethod
    def tearDownClass(cls):
        cls.fixture_dir.cleanup()

    def setUp(self):
        self.outputs = tempfile.TemporaryDirectory()
        self.addCleanup(self.outputs.cleanup)
        self.policy = {"lock": threading.Lock(), "seen": 0, "fail_count": 0}
        handler = partial(FixtureHandler, directory=str(self.fixture), policy=self.policy)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/fixture.m3u8"
        self.output = Path(self.outputs.name) / "output.mp4"

    def download(self, connections=4, adaptive=False, output=None):
        return download_hls(self.url, {"quiet": True, "no_warnings": True, "noprogress": True,
                                       "socket_timeout": 5}, output or self.output,
                            connections=connections, adaptive=adaptive)

    def test_complete_fixture_has_all_frames(self):
        self.assertTrue(self.download())
        self.assertTrue(validate_mp4(self.output))
        self.assertEqual(video_hashes(self.output), self.expected_hashes)
        self.assertEqual(len(self.expected_hashes), 250)

    def test_transient_segment_error_recovers(self):
        self.policy["fail_count"] = 1
        self.assertTrue(self.download())
        self.assertEqual(video_hashes(self.output), self.expected_hashes)
        self.assertGreaterEqual(self.policy["seen"], 2)

    def test_permanent_missing_segment_never_publishes(self):
        self.policy["fail_count"] = 1000
        self.assertFalse(self.download())
        self.assertFalse(self.output.exists())

    def test_adaptive_retry_uses_fresh_directory(self):
        self.policy["fail_count"] = 4  # exhaust first attempt, recover on second
        self.assertTrue(self.download(connections=4, adaptive=True))
        self.assertEqual(video_hashes(self.output), self.expected_hashes)
        self.assertFalse(list(self.output.parent.glob(".anikoto-*")))

    def test_existing_output_is_preserved(self):
        self.output.write_bytes(b"corrupt user file")
        self.assertFalse(self.download())
        self.assertEqual(self.output.read_bytes(), b"corrupt user file")

    def test_parallel_downloads_have_independent_state(self):
        other = self.output.with_name("other.mp4")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda target: self.download(output=target),
                                    (self.output, other)))
        self.assertEqual(results, [True, True])
        self.assertEqual(video_hashes(self.output), self.expected_hashes)
        self.assertEqual(video_hashes(other), self.expected_hashes)

    def test_nonzero_yt_dlp_status_is_failure(self):
        class FakeYDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def download(self, urls):
                Path(self.options["paths"]["home"], "download.mp4").write_bytes(b"fake")
                return 1

        with patch("anikoto.reliable_download.yt_dlp.YoutubeDL", FakeYDL):
            self.assertFalse(self.download())
        self.assertFalse(self.output.exists())

    def test_local_fragment_disappearance_fails_closed(self):
        from yt_dlp.downloader.fragment import FragmentFD

        original = FragmentFD._read_fragment
        triggered = [False]

        def disappear(fd, ctx):
            if not triggered[0]:
                triggered[0] = True
                raise FileNotFoundError("injected missing fragment")
            return original(fd, ctx)

        with patch.object(FragmentFD, "_read_fragment", disappear):
            self.assertFalse(self.download())
        self.assertTrue(triggered[0])
        self.assertFalse(self.output.exists())

    def test_postprocessing_or_validation_failure_does_not_publish(self):
        with patch("anikoto.reliable_download.validate_mp4", return_value=False):
            self.assertFalse(self.download())
        self.assertFalse(self.output.exists())

    def test_interruption_preserves_existing_file_and_reports_failure(self):
        class InterruptedYDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def download(self, urls):
                Path(self.options["paths"]["temp"], "download.mp4.part").write_bytes(b"partial")
                raise KeyboardInterrupt

        with patch("anikoto.reliable_download.yt_dlp.YoutubeDL", InterruptedYDL):
            with self.assertRaises(KeyboardInterrupt):
                self.download()
        self.assertFalse(self.output.exists())
        self.assertEqual(len(list(self.output.parent.glob(".anikoto-*"))), 1)

    def test_subtitle_metadata_ignores_thumbnail_and_nulls(self):
        class Session:
            calls = 0

            def get(self, url, headers):
                self.calls += 1
                return Namespace(status_code=200, content=b"WEBVTT\n")

        session = Session()
        args = Namespace(subtitle_lang="English", path=self.outputs.name)
        subtitles({"tracks": [None, {}, {"label": None, "kind": "thumbnails"},
                              {"label": "English", "kind": "thumbnails", "file": "x"},
                              {"label": "English", "kind": "captions", "file": "x"}]},
                  session, args, "Fixture", 1, "Episode")
        self.assertEqual(session.calls, 1)
        self.assertEqual((Path(self.outputs.name) / "Fixture" /
                          "Fixture E1 Episode.en.vtt").read_bytes(), b"WEBVTT\n")

    def test_cli_version_matches_distribution(self):
        with patch.object(sys, "argv", ["anikoto", "--version"]), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaises(SystemExit) as raised:
                main()
        self.assertEqual(raised.exception.code, 0)
        self.assertTrue(output.getvalue().strip().endswith(
            " " + importlib.metadata.version("anikoto")))

    def test_cli_reports_failure_when_episode_has_no_successful_source(self):
        class Session:
            headers = {}

            def get(self, url, **kwargs):
                if url.endswith("/watch"):
                    return Namespace(url=url, text=(
                        '<h1 class="title d-title">Fixture</h1> '
                        'http://fixture/anime/getinfo/1'))
                if "/ajax/episode/list/" in url:
                    return Namespace(json=lambda: {"result": (
                        '<li data-html="true" title="Episode">'
                        '<a data-ids="1" data-mal="1" data-timestamp="0"></a></li>')})
                if "/ajax/server/list" in url:
                    return Namespace(json=lambda: {"result": ""})
                raise AssertionError(url)

        with patch.object(sys, "argv", ["anikoto", "http://fixture/watch",
                                        "--source", "megaplay"]), \
             patch("anikoto.anikoto.requests.Session", return_value=Session()), \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(), 1)


if __name__ == "__main__":
    unittest.main()
