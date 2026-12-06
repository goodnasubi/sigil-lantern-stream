"""Exercise HLS conversion, publication and recovery against native Toro and Herald."""

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

from stage2 import draft, login, register, request, server, upload
from stage3 import fixture, queue_server, until
from transform import Toro, convert_delivery, dispatch
import media_app

LIMIT = 1048576


class HlsMedia:
    def __init__(self, oversized=False):
        self.oversized = oversized

    def convert(self, original, attempt, until, name, profile):
        assert profile == 2
        hls = attempt / "hls"
        duration = media_app.transcode_hls(original, hls)
        if duration and self.oversized:
            with next(hls.glob("*.m4s")).open("ab") as file:
                file.truncate(LIMIT + 1)
        return duration


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def edge(base, data, toro_port):
    executable = os.environ.get("TORO_TEST_SIGIX")
    if not executable:
        yield None
        return
    edge_port = free_port()
    config = base / "sigix.json"
    routes = [
        {"prefix": "/media/", "type": "static", "root": str(data / "public")},
        {"prefix": "/", "type": "proxy", "backends": [f"127.0.0.1:{toro_port}"]},
    ]
    if assets := os.environ.get("TORO_TEST_ASSETS"):
        routes.append({"prefix": "/assets/", "type": "static", "root": assets})
    config.write_text(json.dumps({
        "listen": f"127.0.0.1:{edge_port}", "max_response_body": LIMIT,
        "read_timeout_ms": 120000, "routes": routes,
    }))
    with subprocess.Popen([executable, f"[--config={config}]"], stdout=subprocess.DEVNULL) as process:
        try:
            def ready():
                try:
                    return fetch(edge_port, "/")[0] == 200
                except OSError:
                    return False
            until(ready, seconds=10)
            yield edge_port
        finally:
            process.terminate()
            process.wait(timeout=5)


def fetch(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        with conn.getresponse() as response:
            return response.status, dict((key.lower(), value) for key, value in response.getheaders()), response.read()
    finally:
        conn.close()


def manage(port, method, path, *, cookie=None, headers=None, status=204):
    return request(port, method, path, cookie=cookie, status=status,
                   headers={"Content-Type": "application/json", **(headers or {})})


def delivery(edge_port, path, mime):
    status, headers, body = fetch(edge_port, path)
    assert status == 200 and body and len(body) <= LIMIT, (path, status)
    if os.environ.get("TORO_TEST_SIGIX_LEGACY") != "1":
        assert headers["content-type"].split(";")[0] == mime, (path, headers)
        assert "no-store" in headers.get("cache-control", "").split(", "), (path, headers)


def verify_browser(port, single, adaptive):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ["TORO_TEST_CHROMIUM"])
        native = browser.new_page()
        if native.evaluate("""() => document.createElement('video')
                               .canPlayType('application/vnd.apple.mpegurl')"""):
            for route in (single, adaptive):
                native.goto(f"http://127.0.0.1:{port}{route}")
                native.locator("video").evaluate("video => { video.muted = true; void video.play().catch(() => {}); }")
                until(lambda: native.evaluate("document.querySelector('video').currentTime > 0.3"))
        native.close()
        page = browser.new_page()
        # Capture the real player instance without changing Toro's shipped script.
        page.add_init_script("""
            const canPlay = HTMLMediaElement.prototype.canPlayType;
            HTMLMediaElement.prototype.canPlayType = function(type) {
                return type === 'application/vnd.apple.mpegurl' ? '' : canPlay.call(this, type);
            };
            Object.defineProperty(window, 'Hls', {
                configurable: true,
                set(Player) {
                    Object.defineProperty(window, 'Hls', {
                        value: class extends Player {
                            constructor(...args) {
                                super(...args);
                                window.testPlayer = this;
                            }
                        },
                        configurable: true,
                    });
                },
            });
        """)
        for route, levels in [(single, 1), (adaptive, 2)]:
            page.goto(f"http://127.0.0.1:{port}{route}")
            until(lambda: page.evaluate(f"window.testPlayer?.levels?.length === {levels}"))
            assert page.evaluate("window.testPlayer.autoLevelEnabled")
            page.locator("video").evaluate("video => { video.muted = true; void video.play().catch(() => {}); }")
            until(lambda: page.evaluate("document.querySelector('video').currentTime > 0.3"))
            if levels == 2:
                for level in (0, 1):
                    page.evaluate("""level => {
                        window.testPlayer.currentLevel = level;
                    }""", level)
                    until(lambda: page.evaluate(
                        "level => window.testPlayer.currentLevel === level && "
                        "document.querySelector('video').readyState >= 2", level,
                    ))
        browser.close()


def verify_media(directory, expected_sizes):
    master = (directory / "master.m3u8").read_text()
    assert master.count("#EXT-X-STREAM-INF:") == len(expected_sizes)
    assert master.count("CODECS=\"avc1.") == len(expected_sizes)
    assert all(f"RESOLUTION={size}" in master for size in expected_sizes)
    for index, _ in enumerate(expected_sizes):
        lines = (directory / f"level{index}.m3u8").read_text()
        assert lines.count("#EXTINF:2.000000,") == 2
        assert "#EXTINF:1.000000," in lines and "#EXT-X-INDEPENDENT-SEGMENTS" in lines
        assert f'URI="init{index}.mp4"' in lines
        for part in range(3):
            # An isolated segment must decode with the initialization file alone.
            stream = ((directory / f"init{index}.mp4").read_bytes()
                      + (directory / f"segment{index}-{part:05}.m4s").read_bytes())
            subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", "pipe:0", "-f", "null", "-"],
                           input=stream, check=True, timeout=10)


def checkpoint(build, env, video, action, generation=0):
    subprocess.run([build / "stage4-fixture"], check=True, env={
        **env, "CHECKPOINT_VIDEO": video, "CHECKPOINT_ACTION": action,
        "CHECKPOINT_GENERATION": str(generation),
    }, timeout=30)


def run(build, base):
    data = base / "state"
    data.mkdir(mode=0o700)
    attempts = data / "conversion"
    attempts.mkdir(mode=0o700)
    queue = base / "queue"
    queue.mkdir()
    alice = register(build, data, "alice")
    bob = register(build, data, "bob")
    worker_port = free_port()
    worker = Toro(worker_port, "a1" * 32)
    operator = Toro(worker_port, "b2" * 32)
    env = {**os.environ, "TORO_DATA": str(data), "TORO_ORIGIN": "https://toro.test",
           "TORO_PORT": "0", "TORO_POSTERS": f"{alice}\n{bob}",
           "TORO_WORKER_KEY": worker.key, "TORO_OPERATOR_KEY": operator.key,
           "TORO_WORKER_PORT": str(worker_port), "TORO_HLS_RESPONSE_BYTES": str(LIMIT),
           "TORO_HLS_GRACE_SECONDS": "2"}

    two = fixture(base / "720.mp4", size="1280x720", seconds=5)
    one = fixture(base / "360.mp4", size="640x360", seconds=5)
    fixture(base / "small.mp4", size="320x240", seconds=5)
    assert media_app.transcode_hls(base / "small.mp4", base / "small") == 5000
    verify_media(base / "small", ("320x240",))

    def convert(herald, oversized=False):
        previous = set(attempts.iterdir())
        assert dispatch(worker, herald, b"")
        assert convert_delivery(worker, herald, HlsMedia(oversized), data / "private", attempts)
        added = set(attempts.iterdir()) - previous
        if oversized:
            assert not added
            return None
        return next(iter(added)) / "hls"

    with queue_server(build, queue) as herald:
        with server(build, env) as (port, _), edge(base, data, port) as sigix:
            access = sigix or port
            cookie = login(access, "alice")
            other = login(access, "bob")
            video = draft(access, cookie, "720p")["id"]
            one_video = draft(access, cookie, "360p")["id"]
            bad = draft(access, cookie, "oversize")["id"]
            api = f"/api/videos/{video}"
            watch = f"/watch/{video}"
            first = f"/media/{video}/1/master.m3u8"
            request(access, "GET", watch, status=404)
            if sigix:
                assert fetch(sigix, first)[0] == 404
            upload(port, video, two, cookie)
            first_private = convert(herald)
            verify_media(first_private, ("640x360", "1280x720"))
            upload(port, one_video, one, cookie)
            verify_media(convert(herald), ("640x360",))
            upload(port, bad, two, cookie)
            convert(herald, oversized=True)
            bad_info, _ = request(access, "GET", f"/api/videos/{bad}", cookie=cookie)
            assert bad_info["processing"] == "failed" and bad_info["failure"] == "invalid_hls"
            manage(access, "POST", f"/api/videos/{bad}/publish?generation=1", cookie=cookie, status=409)
            manage(access, "POST", api + "/publish?generation=1", status=401)
            manage(access, "POST", api + "/publish?generation=1", cookie=other, status=404)
            manage(access, "POST", api + "/publish?generation=1", cookie=cookie,
                    headers={"Origin": "https://other.test"}, status=403)
            manage(access, "POST", api + "/publish?generation=1", cookie=cookie, status=204)
            assert first.encode() in request(access, "GET", watch)[0]
            assert request(access, "GET", "/api/catalog?q=720p")[0]["videos"][0]["id"] == video
            manage(access, "DELETE", api, cookie=cookie, status=409)
            if sigix:
                for name, mime in [("master.m3u8", "application/vnd.apple.mpegurl"),
                                   ("level0.m3u8", "application/vnd.apple.mpegurl"),
                                   ("init0.mp4", "video/mp4"), ("segment0-00000.m4s", "video/iso.segment")]:
                    delivery(sigix, first.rsplit("/", 1)[0] + "/" + name, mime)
                over = data / "public" / "limit.m4s"
                try:
                    with over.open("wb") as file:
                        file.truncate(LIMIT + 1)
                    assert fetch(sigix, "/media/limit.m4s")[::2] == (500, b"Internal Server Error\n")
                finally:
                    over.unlink()
            assert operator.call("reprocess", struct.pack("!B16sQ", 1, bytes.fromhex(video), 1))[0] == 200
            assert first.encode() in request(access, "GET", watch)[0]
            second_private = convert(herald)
            assert first.encode() in request(access, "GET", watch)[0]
            # An unavailable private source must leave the current publication intact.
            parked = second_private.with_name("parked")
            second_private.rename(parked)
            try:
                manage(access, "POST", api + "/publish?generation=2", cookie=cookie, status=503)
                assert first.encode() in request(access, "GET", watch)[0]
                assert not (data / "public" / video / "2").exists()
            finally:
                parked.rename(second_private)

        # The replacement is already placed when the process dies before DB commit.
        checkpoint(build, env, video, "switch", 2)
        public = data / "public" / video
        shutil.copytree(second_private, public / "3")
        with server(build, env) as (port, _):
            second = f"/media/{video}/3/master.m3u8"
            assert second.encode() in request(port, "GET", watch)[0]
            until(lambda: not (public / "1").exists(), seconds=6)

        # Recreate a missing committed copy from its immutable private source.
        shutil.rmtree(public / "3")
        with server(build, env) as (port, _):
            assert second.encode() in request(port, "GET", watch)[0]
            assert (public / "3" / "master.m3u8").is_file()
        checkpoint(build, env, video, "withdraw")
        shutil.rmtree(public / "3")
        with server(build, env) as (port, _), edge(base, data, port) as sigix:
            access = sigix or port
            request(access, "GET", watch, status=404)
            assert not public.exists() and first_private.is_dir() and second_private.is_dir()
            if sigix:
                assert fetch(sigix, second)[0] == 404

        # A persisted initial-placement intent with no public copy is resumed.
        checkpoint(build, env, video, "publish", 2)
        with server(build, env) as (port, _):
            assert f"/media/{video}/4/master.m3u8".encode() in request(port, "GET", watch)[0]
            manage(port, "POST", api + "/unpublish", cookie=cookie, status=204)
            manage(port, "POST", api + "/publish", cookie=cookie, status=204)
            assert f"/media/{video}/5/master.m3u8".encode() in request(port, "GET", watch)[0]
            assert operator.call("reprocess", struct.pack("!B16sQ", 1, bytes.fromhex(video), 2))[0] == 200
            manage(port, "DELETE", api, cookie=cookie, status=409)
            manage(port, "POST", api + "/unpublish", cookie=cookie, status=204)
            manage(port, "DELETE", api, cookie=cookie, status=204)
            assert not public.exists() and not first_private.exists() and not second_private.exists()
            assert worker.call("pending")[0] == 204

        if os.environ.get("TORO_TEST_CHROMIUM"):
            with server(build, env) as (port, _), edge(base, data, port) as sigix:
                assert sigix, "TORO_TEST_CHROMIUM requires TORO_TEST_SIGIX"
                adaptive = draft(sigix, cookie, "ABR")["id"]
                upload(port, adaptive, two, cookie)
                convert(herald)
                for identifier in (one_video, adaptive):
                    manage(sigix, "POST", f"/api/videos/{identifier}/publish?generation=1", cookie=cookie)
                verify_browser(sigix, f"/watch/{one_video}", f"/watch/{adaptive}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        run(Path(sys.argv[1]), Path(directory))
    print("Stage 4 lifecycle and media checks passed")
