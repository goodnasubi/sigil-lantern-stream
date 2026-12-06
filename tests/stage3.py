"""Toro outbox/result integration with the pinned persistent Herald server."""

import json
import os
from pathlib import Path
import selectors
import socket
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from unittest.mock import Mock, patch

from stage2 import ORIGIN, draft, login, owner_rows, partial, register, request, server, upload, wait_for_partial

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from herald import Herald, Lease, QueueError
import media_app
from transform import Container, Retry, Toro, convert_delivery, dispatch, run_delivery


class FixtureMedia:
    """Run the media program on repository-generated samples for lifecycle tests."""

    def convert(self, original, attempt, until, name):
        return media_app.transcode(original, attempt / "video.mp4")


class UnavailableContainer:
    def __init__(self):
        self.attempts = []

    def convert(self, original, attempt, until, name):
        self.attempts.append(name)
        raise Retry("fixture transient failure")


@contextmanager
def queue_server(build, data, port=0):
    with subprocess.Popen(
        [build / "toro-herald"],
        env={**os.environ, "TORO_HERALD_DATA": str(data), "TORO_HERALD_PORT": str(port)},
        stdout=subprocess.PIPE,
    ) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                assert selector.select(30), "Herald did not report a port"
            yield Herald(int(process.stdout.readline()))
        finally:
            process.kill()
            process.wait(timeout=5)


def claim(lease, seconds=30):
    return struct.pack("!16sQQQQ", lease.token, int(time.time()) + seconds, lease.job,
                       lease.delivery, int((time.monotonic() + seconds) * 1000))


def stats(herald):
    kind, body = herald.exchange(5, b"")
    assert kind == 132
    return struct.unpack("!QQQQ", body)


def until(check, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.15)
    raise AssertionError("condition was not reached before timeout")


def fixture(path, *, size="64x64", seconds=1, codec="libx264"):
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
         f"color=c=blue:s={size}:r=1", "-t", str(seconds), "-threads", "1",
         "-c:v", codec, "-pix_fmt", "yuv420p", str(path)],
        check=True, timeout=15,
    )
    return path.read_bytes()


def test_pipeline(build, base, env, selector, operator, files, converter):
    data = Path(env["TORO_DATA"])
    originals = data / "private"
    attempts = data / "conversion"
    attempts.mkdir()
    queue_data = base / "herald"
    queue_data.mkdir()
    with server(build, env) as (port, _):
        cookie = login(port, "alice")
        video = draft(port, cookie, "Recover after original commit")["id"]
        upload(port, video, files["valid"], cookie)
        request(port, "POST", "/_toro/transform/pending", b"", headers={
            "Authorization": selector.key}, status=404)
    with server(build, env) as (port, _), queue_server(build, queue_data) as herald:
        # Outbox confirmation was lost after Herald had already durably enqueued.
        status, envelope = selector.call("pending")
        assert status == 200 and envelope[:17] == b"\x01" + bytes.fromhex(video)
        assert struct.unpack("!QQ", envelope[17:33]) == (1, 1)
        assert envelope.endswith(bytes.fromhex(video).hex().encode() + struct.pack("!Q", 1))
        herald.enqueue(envelope)
        assert dispatch(selector, herald, b"") == bytes.fromhex(video)
        assert selector.call("pending")[0] == 204
        leased = herald.dequeue(90)
        old_claim = claim(leased, 90)
        assert selector.call("begin", old_claim + envelope)[0] == 200
        assert owner_rows(port, cookie)[video]["processing"] == "processing"
        queue_port = herald.port
    with server(build, env) as (port, _), queue_server(build, queue_data, queue_port) as herald:
        cookie = login(port, "alice")
        slow = draft(port, cookie, "Slow public upload")["id"]
        recovered = herald.dequeue(90)
        assert (recovered.job, recovered.delivery) == (leased.job, leased.delivery + 1)
        assert recovered.token != leased.token
        try:
            herald.settle(leased)
        except QueueError as error:
            assert str(error) == "Herald error 23"
        else:
            raise AssertionError("Herald accepted the old token after restart")
        recovered_claim = claim(recovered, 90)
        assert selector.call("begin", recovered_claim + envelope)[0] == 200
        assert selector.call("finish", old_claim + struct.pack("!Q", 1000) + envelope)[0] == 410
        attempt = attempts / recovered.token.hex()
        attempt.mkdir()
        size, = struct.unpack("!H", envelope[33:35])
        original = envelope[35:35 + size].decode()
        duration = converter.convert(originals / original, attempt, time.monotonic() + 60,
                                     recovered.token.hex())
        committed = recovered_claim + struct.pack("!Q", duration) + envelope
        # An admitted public upload holds its socket open while finish commits.
        with partial(port, slow, cookie) as connection:
            wait_for_partial(originals, b"first")
            assert selector.call("finish", committed)[0] == 200
            connection.sendall(b"x" * (24 - len(b"first")))
            with connection.makefile("rb") as wire:
                assert wire.readline().startswith(b"HTTP/1.1 200 ")
        assert selector.call("finish", committed)[0] == 410
        # Stop Herald before ACK and redeliver both copies.
    with server(build, env) as (port, _), queue_server(build, queue_data, queue_port) as herald:
        cookie = login(port, "alice")
        assert owner_rows(port, cookie)[video]["processing"] == "ready"
        before = set(attempts.iterdir())
        for _ in range(2):
            assert convert_delivery(selector, herald, converter, originals, attempts)
        assert stats(herald) == (0, 0, 0, 0)
        assert set(attempts.iterdir()) == before == {attempt}
        assert (attempt / "video.mp4").stat().st_size > 0
        dispatch(selector, herald, b"")
        assert convert_delivery(selector, herald, converter, originals, attempts)
        assert owner_rows(port, cookie)[slow]["processing"] == "failed"
        request(operator.port, "POST", "/_toro/transform/reprocess", envelope[:24],
                headers={"Authorization": operator.key}, status=400)

        assert operator.call("reprocess", envelope[:25])[0] == 200
        assert operator.call("reprocess", envelope[:25])[0] == 409
        assert owner_rows(port, cookie)[video]["processing"] == "queued"
        dispatch(selector, herald, b"")
        new = herald.dequeue(90)
        assert new.envelope[17:25] == struct.pack("!Q", 2)
        assert selector.call("begin", claim(new) + envelope)[0] == 410
        herald.settle(new, delay=0)
        assert convert_delivery(selector, herald, converter, originals, attempts)
        assert owner_rows(port, cookie)[video]["processing"] == "ready"
        assert attempt in set(attempts.iterdir())

        before_failures = set(attempts.iterdir())
        for name in ("format", "codec", "duration", "resolution", "decode"):
            video = draft(port, cookie, name)["id"]
            upload(port, video, files[name], cookie)
            dispatch(selector, herald, b"")
            assert convert_delivery(selector, herald, converter, originals, attempts)
            assert owner_rows(port, cookie)[video]["processing"] == "failed"
            assert stats(herald) == (0, 0, 0, 0)
        assert set(attempts.iterdir()) == before_failures

        video = draft(port, cookie, "Lease expiry")["id"]
        upload(port, video, files["valid"], cookie)
        dispatch(selector, herald, b"")
        short = herald.dequeue(3)
        short_claim = claim(short, 3)
        assert selector.call("begin", short_claim + short.envelope)[0] == 200
        herald.enqueue(short.envelope)
        assert convert_delivery(selector, herald, converter, originals, attempts)
        assert stats(herald) == (0, 1, 0, 0)
        time.sleep(3.1)
        assert selector.call("finish", short_claim + struct.pack("!Q", 1000) + short.envelope)[0] == 409
        try:
            herald.settle(short)
        except QueueError as error:
            assert str(error) == "Herald error 23"
        else:
            raise AssertionError("Herald accepted an expired ACK")
        assert convert_delivery(selector, herald, converter, originals, attempts)
        assert owner_rows(port, cookie)[video]["processing"] == "ready"

        unavailable = UnavailableContainer()
        video = draft(port, cookie, "Retry to DLQ")["id"]
        upload(port, video, b"transient", cookie)
        dispatch(selector, herald, b"")
        assert convert_delivery(selector, herald, unavailable, originals, attempts)
        assert stats(herald) == (0, 0, 1, 0)

        def dead_lettered():
            convert_delivery(selector, herald, unavailable, originals, attempts)
            return stats(herald)[3] == 1

        until(dead_lettered)
        assert len(unavailable.attempts) == len(set(unavailable.attempts)) == 4


def test_expiry(build, env, selector):
    env = {**env, "TORO_WORK_SECONDS": "3"}
    with server(build, env) as (port, _):
        cookie = login(port, "alice")
        work = draft(port, cookie, "Expire while processing")["id"]
        upload(port, work, b"media", cookie)
        _, envelope = selector.call("pending")
        lease = struct.pack("!16sQQQQ", b"t" * 16, int(time.time()) + 30, 42, 0,
                            int((time.monotonic() + 30) * 1000))
        assert selector.call("begin", lease + envelope)[0] == 200
        until(lambda: owner_rows(port, cookie)[work]["processing"] == "failed", 6)
        assert selector.call("finish", lease + struct.pack("!Q", 1000) + envelope)[0] == 410
        queued = draft(port, cookie, "Expire while stopped")["id"]
        upload(port, queued, b"media", cookie)
        _, expired = selector.call("pending")
    time.sleep(3.1)
    with server(build, env) as (port, _):
        assert owner_rows(port, cookie)[queued]["processing"] == "failed"
        assert selector.call("pending")[0] == 204
        assert selector.call("begin", lease + expired)[0] == 410


def test_attempt_cleanup(base):
    originals = base / "originals"
    attempts = base / "attempts"
    attempts.mkdir()
    original = b"0" * 32 + b"-" + b"1" * 32 + b".mp4"
    envelope = struct.pack("!B16sQQH", 1, bytes(16), 1, 1, len(original)) + original
    lease = Lease(1, 0, b"t" * 16, envelope)
    attempt = attempts / lease.token.hex()

    def convert(_original, directory, _deadline, _name):
        (directory / "video.mp4").write_bytes(b"artifact")
        return 1000

    for expected in ("ping failed", 409, 410, "finish response lost"):
        toro = Mock()
        herald = Mock()
        herald.dequeue.return_value = lease
        responses = [(200, b"")]
        if expected == "ping failed":
            herald.ping.side_effect = QueueError(expected)
        elif expected == "finish response lost":
            responses.append(TimeoutError(expected))
        else:
            responses.append((expected, b""))
        toro.call.side_effect = responses
        try:
            assert run_delivery(toro, herald, Mock(convert=convert), originals, attempts)
        except (QueueError, TimeoutError) as error:
            assert str(error) == expected
        else:
            assert expected in (409, 410)
        assert attempt.exists() == (expected == "finish response lost")

    toro = Mock()
    toro.call.return_value = (200, b"")
    herald = Mock()
    herald.dequeue.return_value = Lease(2, 0, b"s" * 16, envelope)
    with patch("transform.time.monotonic", side_effect=(0, 81)):
        assert run_delivery(toro, herald, Mock(convert=convert), originals, attempts)
    toro.call.assert_called_once()
    assert not (attempts / herald.dequeue.return_value.token.hex()).exists()

    for index, expected in enumerate((200, 409, 410, "finish response lost"), start=3):
        permanent_lease = Lease(index, 0, bytes.fromhex(f"{index:032x}"), envelope)
        permanent_attempt = attempts / permanent_lease.token.hex()
        toro = Mock()
        herald = Mock()
        herald.dequeue.return_value = permanent_lease
        finish = TimeoutError(expected) if expected == "finish response lost" else (expected, b"")
        toro.call.side_effect = [(200, b""), finish]
        try:
            assert run_delivery(toro, herald, Mock(convert=lambda *_: 0), originals, attempts)
        except TimeoutError as error:
            assert str(error) == expected
        else:
            assert expected in (200, 409, 410)
            herald.settle.assert_called_once()
            if expected in (200, 410):
                assert "delay" not in herald.settle.call_args.kwargs
            else:
                assert herald.settle.call_args.kwargs.get("delay") == 2
        assert not permanent_attempt.exists()
    assert set(attempts.iterdir()) == {attempt}


def test_duration_boundary():
    ffmpeg = subprocess.CompletedProcess([], 0, stderr=b"")
    with patch.object(media_app.subprocess, "run", return_value=ffmpeg):
        with patch.object(media_app, "media_duration", side_effect=(600, 600)):
            assert media_app.transcode("source", "output") == 600000
        with patch.object(media_app, "media_duration", side_effect=(600, 600.001)):
            assert media_app.transcode("source", "output") == 0


def test_container_config(build, path):
    config = json.loads(subprocess.check_output(
        [build / "toro-container-config"],
        env={"TORO_CONTAINER_INPUT": str(path), "TORO_CONTAINER_DIGEST": "sha256:" + "f" * 64},
        timeout=5,
    ))
    assert config["root"]["readonly"]
    assert config["process"]["noNewPrivileges"]
    assert config["process"]["user"] == {"uid": 65532, "gid": 65532}
    assert not config["process"]["capabilities"]["effective"]
    assert config["linux"]["resources"] == {
        "memory": {"limit": 512 * 1024 * 1024},
        "cpu": {"quota": 100000},
        "pids": {"limit": 32},
    }
    assert {"type": "network"} in config["linux"]["namespaces"]
    mount, = config["mounts"]
    assert mount["destination"] == "/input.mp4" and mount["source"] == str(path)
    assert "ro" in mount["options"]


def main(build):
    with tempfile.TemporaryDirectory() as scratch:
        base = Path(scratch)
        data = base / "toro"
        data.mkdir(mode=0o700)
        with socket.socket() as socket_probe:
            socket_probe.bind(("127.0.0.1", 0))
            worker_port = socket_probe.getsockname()[1]
        selector, operator = Toro(worker_port, "a1" * 32), Toro(worker_port, "d2" * 32)
        env = {**os.environ, "TORO_DATA": str(data), "TORO_PORT": "0", "TORO_ORIGIN": ORIGIN,
               "TORO_WORKER_KEY": selector.key, "TORO_OPERATOR_KEY": operator.key,
               "TORO_WORKER_PORT": str(worker_port),
               "TORO_POSTERS": register(build, data, "alice")}
        path = base / "sample.mp4"
        files = {"valid": fixture(path), "format": b"not mp4",
                 "codec": fixture(path, codec="mpeg4"), "duration": fixture(path, seconds=601),
                 "resolution": fixture(path, size="1922x64")}
        # Retain the MP4 metadata but corrupt the first H.264 NAL length.
        broken = bytearray(files["valid"])
        start = broken.index(b"mdat") + 4
        broken[start:start + 4] = b"\xff" * 4
        path.write_bytes(broken)
        assert media_app.media_duration(path) > 0
        files["decode"] = bytes(broken)
        test_container_config(build, path)
        test_attempt_cleanup(base)
        test_duration_boundary()
        converter = FixtureMedia()
        if os.getenv("TORO_TEST_ROOTFS"):
            state = data / "runtime"
            state.mkdir()
            converter = Container(build / "toro-container-config",
                                  Path(os.environ["TORO_TEST_ROOTFS"]).resolve(strict=True),
                                  os.environ["TORO_TEST_IMAGE_DIGEST"], "runc", state)
        test_pipeline(build, base, env, selector, operator, files, converter)
        test_expiry(build, env, selector)
        print(f"Stage 3 passed with real Herald and {type(converter).__name__}")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
