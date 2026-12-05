"""Herald TCP protocol v1, pinned by scripts/build-stage2.sh."""

import socket
import struct
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class Lease:
    job: int
    delivery: int
    token: bytes
    envelope: bytes


class QueueError(Exception):
    pass


class Herald:
    def __init__(self, port):
        self.port = port
        self.connection = None
        name = b"toro.transform"
        self.queue = struct.pack("!H", len(name)) + name

    @contextmanager
    def session(self, timeout=2):
        if self.connection is not None:
            yield
            return
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as conn:
            self.connection = conn
            try:
                yield
            finally:
                self.connection = None

    def exchange(self, command, payload, timeout=2):
        name = b"" if command == 6 else self.queue
        frame = bytes((1, command)) + name + payload
        with self.session(timeout):
            conn = self.connection
            conn.settimeout(timeout)
            conn.sendall(struct.pack("!I", len(frame)) + frame)
            with conn.makefile("rb") as stream:
                header = stream.read(4)
                if len(header) != 4:
                    raise QueueError("truncated Herald frame")
                length, = struct.unpack("!I", header)
                if not 2 <= length <= 1024:
                    raise QueueError("invalid Herald frame length")
                response = stream.read(length)
        if len(response) != length or response[0] != 1:
            raise QueueError("invalid Herald frame")
        if response[1] == 255 and length == 4:
            code, = struct.unpack("!H", response[2:])
            raise QueueError(f"Herald error {code}")
        return response[1], response[2:]

    def enqueue(self, envelope):
        kind, body = self.exchange(1, struct.pack("!III", 0, 3, len(envelope)) + envelope)
        if kind != 129 or len(body) != 8:
            raise QueueError("expected enqueue confirmation")

    def dequeue(self, seconds):
        kind, body = self.exchange(2, struct.pack("!II", seconds, 0))
        if kind == 131 and not body:
            return None
        if kind != 130 or len(body) < 34:
            raise QueueError("expected a lease")
        job, delivery, token_size, token, size = struct.unpack("!QIH16sI", body[:34])
        if token_size != 16 or size != len(body) - 34:
            raise QueueError("invalid lease")
        return Lease(job, delivery, token, body[34:])

    def ping(self):
        if self.exchange(6, b"") != (128, b""):
            raise QueueError("expected ping confirmation")

    def settle(self, lease, delay=None, timeout=2):
        body = struct.pack("!QH16s", lease.job, 16, lease.token)
        command = 3
        if delay is not None:
            command = 4
            body += struct.pack("!I", delay)
        if self.exchange(command, body, timeout) != (128, b""):
            raise QueueError("expected settlement confirmation")
