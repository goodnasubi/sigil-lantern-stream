"""Single-host dispatcher and worker controller. Only the media process enters OCI."""

import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import struct
import subprocess
import tempfile
import tarfile
import time

from herald import Herald, QueueError

LEASE_SECONDS = 90
ACK_RESERVE = 8
ARTIFACT_LIMIT = 64 * 1024 * 1024
HLS_NAME = re.compile(r"(?:master\.m3u8|level[01]\.m3u8|init[01]\.mp4|segment[01]-[0-9]{5}\.m4s)")
ORIGINAL_NAME = re.compile(rb"[0-9a-f]{32}-[0-9a-f]{32}\.mp4")


class Retry(Exception):
    pass


class IsolationError(RuntimeError):
    pass


class Toro:
    def __init__(self, port, key):
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("expected a 64-digit lowercase hex credential")
        self.port = port
        self.key = key

    def call(self, command, body=b""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            conn.request("POST", f"/_toro/transform/{command}", body,
                         {"Authorization": self.key, "Content-Type": "application/octet-stream"})
            with conn.getresponse() as response:
                payload = response.read(513)
                if len(payload) > 512 or response.status not in (200, 202, 204, 409, 410):
                    raise Retry(f"Toro returned HTTP {response.status}")
                return response.status, payload
        finally:
            conn.close()


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Container:
    def __init__(self, generator, rootfs, digest, runtime, state):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("expected a pinned worker image digest")
        if not (rootfs / "app").is_file() or not (rootfs / "input.mp4").is_file():
            raise ValueError("worker rootfs is missing /app or /input.mp4")
        if not all((rootfs / name).is_dir() for name in ("dev", "proc", "work")):
            raise ValueError("worker rootfs is missing /dev, /proc or /work")
        runtime_path = shutil.which(runtime)
        if runtime_path is None:
            raise ValueError("OCI runtime executable not found")
        self.generator = generator
        self.rootfs = rootfs
        self.digest = digest
        self.runtime = [runtime_path, "--root", str(state)]

    def cleanup(self, name):
        try:
            result = subprocess.run([*self.runtime, "delete", "--force", name], timeout=3,
                                    stdin=subprocess.DEVNULL, capture_output=True)
            if result.returncode:
                # A failed startup may never have registered a container.
                if any(record["id"] == name for record in self.containers()):
                    result.check_returncode()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            raise IsolationError(f"cannot clean up OCI container {name}") from error

    def containers(self):
        output = subprocess.check_output([*self.runtime, "list", "--format", "json"], timeout=3)
        return json.loads(output) or []

    def convert(self, original, attempt, until, name, profile=1):
        # Only the single original is mounted from the host. The writable scratch mount
        # is private to this sandbox and discarded even when conversion fails.
        with tempfile.TemporaryDirectory(dir=attempt) as scratch:
            source = Path(scratch, "input.mp4")
            shutil.copyfile(original, source)
            source.chmod(0o444)
            return self.convert_snapshot(source, attempt, until, name, profile)

    def convert_snapshot(self, original, attempt, until, name, profile):
        config = json.loads(subprocess.check_output(
            [self.generator], env={"TORO_CONTAINER_INPUT": str(original),
                                   "TORO_CONTAINER_DIGEST": self.digest}, timeout=3,
        ))
        if profile == 2:
            config["process"]["args"].append("hls")
        config["root"]["path"] = str(self.rootfs)
        config["mounts"].extend([
            {"destination": "/proc", "type": "proc", "source": "proc",
             "options": ["ro", "nosuid", "nodev", "noexec"]},
            {"destination": "/dev", "type": "tmpfs", "source": "tmpfs",
             "options": ["nosuid", "noexec", "size=64k", "mode=0755"]},
            {"destination": "/work", "type": "tmpfs", "source": "tmpfs",
             "options": ["nosuid", "nodev", "noexec", "size=64m", "nr_inodes=1024",
                         "mode=0700", "uid=65532", "gid=65532"]},
        ])
        # Extend the pinned generator's default-deny profile for glibc access
        # checks and Python's subprocess launch.
        config["linux"]["seccomp"]["syscalls"].append({
            "names": ["faccessat2", "vfork"], "action": "SCMP_ACT_ALLOW",
        })
        with tempfile.TemporaryDirectory(dir=attempt) as bundle:
            Path(bundle, "config.json").write_text(json.dumps(config), encoding="utf-8")
            path = attempt / "video.part"
            try:
                length = self.run(bundle, name, path, min(until, time.monotonic() + 60))
            finally:
                self.cleanup(name)
            if length:
                if profile == 2:
                    try:
                        staged = attempt / "hls.part"
                        extract_hls(path, staged)
                        staged.rename(attempt / "hls")
                    except (tarfile.TarError, ValueError):
                        # A malformed artifact is a permanent validation failure.
                        return 0
                    finally:
                        path.unlink()
                else:
                    path.rename(attempt / "video.mp4")
            return length

    def run(self, bundle, name, output, until):
        with subprocess.Popen([*self.runtime, "run", "--keep", "--bundle", bundle, name],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                with selectors.DefaultSelector() as selector, output.open("xb") as artifact:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    total = 0
                    length = b""
                    while selector.select(max(0, until - time.monotonic())):
                        if time.monotonic() >= until:
                            raise Retry("conversion timed out")
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        missing = 8 - len(length)
                        length += chunk[:missing]
                        payload = chunk[missing:]
                        total += len(payload)
                        if total > ARTIFACT_LIMIT:
                            raise Retry("artifact limit exceeded")
                        artifact.write(payload)
                    else:
                        raise Retry("conversion timed out")
                    code = process.wait(timeout=max(0, until - time.monotonic()))
                    if code == 20 and not length:
                        return 0
                    if code != 0 or len(length) != 8 or total == 0:
                        raise Retry("container failed to return an artifact")
                    duration, = struct.unpack("!Q", length)
                    if not 1 <= duration <= 600000:
                        raise Retry("invalid artifact duration")
                    artifact.flush()
                    os.fsync(artifact.fileno())
                    return duration
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)


def extract_hls(path, output):
    output.mkdir(mode=0o700)
    seen = set()
    with tarfile.open(path, mode="r|") as archive:
        for member in archive:
            if (not member.isfile() or not HLS_NAME.fullmatch(member.name)
                    or member.name in seen or len(seen) >= 607 or member.size <= 0):
                raise ValueError("invalid HLS archive member")
            seen.add(member.name)
            with archive.extractfile(member) as source, (output / member.name).open("xb") as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
    if "master.m3u8" not in seen:
        raise ValueError("missing master playlist")
    sync_dir(output)


def dispatch(toro, herald, cursor):
    status, payload = toro.call("pending", cursor)
    if status == 202 and len(payload) == 16:
        return payload
    if status == 200:
        herald.enqueue(payload)
        toro.call("sent", payload)
        return payload[1:17]
    return b""


def convert_delivery(toro, herald, container, originals, attempts):
    with herald.session():
        return run_delivery(toro, herald, container, originals, attempts)


def run_delivery(toro, herald, container, originals, attempts):
    wall = int(time.time())
    end = time.monotonic() + LEASE_SECONDS - 2
    lease = herald.dequeue(LEASE_SECONDS)
    if lease is None:
        return False
    claim = struct.pack("!16sQQQQ", lease.token, wall + LEASE_SECONDS - 2,
                        lease.job, lease.delivery, int(end * 1000))
    status, _ = toro.call("begin", claim + lease.envelope)
    if status == 200:
        size, = struct.unpack("!H", lease.envelope[33:35])
        original = lease.envelope[35:35 + size]
        if not ORIGINAL_NAME.fullmatch(original):
            raise Retry("invalid original reference")
        name = lease.token.hex()
        attempt = attempts / name
        attempt.mkdir(mode=0o700)
        keep_attempt = False
        try:
            try:
                profile, = struct.unpack("!Q", lease.envelope[25:33])
                if profile == 1:
                    length = container.convert(originals / original.decode("ascii"), attempt,
                                               end - ACK_RESERVE, name)
                elif profile == 2:
                    length = container.convert(originals / original.decode("ascii"), attempt,
                                               end - ACK_RESERVE, name, profile)
                else:
                    raise Retry("unsupported profile")
                if length:
                    sync_dir(attempt)
                    sync_dir(attempts)
            except (OSError, Retry, subprocess.SubprocessError, ValueError):
                # The lease is settled below, or expires if settlement itself is lost.
                remaining = end - time.monotonic()
                if remaining > 0:
                    herald.settle(lease, delay=2 ** min(lease.delivery + 1, 5),
                                  timeout=min(2, remaining))
                return True
            # Refuse to submit a result on a connection lost during a Herald restart.
            herald.ping()
            if time.monotonic() >= end - ACK_RESERVE:
                return True
            # Keep any durable artifact if Toro's response is lost. Redelivery consults
            # the DB before transforming again.
            keep_attempt = bool(length)
            status, result = toro.call("finish", claim + struct.pack("!Q", length) + lease.envelope)
            keep_attempt = bool(length) and status == 200 and result != b"invalid_hls"
        finally:
            if not keep_attempt:
                shutil.rmtree(attempt, ignore_errors=True)
    remaining = end - time.monotonic()
    if remaining > 0:
        if status in (200, 204, 410):
            herald.settle(lease, timeout=min(2, remaining))
        else:
            herald.settle(lease, delay=2, timeout=min(2, remaining))
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--toro-port", type=int, default=3001)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--herald-port", required=True, type=int)
    run.add_argument("--data", required=True, type=Path)
    run.add_argument("--rootfs", required=True, type=Path)
    run.add_argument("--digest", required=True)
    run.add_argument("--generator", required=True, type=Path)
    run.add_argument("--runtime", default="runc")
    reprocess = commands.add_parser("reprocess")
    reprocess.add_argument("video_id")
    reprocess.add_argument("generation", type=int)
    args = parser.parse_args()
    if args.command == "reprocess":
        toro = Toro(args.toro_port, os.environ["TORO_OPERATOR_KEY"])
        video = bytes.fromhex(args.video_id)
        if len(video) != 16 or not 0 < args.generation < 2**63 - 1:
            parser.error("expected a video ID and current generation")
        status, _ = toro.call("reprocess", struct.pack("!B16sQ", 1, video, args.generation))
        if status != 200:
            parser.error(f"reprocess rejected ({status})")
        print(args.generation + 1)
        return
    toro = Toro(args.toro_port, os.environ["TORO_WORKER_KEY"])
    herald = Herald(args.herald_port)
    data = args.data.resolve(strict=True)
    if data.stat().st_mode & 0o777 != 0o700:
        parser.error("expected a private data directory")
    attempts = data / "conversion"
    attempts.mkdir(mode=0o700, exist_ok=True)
    state = data / "runtime"
    state.mkdir(mode=0o700, exist_ok=True)
    container = Container(args.generator.resolve(strict=True), args.rootfs.resolve(strict=True),
                          args.digest, args.runtime, state)
    with (data / "transform.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recover_containers(container)
        for attempt in attempts.iterdir():
            if re.fullmatch("[0-9a-f]{32}", attempt.name) and not ((attempt / "video.mp4").is_file() or (attempt / "hls" / "master.m3u8").is_file()):
                shutil.rmtree(attempt)
        cursor = b""
        while True:
            try:
                cursor = dispatch(toro, herald, cursor)
                if not convert_delivery(toro, herald, container, data / "private", attempts):
                    time.sleep(0.25)
            except (OSError, http.client.HTTPException, QueueError, Retry) as error:
                print(f"conversion controller will retry: {error}", flush=True)
                cursor = b""
                time.sleep(1)


def recover_containers(container):
    for record in container.containers():
        if re.fullmatch("[0-9a-f]{32}", record["id"]):
            container.cleanup(record["id"])


if __name__ == "__main__":
    main()
