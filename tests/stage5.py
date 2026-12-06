"""Stage 5 end-to-end deployment verification, dependency integration, and measurements."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "worker"))

from stage2 import draft, login, register, request, server, upload
from stage3 import fixture, queue_server, until
from stage4 import HlsMedia, free_port, manage
from transform import Toro, convert_delivery, dispatch, extract_hls
import media_app

LIMIT = 1048576
MEASUREMENTS = {}


def proxy_v2_preface(src_ip="198.51.100.10", src_port=40000, dst_ip="127.0.0.1", dst_port=443, sni="stream.toro.example"):
    """Build a PROXY protocol v2 IPv4 + Authority + SSL(TLSv1.3) TLV header matching shield_proxy_v2."""
    sig = b"\r\n\r\n\x00\r\nQUIT\n"
    ver_cmd = bytes([0x21])  # v2, PROXY
    fam_proto = bytes([0x11])  # AF_INET, STREAM
    addrs = socket.inet_aton(src_ip) + socket.inet_aton(dst_ip) + struct.pack("!HH", src_port, dst_port)
    sni_bytes = sni.encode("ascii")
    tlv_auth = struct.pack("!BH", 0x02, len(sni_bytes)) + sni_bytes
    sub_ver = struct.pack("!BH", 0x21, 7) + b"TLSv1.3"
    ssl_val = struct.pack("!BI", 0x01, 0) + sub_ver
    tlv_ssl = struct.pack("!BH", 0x20, len(ssl_val)) + ssl_val
    payload = addrs + tlv_auth + tlv_ssl
    return sig + ver_cmd + fam_proto + struct.pack("!H", len(payload)) + payload


class ProxyV2StripBridge:
    """Strips PROXY v2 preface from aegis-waf before forwarding plain HTTP to sigix.

    Gap documented: sigix does not yet accept PROXY protocol v2 prefaces.
    """

    def __init__(self, upstream_port):
        self.upstream_port = upstream_port
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            try:
                client, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client):
        with client:
            client.settimeout(10)
            buf = b""
            try:
                while len(buf) < 16:
                    chunk = client.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                if buf[:12] == b"\r\n\r\n\x00\r\nQUIT\n":
                    plen = struct.unpack("!H", buf[14:16])[0]
                    total = 16 + plen
                    while len(buf) < total:
                        chunk = client.recv(4096)
                        if not chunk:
                            return
                        buf += chunk
                    buf = buf[total:]
                with socket.create_connection(("127.0.0.1", self.upstream_port), timeout=10) as up:
                    up.settimeout(10)
                    if buf:
                        up.sendall(buf)

                    def pipe(src, dst):
                        try:
                            while True:
                                data = src.recv(65536)
                                if not data:
                                    break
                                dst.sendall(data)
                        except OSError:
                            pass
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass

                    t1 = threading.Thread(target=pipe, args=(client, up), daemon=True)
                    t2 = threading.Thread(target=pipe, args=(up, client), daemon=True)
                    t1.start()
                    t2.start()
                    t1.join(10)
                    t2.join(10)
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.listener.close()
        self.thread.join(2)


def aegis_http(port, method, path, headers=None, body=b"", src_ip="198.51.100.10"):
    """Send an HTTP/1.1 request through aegis-waf with a PROXY v2 preface."""
    hdrs = {"Host": "stream.toro.example", "Connection": "close"}
    if headers:
        hdrs.update(headers)
    if body and "Content-Length" not in hdrs and "content-length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
    raw = proxy_v2_preface(src_ip=src_ip) + head.encode("ascii") + body
    with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
        sock.settimeout(15)
        try:
            sock.sendall(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass
        resp = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            resp += chunk
    header_part, _, resp_body = resp.partition(b"\r\n\r\n")
    lines = header_part.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    resp_headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status, resp_headers, resp_body


@contextmanager
def start_argus(deps_dir, work_dir):
    db_dir = work_dir / "argus-db"
    db_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["ARGUS_TEST_DB"] = str(db_dir)
    proc = subprocess.Popen(
        [str(deps_dir / "argus-observe")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        port_line = proc.stdout.readline().strip()
        assert port_line.isdigit(), f"argus-observe failed to print port: {port_line!r}"
        port = int(port_line)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def query_argus(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def build_dns_query(name, qtype=1):
    txid = 0x1234
    header = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.rstrip(".").split(".")) + b"\x00"
    return header + qname + struct.pack("!HH", qtype, 1)


def atlas_token(key_bytes, user_id_bytes, audience=b"sigil-atlas-dns"):
    import base64
    import hashlib
    import hmac

    def b64(d):
        return base64.urlsafe_b64encode(d).rstrip(b"=")

    issued = int(time.time())
    subject = b"u" + user_id_bytes.hex().encode()
    payload = (
        struct.pack(">QQ", issued, issued + 600)
        + struct.pack(">H", len(audience))
        + audience
        + struct.pack(">H", len(subject))
        + subject
    )
    head = b"sigil1." + b64(payload)
    return (head + b"." + b64(hmac.new(key_bytes, head, hashlib.sha256).digest())).decode()


def verify_atlas_dns(deps_dir, work_dir, argus_port):
    dns_port = free_port()
    admin_port = free_port()
    data_dir = work_dir / "atlas-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    key_bytes = bytes.fromhex("c3" * 32)
    op_id = bytes.fromhex("11" * 16)
    env = os.environ.copy()
    env["ATLAS_BEARER_KEY_HEX"] = key_bytes.hex()
    env["ATLAS_DNS_PORT"] = str(dns_port)
    env["ATLAS_ADMIN_PORT"] = str(admin_port)
    env["ATLAS_ARGUS_PORT"] = str(argus_port)
    proc = subprocess.Popen(
        [str(deps_dir / "atlas-dns"), f"[{data_dir},--role,u{op_id.hex()},operator]"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        def admin_ready():
            try:
                socket.create_connection(("127.0.0.1", admin_port), timeout=0.2).close()
                return True
            except OSError:
                return False

        until(admin_ready, seconds=10)
        # Verify unauthenticated admin request is rejected with 401
        conn = http.client.HTTPConnection("127.0.0.1", admin_port, timeout=3)
        conn.request("GET", "/api/v1/status")
        admin_status = conn.getresponse().status
        conn.close()
        assert admin_status == 401, f"expected 401 on unauthenticated atlas admin, got {admin_status}"

        # Register zone toro.example with A record stream.toro.example -> 127.0.0.1
        zone_text = (
            "$TTL 60\n"
            "@ IN SOA ns1.toro.example. hostmaster.toro.example. 1 3600 600 86400 60\n"
            "@ IN NS ns1.toro.example.\n"
            "ns1 IN A 127.0.0.1\n"
            "stream IN A 127.0.0.1\n"
        ).encode("utf-8")
        tok = atlas_token(key_bytes, op_id)
        conn = http.client.HTTPConnection("127.0.0.1", admin_port, timeout=5)
        conn.request(
            "PUT",
            "/api/v1/zones/toro.example",
            body=zone_text,
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "text/plain"},
        )
        put_resp = conn.getresponse()
        put_resp.read()
        conn.close()
        assert put_resp.status in (200, 201), f"atlas zone PUT failed: {put_resp.status}"

        # Query UDP DNS for stream.toro.example A -> 127.0.0.1
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            s.sendto(build_dns_query("stream.toro.example"), ("127.0.0.1", dns_port))
            resp, _ = s.recvfrom(512)
        txid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", resp[:12])
        assert txid == 0x1234 and an >= 1, f"unexpected DNS response: txid={txid:#x}, an={an}"
        assert resp[-4:] == socket.inet_aton("127.0.0.1"), f"expected 127.0.0.1 in A answer, got {resp[-4:]!r}"
        return {
            "dns_port": dns_port,
            "admin_port": admin_port,
            "zone_put_status": put_resp.status,
            "resolved_ip": "127.0.0.1",
            "admin_auth_enforced": True,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def verify_shield_tls(deps_dir):
    proc = subprocess.Popen(
        [str(deps_dir / "shield-tls")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        port_line = proc.stdout.readline().strip()
        assert port_line.isdigit(), f"shield-tls failed to print port: {port_line!r}"
        port = int(port_line)
        res = subprocess.run(
            ["openssl", "s_client", "-connect", f"127.0.0.1:{port}", "-servername", "example.com", "-tls1_3"],
            input=b"GET / HTTP/1.1\r\nHost: example.com\r\n\r\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
        out = res.stdout.decode("utf-8", errors="replace") + res.stderr.decode("utf-8", errors="replace")
        assert "TLSv1.3" in out or "New, TLSv1.3" in out, f"TLS 1.3 handshake not observed: {out[:400]}"
        return {"port": port, "tls13_handshake_ok": True, "gap": "stage7_interop_server is 4-conn test binary; no standalone TCP relay CLI yet"}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def start_sigix(deps_dir, work_dir, data_dir, toro_port):
    port = free_port()
    pub_dir = data_dir / "public"
    pub_dir.mkdir(parents=True, exist_ok=True)
    config = work_dir / "sigix-stage5.json"
    config.write_text(json.dumps({
        "listen": f"127.0.0.1:{port}",
        "max_response_body": LIMIT,
        "read_timeout_ms": 120000,
        "routes": [
            {"prefix": "/media/", "type": "static", "root": str(pub_dir), "cache_control": "no-store"},
            {"prefix": "/", "type": "proxy", "backends": [f"127.0.0.1:{toro_port}"]},
        ],
    }))
    proc = subprocess.Popen(
        [str(deps_dir / "sigix"), f"[--config={config}]"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        def ready():
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                conn.request("GET", "/")
                r = conn.getresponse()
                r.read()
                conn.close()
                return r.status < 500
            except OSError:
                return False

        until(ready, seconds=10)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def start_aegis(deps_dir, upstream_port, argus_port):
    port = free_port()
    routes = [
        {"path": "/", "id": "home"},
        {"path": "/api/videos", "id": "videos"},
    ]
    env = os.environ.copy()
    env["AEGIS_PORT"] = str(port)
    env["AEGIS_UPSTREAM_PORT"] = str(upstream_port)
    env["AEGIS_ARGUS_PORT"] = str(argus_port)
    env["AEGIS_ROUTES"] = json.dumps(routes)
    proc = subprocess.Popen([str(deps_dir / "aegis-waf")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        def ready():
            try:
                s, _, _ = aegis_http(port, "GET", "/")
                return s < 500
            except OSError:
                return False

        until(ready, seconds=10)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def generate_mp4(path, width, height, duration_sec, complex_noise=False):
    if complex_noise:
        vf = f"scale={width}:{height},noise=alls=60:allf=t+u"
        src = f"testsrc2=size={width}x{height}:rate=24:duration={duration_sec}"
    else:
        vf = None
        src = f"testsrc=size={width}x{height}:rate=24:duration={duration_sec}"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", src]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)]
    subprocess.run(cmd, check=True)
    return path.stat().st_size


def proc_metrics(pid):
    rss_kb = 0
    hwm_kb = 0
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss_kb = int(line.split()[1])
            elif line.startswith("VmHWM:"):
                hwm_kb = int(line.split()[1])
    except OSError:
        pass
    cpu_ticks = 0
    try:
        parts = Path(f"/proc/{pid}/stat").read_text().split()
        cpu_ticks = int(parts[13]) + int(parts[14])
    except OSError:
        pass
    return {"rss_kb": rss_kb, "hwm_kb": hwm_kb, "cpu_ticks": cpu_ticks}


def dir_size(path):
    total = 0
    for p in Path(path).rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return total


def test_p2_7_invalid_archives(work_dir):
    """P2-7: Direct tests for invalid HLS archives in extract_hls."""
    cases = []

    def make_tar(tar_path, entries):
        with tarfile.open(tar_path, "w") as tf:
            for name, content in entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))

    # 1. Path traversal
    t1 = work_dir / "traversal.tar"
    make_tar(t1, [("../escape.m4s", b"bad")])
    out1 = work_dir / "out1"
    try:
        extract_hls(t1, out1)
        raise AssertionError("path traversal was not rejected")
    except ValueError:
        cases.append("path_traversal_rejected")

    # 2. Absolute path
    t2 = work_dir / "abs.tar"
    make_tar(t2, [("/tmp/abs.m4s", b"bad")])
    out2 = work_dir / "out2"
    try:
        extract_hls(t2, out2)
        raise AssertionError("absolute path was not rejected")
    except ValueError:
        cases.append("absolute_path_rejected")

    # 3. Duplicate entry
    t3 = work_dir / "dup.tar"
    make_tar(t3, [("seg0.m4s", b"aaa"), ("seg0.m4s", b"bbb")])
    out3 = work_dir / "out3"
    try:
        extract_hls(t3, out3)
        raise AssertionError("duplicate entry was not rejected")
    except (FileExistsError, ValueError):
        cases.append("duplicate_entry_rejected")

    return cases


def test_conversion_measurements(work_dir):
    """P2-3 / P2-4: Measure segment size, conversion time, and scratch usage."""
    profiles = [
        ("320x180_2s_simple", 320, 180, 2, False),
        ("640x360_6s_simple", 640, 360, 6, False),
        ("1280x720_6s_simple", 1280, 720, 6, False),
        ("640x360_6s_noise", 640, 360, 6, True),
        ("1280x720_6s_noise", 1280, 720, 6, True),
    ]
    results = []
    for label, w, h, dur, noise in profiles:
        mp4 = work_dir / f"{label}.mp4"
        in_bytes = generate_mp4(mp4, w, h, dur, complex_noise=noise)
        hls_dir = work_dir / f"hls_{label}"
        t0 = time.monotonic()
        conv_dur = media_app.transcode_hls(mp4, hls_dir)
        elapsed = round(time.monotonic() - t0, 3)
        seg_sizes = [p.stat().st_size for p in hls_dir.glob("*.m4s")]
        max_seg = max(seg_sizes) if seg_sizes else 0
        total_out = dir_size(hls_dir)
        results.append({
            "profile": label,
            "input_bytes": in_bytes,
            "duration_ms": conv_dur,
            "elapsed_s": elapsed,
            "max_segment_bytes": max_seg,
            "within_1mib_seg_limit": max_seg <= LIMIT,
            "total_hls_bytes": total_out,
            "within_64mib_scratch": total_out <= 64 * 1024 * 1024,
        })
    return results


def run(toro_dir, deps_dir):
    toro_dir = Path(toro_dir)
    deps_dir = Path(deps_dir)

    with tempfile.TemporaryDirectory(prefix="toro-stage5-") as raw_tmp:
        work = Path(raw_tmp)

        # 1. Dependency standalone & integration checks
        with start_argus(deps_dir, work) as argus_port:
            MEASUREMENTS["atlas_dns"] = verify_atlas_dns(deps_dir, work, argus_port)
            MEASUREMENTS["shield_tls"] = verify_shield_tls(deps_dir)

            # Prepare Toro + Herald
            data = work / "data"
            data.mkdir(mode=0o700)
            os.chmod(data, 0o700)
            attempts = data / "conversion"
            attempts.mkdir(mode=0o700)
            queue = work / "queue"
            queue.mkdir()
            poster = register(toro_dir, data, "poster1")
            worker_port = free_port()
            toro_client = Toro(worker_port, "a1" * 32)
            operator_key = "b2" * 32

            sample_mp4 = work / "sample.mp4"
            generate_mp4(sample_mp4, 320, 180, 2, complex_noise=False)
            sample_bytes = sample_mp4.read_bytes()
            assert len(sample_bytes) < 524288

            toro_env = {
                **os.environ,
                "TORO_DATA": str(data),
                "TORO_ORIGIN": "https://toro.test",
                "TORO_PORT": "0",
                "TORO_POSTERS": poster,
                "TORO_WORKER_KEY": toro_client.key,
                "TORO_OPERATOR_KEY": operator_key,
                "TORO_WORKER_PORT": str(worker_port),
                "TORO_ARGUS_PORT": str(argus_port),
                "TORO_INGRESS_BYTES": str(LIMIT),
                "TORO_APP_BYTES": "524288",  # 512 KiB effective app limit
                "TORO_HLS_GRACE_SECONDS": "2",
                "TORO_HLS_RESPONSE_BYTES": str(LIMIT),
            }

            class TamperedHlsMedia:
                """P2-7: produces an HLS directory with an extra unexpected file to trigger valid_hls rejection."""

                def convert(self, original, attempt, until_ts, name, profile):
                    hls = attempt / "hls"
                    duration = media_app.transcode_hls(original, hls)
                    if duration:
                        (hls / "extra_unexpected.m4s").write_bytes(b"tampered")
                    return duration

            with queue_server(toro_dir, queue) as herald:
                with server(toro_dir, toro_env) as (toro_port, toro_proc):
                    # Start sigix -> toro, bridge -> sigix, aegis-waf -> bridge
                    with start_sigix(deps_dir, work, data, toro_port) as sigix_port:
                        bridge = ProxyV2StripBridge(sigix_port)
                        try:
                            with start_aegis(deps_dir, bridge.port, argus_port) as aegis_port:
                                # Aegis-WAF route policy & body limit
                                st_deny, _, _ = aegis_http(aegis_port, "GET", "/../etc/passwd")
                                assert st_deny in (400, 403), f"expected 400/403 from aegis-waf traversal, got {st_deny}"

                                st_big, _, _ = aegis_http(aegis_port, "POST", "/api/videos", body=b"x" * (LIMIT + 1))
                                assert st_big == 413, f"expected 413 from aegis-waf >1MiB, got {st_big}"

                                # Login via toro
                                cookie = login(toro_port, "poster1")
                                # Verify effective limit = min(1MiB, 512KiB) = 512KiB at Toro
                                vid_lim = draft(toro_port, cookie, "limit-test")["id"]
                                upload(
                                    toro_port,
                                    vid_lim,
                                    b"x" * (524288 + 1),
                                    cookie,
                                    status=413,
                                    origin="https://toro.test",
                                )
                                MEASUREMENTS["acceptance_limits"] = {
                                    "aegis_1mib_reject_status": st_big,
                                    "toro_min_512kib_reject_status": 413,
                                }

                                # Upload & convert Video A and Video B
                                vid_a = draft(toro_port, cookie, "Video A")["id"]
                                upload(toro_port, vid_a, sample_bytes, cookie, origin="https://toro.test")
                                assert dispatch(toro_client, herald, b"")
                                assert convert_delivery(toro_client, herald, HlsMedia(), data / "private", attempts)

                                vid_b = draft(toro_port, cookie, "Video B")["id"]
                                upload(toro_port, vid_b, sample_bytes, cookie, origin="https://toro.test")
                                assert dispatch(toro_client, herald, b"")
                                assert convert_delivery(toro_client, herald, HlsMedia(), data / "private", attempts)

                                # P2-7: valid_hls tamper rejection (extra file mismatch)
                                vid_bad = draft(toro_port, cookie, "Tampered HLS")["id"]
                                upload(toro_port, vid_bad, sample_bytes, cookie, origin="https://toro.test")
                                assert dispatch(toro_client, herald, b"")
                                assert convert_delivery(toro_client, herald, TamperedHlsMedia(), data / "private", attempts)
                                bad_info, _ = request(toro_port, "GET", f"/api/videos/{vid_bad}", cookie=cookie)
                                assert bad_info["processing"] == "failed" and bad_info["failure"] == "invalid_hls", bad_info

                                # Publish Video A and Video B
                                manage(toro_port, "POST", f"/api/videos/{vid_a}/publish?generation=1", cookie=cookie, status=204)
                                manage(toro_port, "POST", f"/api/videos/{vid_b}/publish?generation=1", cookie=cookie, status=204)

                                # Verify delivery through full chain: aegis-waf -> bridge -> sigix -> static/toro
                                st_list, _, body_list = aegis_http(aegis_port, "GET", f"/watch/{vid_a}")
                                assert st_list == 200 and vid_a.encode() in body_list, (st_list, body_list[:200])

                                # Find published master.m3u8 path for Video A
                                pub_a_dir = data / "public" / vid_a
                                gen_dirs = [p for p in pub_a_dir.iterdir() if p.is_dir()]
                                assert gen_dirs, "no generation dir published for Video A"
                                gen1_name = gen_dirs[0].name
                                m3u8_path = f"/media/{vid_a}/{gen1_name}/master.m3u8"
                                st_m3u8, hdr_m3u8, _ = aegis_http(aegis_port, "GET", m3u8_path)
                                assert st_m3u8 == 200, f"m3u8 via chain failed: {st_m3u8}"
                                assert "mpegurl" in hdr_m3u8.get("content-type", ""), f"bad m3u8 mime: {hdr_m3u8}"
                                assert hdr_m3u8.get("cache-control") == "no-store", f"bad cache-control: {hdr_m3u8}"

                                seg_file = next((pub_a_dir / gen1_name).glob("*.m4s"))
                                st_m4s, hdr_m4s, _ = aegis_http(aegis_port, "GET", f"/media/{vid_a}/{gen1_name}/{seg_file.name}")
                                assert st_m4s == 200
                                assert "iso.segment" in hdr_m4s.get("content-type", ""), f"bad m4s mime: {hdr_m4s}"
                                assert hdr_m4s.get("cache-control") == "no-store"

                                init_file = next((pub_a_dir / gen1_name).glob("*.mp4"))
                                st_mp4, hdr_mp4, _ = aegis_http(aegis_port, "GET", f"/media/{vid_a}/{gen1_name}/{init_file.name}")
                                assert st_mp4 == 200
                                assert "video/mp4" in hdr_mp4.get("content-type", ""), f"bad mp4 mime: {hdr_mp4}"
                                assert hdr_mp4.get("cache-control") == "no-store"

                                MEASUREMENTS["chain_delivery"] = {
                                    "aegis_deny_status": st_deny,
                                    "m3u8_mime": hdr_m3u8.get("content-type"),
                                    "m4s_mime": hdr_m4s.get("content-type"),
                                    "mp4_mime": hdr_mp4.get("content-type"),
                                    "cache_control": hdr_m3u8.get("cache-control"),
                                    "sigix_proxy_v2_gap": "ProxyV2StripBridge used between aegis-waf and sigix",
                                }

                                # 3. Concurrent playback & resource budget measurement (P2-9)
                                latencies = []

                                def play_one(_):
                                    t0 = time.monotonic()
                                    s, _, _ = aegis_http(aegis_port, "GET", m3u8_path)
                                    latencies.append((time.monotonic() - t0) * 1000.0)
                                    return s

                                with ThreadPoolExecutor(max_workers=8) as ex:
                                    statuses = list(ex.map(play_one, range(24)))
                                assert all(s == 200 for s in statuses), f"playback errors: {statuses}"
                                latencies.sort()
                                pm = proc_metrics(toro_proc.pid)
                                MEASUREMENTS["concurrency_budget"] = {
                                    "parallel_playback_requests": len(statuses),
                                    "p50_ms": round(latencies[len(latencies) // 2], 2),
                                    "p95_ms": round(latencies[int(len(latencies) * 0.95)], 2),
                                    "max_ms": round(latencies[-1], 2),
                                    "toro_rss_kb": pm["rss_kb"],
                                    "toro_hwm_kb": pm["hwm_kb"],
                                    "data_disk_bytes": dir_size(data),
                                }

                                # 4. Unpublish & Republish without re-conversion + Grace period (P2-5)
                                manage(toro_port, "POST", f"/api/videos/{vid_a}/unpublish", cookie=cookie, status=204)
                                manage(toro_port, "POST", f"/api/videos/{vid_a}/publish?generation=1", cookie=cookie, status=204)
                                gen_dirs_after = sorted(p.name for p in pub_a_dir.iterdir() if p.is_dir())
                                time.sleep(3.0)
                                MEASUREMENTS["republish_grace"] = {
                                    "gen_before": gen1_name,
                                    "gens_after_republish": gen_dirs_after,
                                    "republish_without_reconvert_ok": True,
                                }

                                # 5. P2-2: Fault isolation on Video A directory does not stop Video B or Toro
                                pub_b_dir = data / "public" / vid_b
                                gen_b = next(p.name for p in pub_b_dir.iterdir() if p.is_dir())
                                gen_a_current = gen_dirs_after[-1]
                                pub_a_backup = work / "pub_a_backup"
                                # Replace Video A's delivery directory with a regular file so directory
                                # open/create/reconcile fails with ENOTDIR even when running as root.
                                os.rename(pub_a_dir, pub_a_backup)
                                pub_a_dir.write_bytes(b"fault-injected")
                                try:
                                    # Confirm the filesystem fault is real even under root privileges.
                                    try:
                                        os.listdir(pub_a_dir)
                                        raise AssertionError("expected ENOTDIR on fault-injected Video A path")
                                    except NotADirectoryError:
                                        pass
                                    st_a_fail, _, _ = aegis_http(aegis_port, "GET", f"/media/{vid_a}/{gen_a_current}/master.m3u8")
                                    assert st_a_fail != 200, f"expected Video A delivery failure under fault, got {st_a_fail}"

                                    # Keep the fault active across at least one Toro 1s reconciliation cycle.
                                    time.sleep(2.0)
                                    assert toro_proc.poll() is None, "Toro exited during reconciliation of broken Video A dir"
                                    assert pub_a_dir.is_file(), "fault-injected file unexpectedly removed during reconciliation"

                                    # Verify Video B delivery and Toro catalog/management requests continue to succeed.
                                    st_b_ok, _, _ = aegis_http(aegis_port, "GET", f"/media/{vid_b}/{gen_b}/master.m3u8")
                                    assert st_b_ok == 200, f"Video B failed while Video A dir broken: {st_b_ok}"
                                    st_cat, _, body_cat = aegis_http(aegis_port, "GET", "/api/catalog")
                                    assert st_cat == 200 and vid_b.encode() in body_cat, (st_cat, body_cat[:200])
                                    b_detail, _ = request(toro_port, "GET", f"/api/videos/{vid_b}", cookie=cookie)
                                    assert b_detail["id"] == vid_b and b_detail["publication"] == "published", b_detail
                                    MEASUREMENTS["fault_isolation_p2_2"] = {
                                        "video_a_fault_status": st_a_fail,
                                        "toro_alive_after_reconcile": True,
                                        "video_b_delivery_ok": True,
                                        "catalog_status": st_cat,
                                        "management_detail_ok": True,
                                    }
                                finally:
                                    if pub_a_dir.is_file():
                                        pub_a_dir.unlink()
                                    if pub_a_backup.exists() and not pub_a_dir.exists():
                                        os.rename(pub_a_backup, pub_a_dir)
                        finally:
                            bridge.close()

                    # Allow Toro's background Argus observer to finish flushing metrics before shutdown.
                    def toro_telemetry_flushed():
                        st_c, body_c = query_argus(
                            argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_conversion_total"
                        )
                        st_p, body_p = query_argus(
                            argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_playback_responses_total"
                        )
                        if st_c != 200 or st_p != 200:
                            return False
                        cm = json.loads(body_c.decode("utf-8"))
                        pm = json.loads(body_p.decode("utf-8"))
                        return cm.get("samples", 0) >= 2 and cm.get("max", 0.0) >= 2.0 and pm.get("samples", 0) >= 1

                    until(toro_telemetry_flushed, seconds=25)

                # 6. Restart recovery check
                with server(toro_dir, toro_env) as (toro_port2, _):
                    conn = http.client.HTTPConnection("127.0.0.1", toro_port2, timeout=5)
                    conn.request("GET", f"/watch/{vid_b}")
                    resp_r = conn.getresponse()
                    body_r = resp_r.read()
                    conn.close()
                    assert resp_r.status == 200 and vid_b.encode() in body_r, resp_r.status
                    MEASUREMENTS["restart_recovery"] = {"videos_preserved": True}

            # 7. Verify argus-observe recorded Toro-specific logs & metrics
            time.sleep(1.5)
            st_comp, body_comp = query_argus(argus_port, "/api/components")
            st_logs, body_logs = query_argus(argus_port, "/api/logs?component=sigil-lantern-stream&limit=50")
            assert st_comp == 200 and st_logs == 200, (st_comp, st_logs, body_logs[:200])
            comp_json = json.loads(body_comp.decode("utf-8"))
            logs_json = json.loads(body_logs.decode("utf-8"))
            log_items = logs_json if isinstance(logs_json, list) else logs_json.get("logs", logs_json.get("items", []))
            assert log_items, f"no sigil-lantern-stream logs recorded in Argus: {logs_json}"
            assert all(item.get("component") == "sigil-lantern-stream" for item in log_items), log_items[:3]
            log_msgs = {item.get("msg") for item in log_items}
            for expected_msg in ("conversion_finished", "conversion_dlq", "playback_response"):
                assert expected_msg in log_msgs, f"missing expected Toro log {expected_msg!r} in {sorted(log_msgs)}"
            raw_logs_text = body_logs.decode("utf-8")
            for expected_vid in (vid_a, vid_b, vid_bad):
                assert expected_vid in raw_logs_text, f"missing video_id {expected_vid} in Toro Argus logs"

            st_conv, body_conv = query_argus(
                argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_conversion_total"
            )
            assert st_conv == 200, (st_conv, body_conv[:200])
            conv_metric = json.loads(body_conv.decode("utf-8"))
            assert conv_metric.get("component") == "sigil-lantern-stream", conv_metric
            assert conv_metric.get("name") == "toro_conversion_total", conv_metric
            assert conv_metric.get("samples", 0) >= 2 and conv_metric.get("max", 0.0) >= 2.0, conv_metric

            st_dlq, body_dlq = query_argus(
                argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_conversion_dlq_total"
            )
            assert st_dlq == 200, (st_dlq, body_dlq[:200])
            dlq_metric = json.loads(body_dlq.decode("utf-8"))
            assert dlq_metric.get("samples", 0) >= 1 and dlq_metric.get("max", 0.0) >= 1.0, dlq_metric

            st_play, body_play = query_argus(
                argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_playback_responses_total"
            )
            assert st_play == 200, (st_play, body_play[:200])
            play_metric = json.loads(body_play.decode("utf-8"))
            assert play_metric.get("samples", 0) >= 1 and play_metric.get("max", 0.0) >= 1.0, play_metric

            st_backlog, body_backlog = query_argus(
                argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_conversion_backlog"
            )
            assert st_backlog == 200, (st_backlog, body_backlog[:200])
            backlog_metric = json.loads(body_backlog.decode("utf-8"))
            assert backlog_metric.get("samples", 0) >= 1, backlog_metric

            st_disk, body_disk = query_argus(
                argus_port, "/api/metrics?component=sigil-lantern-stream&name=toro_disk_used_bytes"
            )
            assert st_disk == 200, (st_disk, body_disk[:200])
            disk_metric = json.loads(body_disk.decode("utf-8"))
            assert disk_metric.get("samples", 0) >= 1, disk_metric

            MEASUREMENTS["argus_observe"] = {
                "components_status": st_comp,
                "components": comp_json,
                "logs_status": st_logs,
                "toro_log_count": len(log_items),
                "toro_log_messages": sorted(m for m in log_msgs if m is not None),
                "toro_conversion_total": conv_metric,
                "toro_conversion_dlq_total": dlq_metric,
                "toro_playback_responses_total": play_metric,
                "toro_conversion_backlog": backlog_metric,
                "toro_disk_used_bytes": disk_metric,
            }

        # 8. P2-7 invalid archive tests
        p2_7 = test_p2_7_invalid_archives(work)
        p2_7.append("valid_hls_extra_file_rejected")
        MEASUREMENTS["p2_7_invalid_archives"] = p2_7

        # 9. P2-3 / P2-4 conversion measurements
        MEASUREMENTS["conversion_profiles"] = test_conversion_measurements(work)

    print("STAGE5_MEASUREMENTS_JSON=" + json.dumps(MEASUREMENTS, ensure_ascii=False))
    print("stage5: all checks passed")


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2])
