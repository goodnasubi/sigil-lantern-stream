"""Native end-to-end checks against Rune sessions, sigil-db, TCP and private files."""
import http.client
import json
import os
import selectors
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ORIGIN = "https://toro.test"
PASSWORD = "correct horse battery staple"
OPERATION = "a1" * 16


def video_id(number):
    return f"{number:032x}"


def request(port, method, path, payload=None, cookie=None, headers=None, status=200):
    fields = {"Origin": ORIGIN, **(headers or {})}
    if cookie is not None:
        fields["Cookie"] = cookie
    if isinstance(payload, dict):
        fields["Content-Type"] = "application/json"
        payload = json.dumps(payload).encode()
    with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        with_connection.request(method, path, body=payload, headers=fields)
        response = with_connection.getresponse()
        body = response.read()
        assert response.status == status, (method, path, response.status, status, body)
        if response.getheader("Content-Type", "").startswith("application/json"):
            body = json.loads(body)
        return body, response.getheader("Set-Cookie")
    finally:
        with_connection.close()


def register(build, data, username):
    output = subprocess.check_output(
        [build / "rune-cli", "register", f"--dir={data / 'users'}", f"--user={username}"],
        env={**os.environ, "RUNE_AUTH_PASSWORD": PASSWORD},
        text=True,
        timeout=120,
    )
    return output.strip()


def login(port, username):
    _, cookie = request(port, "POST", "/auth/login", {"username": username, "password": PASSWORD})
    assert "Secure" in cookie and "HttpOnly" in cookie
    return cookie.split(";", 1)[0]


@contextmanager
def server(build, env):
    with subprocess.Popen([build / "toro"], env=env, stdout=subprocess.PIPE) as process:
        try:
            with selectors.DefaultSelector() as watcher:
                watcher.register(process.stdout, selectors.EVENT_READ)
                assert watcher.select(120), "Toro did not report its listening port"
            ready = process.stdout.readline().strip()
            assert ready.isdigit(), ready
            yield int(ready), process
        finally:
            process.kill()
            process.wait(timeout=10)


def upload(port, identifier, data, cookie, *, status=200, operation=OPERATION, origin=ORIGIN):
    body, _ = request(
        port, "PUT", f"/api/videos/{identifier}", data, cookie,
        {"Content-Type": "video/mp4", "Upload-Operation": operation, "Origin": origin}, status,
    )
    return body


def draft(port, cookie, title, *, status=201):
    body, _ = request(port, "POST", "/api/videos", {"title": title, "description": "短い説明"}, cookie, status=status)
    return body


def owner_rows(port, cookie):
    body, _ = request(port, "GET", "/api/videos?limit=50", cookie=cookie)
    return {video["id"]: video for video in body["videos"]}


def partial(port, identifier, cookie, *, length=24, tail=b"first"):
    connection = socket.create_connection(("127.0.0.1", port), timeout=10)
    headers = (
        f"PUT /api/videos/{identifier} HTTP/1.1\r\nHost: toro.test\r\n"
        f"Origin: {ORIGIN}\r\nCookie: {cookie}\r\n"
        f"Content-Type: video/mp4\r\nContent-Length: {length}\r\n"
        f"Upload-Operation: {OPERATION}\r\nExpect: 100-continue\r\n\r\n"
    ).encode()
    connection.sendall(headers)
    with connection.makefile("rb") as wire:
        assert wire.readline() == b"HTTP/1.1 100 Continue\r\n"
        assert wire.readline() == b"\r\n"
    connection.sendall(tail)
    return connection


def wait_for_partial(private, payload):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if any(path.read_bytes() == payload for path in private.glob("*.part")):
            return
        time.sleep(0.02)
    raise AssertionError("The partial original never reached private storage")


def check_catalog(port, alice, bob, visitor):
    first, _ = request(port, "GET", "/api/catalog?limit=2")
    assert [row["id"] for row in first["videos"]] == [video_id(3), video_id(2)]
    assert first["next"] == f"100.{video_id(2)}"
    second, _ = request(port, "GET", f"/api/catalog?limit=2&before={first['next']}")
    assert [row["id"] for row in second["videos"]] == [video_id(1), video_id(4)]
    assert second["next"] is None
    found, _ = request(port, "GET", "/api/catalog?q=%20SaMpLe%20&limit=2")
    assert [row["id"] for row in found["videos"]] == [video_id(2), video_id(1)]
    tail, _ = request(port, "GET", f"/api/catalog?q=sample&limit=2&before={found['next']}")
    assert [row["id"] for row in tail["videos"]] == [video_id(4)]
    assert tail["next"] is None
    for query in ("limit=0", "limit=51", "limit=10&", "q=" + "x" * 257, "before=bad"):
        request(port, "GET", f"/api/catalog?{query}", status=400)
    request(port, "GET", "/api/videos", status=401)
    request(port, "GET", "/api/videos", cookie=visitor, status=403)
    request(port, "GET", "/api/videos?limit=2&", cookie=alice, status=400)
    before = None
    seen = []
    while True:
        query = "?limit=2" if before is None else f"?limit=2&before={before}"
        page, _ = request(port, "GET", "/api/videos" + query, cookie=alice)
        ids = [row["id"] for row in page["videos"]]
        assert len(ids) == 2
        seen.extend(ids)
        assert len(seen) <= 6
        before = page["next"]
        if before is None:
            break
        assert before == ids[-1]
    assert seen == [video_id(n) for n in (10, 9, 8, 6, 4, 1)]
    alice_index = owner_rows(port, alice)
    bob_index = owner_rows(port, bob)
    assert set(alice_index) == {video_id(n) for n in (1, 4, 6, 8, 9, 10)}
    assert set(bob_index) == {video_id(n) for n in (2, 3, 7)}
    assert all(alice_index[video_id(n)]["processing"] == "draft" for n in (8, 9, 10))
    assert alice_index[video_id(1)]["processing"] == "ready"


def check_uploads(port, alice, bob, visitor, private):
    draft(port, None, "No session", status=401)
    draft(port, visitor, "No posting grant", status=403)
    identifier = draft(port, alice, "New draft")["id"]
    route = f"/api/videos/{identifier}"
    request(port, "PATCH", route, {"title": "Not mine"}, bob, status=404)
    edit, _ = request(port, "PATCH", route, {"title": "Edited"}, alice)
    assert (edit["title"], edit["description"]) == ("Edited", "短い説明")
    edit, _ = request(port, "PATCH", route, {"description": "Updated"}, alice)
    assert (edit["title"], edit["description"]) == ("Edited", "Updated")
    edit, _ = request(port, "PATCH", route, {"description": ""}, alice)
    assert (edit["title"], edit["description"]) == ("Edited", "")

    for method, path in (("POST", "/api/videos"), ("PATCH", route)):
        body, _ = request(
            port, method, path, {"title": "Cross-origin"}, alice,
            {"Origin": "https://other.test"}, status=403,
        )
        assert body == {"error": "origin_denied"}
        for duplicate in (b'{"title":"a","title":"b"}', b'{"title":"a","description":"","description":"b"}'):
            request(port, method, path, duplicate, alice, {"Content-Type": "application/json"}, status=400)
    request(port, "POST", "/api/videos", {"description": "No title"}, alice, status=400)

    upload(port, identifier, b"bytes", None, status=401)
    upload(port, identifier, b"bytes", visitor, status=403)
    upload(port, identifier, b"bytes", bob, status=404)
    upload(port, identifier, b"bytes", alice, status=403, origin="https://other.test")
    upload(port, identifier, b"x" * 65, alice, status=413)
    assert not list(private.iterdir())
    assert owner_rows(port, alice)[identifier]["processing"] == "draft"

    with partial(port, identifier, alice) as connection:
        wait_for_partial(private, b"first")
        connection.shutdown(socket.SHUT_WR)
        with connection.makefile("rb") as wire:
            assert wire.readline().split()[1:2] == [b"400"]
    assert owner_rows(port, alice)[identifier]["processing"] == "draft"
    assert not list(private.iterdir())

    with partial(port, identifier, alice) as connection:
        wait_for_partial(private, b"first")
        with connection.makefile("rb") as wire:
            assert wire.readline().split()[1:2] == [b"408"]
    assert owner_rows(port, alice)[identifier]["processing"] == "draft"
    assert not list(private.iterdir())

    content = b"from byte zero again!!!!"
    assert len(content) == 24
    committed = upload(port, identifier, content, alice)
    assert committed["processing"] == "queued"
    assert upload(port, identifier, content, alice) == committed
    upload(port, identifier, b"X" + content[1:], alice, status=409)
    upload(port, identifier, content, alice, status=409, operation="b2" * 16)
    originals = list(private.glob("*.mp4"))
    assert len(originals) == 1 and originals[0].read_bytes() == content
    assert not list(private.glob("*.part"))

    exact = draft(port, alice, "Exact byte boundary")["id"]
    upload(port, exact, b"x" * 64, alice)
    exhausted = draft(port, alice, "Disk exhausted")["id"]
    upload(port, exhausted, b"x" * 9, alice, status=507)
    assert owner_rows(port, alice)[exhausted]["processing"] == "draft"
    assert len(list(private.iterdir())) == 2
    return identifier, content, exhausted


def check_session(port, visitor, visitor_subject):
    request(port, "GET", "/auth/session", status=401)
    session, _ = request(port, "GET", "/auth/session", cookie=visitor)
    assert session == {"sub": visitor_subject}
    request(port, "POST", "/auth/logout", {}, visitor, {"Origin": "https://other.test"}, status=403)
    request(port, "GET", "/auth/session", cookie=visitor)
    _, clear = request(port, "POST", "/auth/logout", {}, visitor)
    assert "Max-Age=0" in clear
    request(port, "GET", "/auth/session", cookie=visitor, status=401)


def check_settings(build, env):
    def rejected(settings, expected):
        result = subprocess.run(
            [build / "toro"], env=settings, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 1 and expected in result.stdout, result

    for origin in ("http://toro.test", ORIGIN + "/", "https://"):
        rejected({**env, "TORO_ORIGIN": origin}, "TORO_ORIGIN")
    with tempfile.TemporaryDirectory() as directory:
        data = Path(directory)
        data.chmod(0o750)
        rejected({**env, "TORO_DATA": directory}, "TORO_DATA")
        assert not list(data.iterdir())


def main(build):
    with tempfile.TemporaryDirectory() as directory:
        data = Path(directory)
        private = data / "private"
        alice_subject = register(build, data, "alice")
        bob_subject = register(build, data, "bob")
        visitor_subject = register(build, data, "viewer")
        env = {
            **os.environ, "TORO_DATA": directory, "TORO_ORIGIN": ORIGIN, "TORO_PORT": "0",
            "TORO_POSTERS": f"{alice_subject}\n{bob_subject}", "TORO_APP_BYTES": "128",
            "TORO_INGRESS_BYTES": "64", "TORO_DISK_BYTES": "96", "TORO_UPLOAD_MS": "1500",
        }
        check_settings(build, env)
        subprocess.run(
            [build / "stage2-fixture"],
            env={**env, "TORO_FIXTURE_OWNER": alice_subject[1:], "TORO_FIXTURE_OTHER": bob_subject[1:]},
            check=True, timeout=120,
        )
        assert sorted(path.suffix for path in private.iterdir()) == [".mp4", ".part"]
        with server(build, env) as (port, process):
            assert not list(private.iterdir()), "Startup left uncommitted original or temp data"
            ui, _ = request(port, "GET", "/post")
            assert b'<span id="limit">64</span>' in ui
            request(port, "GET", "/post.js")
            alice = login(port, "alice")
            bob = login(port, "bob")
            visitor = login(port, "viewer")
            check_catalog(port, alice, bob, visitor)
            identifier, content, exhausted = check_uploads(port, alice, bob, visitor, private)
            check_session(port, visitor, visitor_subject)
            with partial(port, exhausted, alice, length=8) as connection:
                wait_for_partial(private, b"first")
                process.kill()
                process.wait(timeout=10)
        assert len(list(private.glob("*.part"))) == 1
        with server(build, env) as (port, _):
            assert not list(private.glob("*.part"))
            assert upload(port, identifier, content, alice)["processing"] == "queued"
            assert owner_rows(port, alice)[exhausted]["processing"] == "draft"
            upload(port, exhausted, b"x" * 9, alice, status=507)
            assert len(list(private.iterdir())) == 2
            upload(port, exhausted, b"x" * 8, alice)
            assert len(list(private.iterdir())) == 3
    print("stage2 ok (native Rune, sigil-db and HTTP)")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
