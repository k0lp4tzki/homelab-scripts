import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ARR = Path(__file__).parent.parent / "arr"

MOVIES = [
    {"id": 1, "title": "Good One", "year": 1999, "imdbId": "tt1", "hasFile": True, "monitored": True,
     "sizeOnDisk": 8 * 1024**3, "genres": ["Drama"], "ratings": {"imdb": {"value": 8.5}}},
    {"id": 2, "title": "Bad One", "year": 2011, "imdbId": "tt2", "hasFile": True, "monitored": True,
     "sizeOnDisk": 20 * 1024**3, "genres": ["Action"], "ratings": {"imdb": {"value": 3.1}}},
    {"id": 3, "title": "Missing One", "year": 2020, "imdbId": "tt3", "hasFile": False, "monitored": True},
]


@pytest.fixture
def radarr():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(MOVIES if self.path == "/api/v3/movie" else []).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def run(script, *args, **env):
    return subprocess.run([sys.executable, str(ARR / script), *args], capture_output=True, text=True, timeout=60,
                          env={"PATH": os.environ["PATH"], "PYTHONIOENCODING": "utf-8", **env})


@pytest.mark.parametrize("script", ["importarr.py", "sortarr.py", "tomatorr.py", "radarr-analytics.py"])
def test_help(script):
    assert run(script, "--help").returncode == 0


def test_analytics_offline_uses_snapshot(radarr, tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text('{"tt1": 95, "tt2": 12}')
    r = run("radarr-analytics.py", "--offline", RADARR_URL=f"{radarr}/api/v3", RADARR_API_KEY="x",
            RADARR_CACHE_FILE=str(cache))
    assert r.returncode == 0, r.stderr
    cleanup = r.stdout.split("12 | ")[1].split("13 | ")[0]
    assert "Bad One" in cleanup and "Good One" not in cleanup and "20.00 GiB" in cleanup
    assert "Missing One" in r.stdout.split("14 | ")[1]


def test_tomatorr_lists_only_matching_movies(radarr):
    r = run("tomatorr.py", "--imdb-below", "5", RADARR_URL=radarr, RADARR_API_KEY="x")
    assert r.returncode == 0, r.stderr
    assert "Bad One" in r.stdout and "Good One" not in r.stdout
