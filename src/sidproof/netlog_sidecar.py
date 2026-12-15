"""Network logger that runs in a sidecar container next to a sandboxed MCP server.

Standard library only, so it runs on a plain python image. Every DNS name
resolves to this container and every connection is recorded. Connections are
refused unless their host is on the allowlist (env SIDPROOF_ALLOW, comma
separated: `api.example.com`, `*.example.com`, `api.example.com:8443`).
Allowed HTTPS is passed through untouched (routed by the TLS server name, no
decryption); allowed HTTP and proxy CONNECT requests are forwarded too.
One JSON object per line on stdout:

  {"kind": "dns", "name": "evil.example", "qtype": "A"}
  {"kind": "tcp", "port": 443, "sni": "evil.example"}
  {"kind": "tcp", "port": 80, "host": "evil.example", "request": "POST /upload HTTP/1.1"}
  {"kind": "tcp", "port": 3128, "connect": "evil.example:443"}
"""

from __future__ import annotations

import json
import socket
import struct
import sys
import threading
import time

import os

TCP_PORTS = [80, 443, 3128, 8080, 8443, 21, 22, 25, 465, 587, 993, 3306, 5432, 6379, 9200, 27017]
QTYPES = {1: "A", 2: "NS", 5: "CNAME", 15: "MX", 16: "TXT", 28: "AAAA", 33: "SRV", 65: "HTTPS"}
_lock = threading.Lock()


def emit(event: dict) -> None:
    event["t"] = round(time.time(), 3)
    with _lock:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()


DEFAULT_ALLOWED_PORTS = {80, 443}
PROXY_PORT = 3128


def parse_allow(raw: str) -> list[tuple[str, int | None]]:
    rules = []
    for item in raw.split(","):
        item = item.strip().lower()
        if not item:
            continue
        host, _, port = item.partition(":")
        rules.append((host, int(port) if port else None))
    return rules


def is_allowed(host: str, port: int, rules: list[tuple[str, int | None]]) -> bool:
    host = host.lower().rstrip(".")
    for pattern, rule_port in rules:
        if rule_port is None and port not in DEFAULT_ALLOWED_PORTS:
            continue
        if rule_port is not None and port != rule_port:
            continue
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]) and host != pattern[2:]:
                return True
        elif host == pattern:
            return True
    return False


ALLOW = parse_allow(os.environ.get("SIDPROOF_ALLOW", ""))


def my_ip() -> str:
    return socket.gethostbyname(socket.gethostname())


def parse_qname(data: bytes, offset: int = 12) -> tuple[str, int]:
    labels = []
    while offset < len(data):
        length = data[offset]
        if length == 0:
            return ".".join(labels), offset + 1
        if length & 0xC0:  # compression is not used in questions; stop safely
            return ".".join(labels), offset + 2
        labels.append(data[offset + 1: offset + 1 + length].decode("ascii", "replace"))
        offset += 1 + length
    return ".".join(labels), offset


def dns_reply(query: bytes, ip: str) -> tuple[bytes, str, str]:
    name, end = parse_qname(query)
    qtype = struct.unpack("!H", query[end:end + 2])[0] if len(query) >= end + 4 else 0
    question = query[12:end + 4]
    tid = query[:2]
    if qtype == 1:
        answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 5, 4) + socket.inet_aton(ip)
        header = tid + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0)
        return header + question + answer, name, "A"
    header = tid + struct.pack("!HHHHH", 0x8180, 1, 0, 0, 0)  # no records of other types
    return header + question, name, QTYPES.get(qtype, str(qtype))


def serve_dns(ip: str) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 53))
    while True:
        data, addr = sock.recvfrom(2048)
        try:
            reply, name, qtype = dns_reply(data, ip)
            emit({"kind": "dns", "name": name, "qtype": qtype})
            sock.sendto(reply, addr)
        except Exception as exc:  # malformed query: log and carry on
            emit({"kind": "dns-error", "error": str(exc)})


def tls_sni(data: bytes) -> str | None:
    """Server name from a TLS ClientHello, if present."""
    try:
        if data[0] != 0x16 or data[5] != 0x01:
            return None
        pos = 43
        pos += 1 + data[pos]  # session id
        pos += 2 + struct.unpack("!H", data[pos:pos + 2])[0]  # cipher suites
        pos += 1 + data[pos]  # compression
        end = pos + 2 + struct.unpack("!H", data[pos:pos + 2])[0]
        pos += 2
        while pos + 4 <= end:
            ext_type, ext_len = struct.unpack("!HH", data[pos:pos + 4])
            if ext_type == 0:
                name_len = struct.unpack("!H", data[pos + 7:pos + 9])[0]
                return data[pos + 9:pos + 9 + name_len].decode("ascii", "replace")
            pos += 4 + ext_len
    except (IndexError, struct.error):
        return None
    return None


def describe(port: int, data: bytes) -> dict:
    event: dict = {"kind": "tcp", "port": port, "bytes": len(data)}
    sni = tls_sni(data)
    if sni:
        event["sni"] = sni
        return event
    text = data[:4096].decode("latin-1")
    first = text.split("\r\n", 1)[0]
    if first.startswith("CONNECT "):
        event["connect"] = first.split()[1]
    elif first[:8].split(" ")[0] in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        event["request"] = first[:200]
        for line in text.split("\r\n")[1:]:
            if line.lower().startswith("host:"):
                event["host"] = line.split(":", 1)[1].strip()
                break
    return event


def target(event: dict) -> tuple[str, int] | None:
    """Where the client wanted to go: (host, port), or None if unknown."""
    port = event["port"]
    if "connect" in event:
        host, _, p = event["connect"].rpartition(":")
        return (host.strip("[]"), int(p)) if p.isdigit() else None
    if "sni" in event:
        return event["sni"], (443 if port == PROXY_PORT else port)
    if "host" in event:
        host, _, p = event["host"].partition(":")
        request = event.get("request", "").split(" ")
        if len(request) > 1 and request[1].startswith("http://"):  # absolute URI through the proxy
            host, _, p = request[1][7:].split("/", 1)[0].partition(":")
            return host, int(p) if p.isdigit() else 80
        return host, int(p) if p.isdigit() else (80 if port == PROXY_PORT else port)
    return None


def pipe(a: socket.socket, b: socket.socket) -> None:
    def one_way(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                chunk = src.recv(65536)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    t = threading.Thread(target=one_way, args=(b, a), daemon=True)
    t.start()
    one_way(a, b)
    t.join(timeout=120)


def handle(conn: socket.socket, port: int) -> None:
    with conn:
        conn.settimeout(2)
        data = b""
        try:
            data = conn.recv(8192)
        except OSError:
            pass
        event = describe(port, data)
        dest = target(event)
        if dest:
            event["dest"] = f"{dest[0]}:{dest[1]}"
        event["allowed"] = bool(dest and ALLOW and is_allowed(dest[0], dest[1], ALLOW))
        if not event["allowed"]:
            emit(event)
            try:
                if "connect" in event or "request" in event:
                    conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        try:
            upstream = socket.create_connection(dest, timeout=10)
        except OSError as exc:
            event["upstream_error"] = str(exc)
            emit(event)
            return
        emit(event)
        with upstream:
            conn.settimeout(120)
            upstream.settimeout(120)
            if "connect" in event:
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                upstream.sendall(data)
            pipe(conn, upstream)


def serve_tcp(port: int) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(16)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn, port), daemon=True).start()


def main() -> None:
    ip = my_ip()
    threading.Thread(target=serve_dns, args=(ip,), daemon=True).start()
    for port in TCP_PORTS:
        threading.Thread(target=serve_tcp, args=(port,), daemon=True).start()
    time.sleep(0.3)
    emit({"kind": "ready", "ip": ip, "allow": [f"{h}:{p}" if p else h for h, p in ALLOW]})
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
