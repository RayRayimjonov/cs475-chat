"""Web front end for the CS 475 chat system.

A small HTTP gateway (standard library only) that lets a browser join the chat.
The gateway does not understand chat at all: for each browser it opens one TCP
connection to the chat server and relays protocol lines unchanged in both
directions. The JavaScript in webchat.html speaks the same protocol as
client.py (see PROTOCOL.md).

    browser --HTTP--> webchat.py --TCP (our protocol)--> server.py

Endpoints:
    GET  /                    the chat page
    POST /api/open            open a TCP connection to the chat server -> {"session": id}
    GET  /api/events?s=<id>   Server-Sent Events stream: one event per protocol line
    POST /api/send?s=<id>     body = one protocol line to send to the chat server

Usage:
    python webchat.py [--port 8080] [--chat-host 127.0.0.1] [--chat-port 5050]
"""

import argparse
import json
import os
import queue
import secrets
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import protocol as P

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "webchat.html")
AVATAR_DIR = os.path.join(HERE, "avatars")
WALLPAPER_DIR = os.path.join(HERE, "wallpapers")
KEEPALIVE = 10        # seconds between SSE pings, so idle proxies keep the stream open
ATTACH_TIMEOUT = 20   # seconds a session may wait for the browser to open /api/events
# How long a session is held after its event stream drops, so the browser can pick it
# up again. A phone loses the stream whenever it locks its screen or changes network;
# without this it leaves the room every time and comes back having missed whatever was
# said. Lines carry on queueing meanwhile and are delivered on reattachment.
REATTACH_GRACE = 45
MAX_QUEUED_LINES = 500  # a session nobody collects cannot grow without bound
MAX_AVATAR = 64 * 1024  # bytes; the page shrinks pictures to about 6 KB before sending

# Profile pictures live here rather than in the chat protocol: a picture is far larger
# than the 1024-byte line limit, and terminal clients have no use for one. They are
# held in memory for as long as the gateway runs, keyed by lowercased nickname, and
# shared by every browser connected to this gateway.
# Keys are "<nick>" for a person and "room:<wire name>" for a room, so one store
# and one listing serve both.
AVATARS = {}                      # key -> (content type, bytes)
AVATAR_LOCK = threading.Lock()

# Learned from the ROOM lines the gateway relays, so it can tell who is allowed to
# set a room's picture without asking the chat server anything extra.
ROOM_OWNERS = {}                  # wire name -> owner nickname ("" when it has none)


def avatar_key(nick=None, room=None):
    return f"room:{room.lower()}" if room else (nick or "").lower()


# Pictures nobody may change through the gateway. The lobby's belongs to the room
# itself rather than to whoever happens to be in it.
LOCKED_AVATARS = {avatar_key(room=P.LOBBY)}

# A key may contain a colon, which a Windows filename may not, so it is spelled with
# two underscores on disk: "room:lobby" <-> "room__lobby.webp".
SUFFIXES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
            "image/gif": ".gif"}
TYPES = {suffix: kind for kind, suffix in SUFFIXES.items()}


def avatar_path(key, content_type):
    return os.path.join(AVATAR_DIR, key.replace(":", "__") + SUFFIXES.get(content_type, ".img"))


def load_avatars():
    """Read whatever previous runs left behind, so a picture outlives the gateway."""
    if not os.path.isdir(AVATAR_DIR):
        return
    for name in sorted(os.listdir(AVATAR_DIR)):
        stem, _, suffix = name.rpartition(".")
        if not stem:
            continue
        try:
            with open(os.path.join(AVATAR_DIR, name), "rb") as f:
                blob = f.read()
        except OSError:
            continue
        AVATARS[stem.replace("__", ":")] = (TYPES.get("." + suffix, "image/jpeg"), blob)


def save_avatar(key, content_type, blob):
    """Write it out as well as holding it, so the next run still has it. A failure
    here only costs persistence, so it must not take the upload down with it."""
    try:
        os.makedirs(AVATAR_DIR, exist_ok=True)
        for stale in os.listdir(AVATAR_DIR):          # the format may have changed
            if stale.rpartition(".")[0] == key.replace(":", "__"):
                os.remove(os.path.join(AVATAR_DIR, stale))
        with open(avatar_path(key, content_type), "wb") as f:
            f.write(blob)
    except OSError as e:
        print(f"could not save {key}'s picture: {e}", flush=True)


class Session:
    """One browser's TCP connection to the chat server."""

    def __init__(self, sock):
        self.id = secrets.token_urlsafe(16)
        self.nick = None          # filled in from the server's WELCOME line
        self.detached = False     # its stream dropped; it may yet come back
        self.sock = sock
        self.lines = queue.Queue()  # lines from the chat server, waiting for the browser
        self.attached = False
        self.send_lock = threading.Lock()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        reader = P.LineReader(self.sock)
        try:
            while True:
                line = reader.readline()
                if line is None:
                    break
                if line.startswith("ROOM "):
                    # "ROOM <name> <count> <kind> <owner> <shown...>"
                    bits = line.split(" ", 5)
                    if len(bits) >= 5:
                        with AVATAR_LOCK:
                            ROOM_OWNERS[bits[1].lower()] = "" if bits[4] == "-" else bits[4]
                if line.startswith("WELCOME "):
                    # Remember who this browser is, so an upload can be filed under
                    # their nickname without the page having to claim one.
                    parts = line.split(" ")
                    if len(parts) > 1:
                        self.nick = parts[1]
                if self.lines.qsize() < MAX_QUEUED_LINES:
                    self.lines.put(line)
        except (OSError, ValueError):
            pass
        self.lines.put(None)  # tells the event stream the chat server hung up

    def send_line(self, line):
        with self.send_lock:
            self.sock.sendall(P.encode(line))

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Gateway(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, chat_host, chat_port):
        super().__init__(addr, Handler)
        self.chat_host = chat_host
        self.chat_port = chat_port
        self.sessions = {}
        self.lock = threading.Lock()

    def open_session(self):
        sock = socket.create_connection((self.chat_host, self.chat_port), timeout=5)
        sock.settimeout(None)
        session = Session(sock)
        with self.lock:
            self.sessions[session.id] = session
        threading.Timer(ATTACH_TIMEOUT, self._reap_if_unattached, args=(session,)).start()
        return session

    def get_session(self, sid):
        with self.lock:
            return self.sessions.get(sid)

    def drop_session(self, session):
        with self.lock:
            self.sessions.pop(session.id, None)
        session.close()

    def detach_session(self, session):
        """Its stream ended. Keep the chat connection for a while in case the same
        browser comes back; drop it for good if it does not."""
        session.detached = True
        threading.Timer(REATTACH_GRACE, self._reap_if_still_detached, [session]).start()

    def _reap_if_still_detached(self, session):
        if session.detached:
            self.drop_session(session)

    def _reap_if_unattached(self, session):
        if not session.attached:
            self.drop_session(session)


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1, so the event stream can be sent as chunks a proxy will pass
    # straight through. Every other reply sets Content-Length, which 1.1 needs.
    protocol_version = "HTTP/1.1"

    server_version = "CS475Chat/1.0"

    def log_message(self, fmt, *args):
        pass  # keep the console quiet; the chat server already logs joins and leaves

    # ---- routing ---------------------------------------------------------

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            self.serve_page()
        elif url.path == "/api/events":
            self.stream_events(self.session_from(url))
        elif url.path == "/api/avatar":
            self.serve_avatar(url)
        elif url.path == "/api/avatars":
            self.list_avatars()
        elif url.path == "/api/locked":
            self.list_locked()
        elif url.path == "/api/wallpaper":
            self.serve_wallpaper(url)
        else:
            self.reply(404, b"Not found")

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/open":
            self.open_session()
        elif url.path == "/api/send":
            self.send_line(self.session_from(url))
        elif url.path == "/api/avatar":
            self.store_avatar(self.session_from(url))
        else:
            self.reply(404, b"Not found")

    # ---- endpoints -------------------------------------------------------

    def serve_page(self):
        # The page is read from disk on every request, so editing it and reloading is
        # enough to see the change. Without this header a browser serves its cached
        # copy instead, and the edit looks as though it never happened.
        with open(PAGE, "rb") as f:
            self.reply(200, f.read(), "text/html; charset=utf-8", no_store=True)

    def serve_avatar(self, url):
        query = parse_qs(url.query)
        key = avatar_key(query.get("nick", [""])[0], query.get("room", [""])[0] or None)
        with AVATAR_LOCK:
            found = AVATARS.get(key)
        if not found:
            self.reply(404, b"No picture")
            return
        content_type, blob = found
        self.reply(200, blob, content_type)

    def list_avatars(self):
        """Which keys have a picture, so the page only asks for ones that exist."""
        with AVATAR_LOCK:
            names = sorted(AVATARS)
        self.reply(200, json.dumps(names).encode(), "application/json")

    def serve_wallpaper(self, url):
        """One of the pictures shipped in wallpapers/. The name is matched against
        what is actually in that folder rather than joined onto a path, so nothing
        outside it can be asked for."""
        wanted = parse_qs(url.query).get("name", [""])[0]
        try:
            names = os.listdir(WALLPAPER_DIR)
        except OSError:
            names = []
        match = next((n for n in names if n.rpartition(".")[0] == wanted), None)
        if match is None:
            self.reply(404, b"No such wallpaper")
            return
        with open(os.path.join(WALLPAPER_DIR, match), "rb") as f:
            self.reply(200, f.read(), TYPES.get("." + match.rpartition(".")[2], "image/jpeg"))

    def list_locked(self):
        """Pictures the gateway will not let anyone change, so the page can leave the
        button out rather than offer something that always fails."""
        self.reply(200, json.dumps(sorted(LOCKED_AVATARS)).encode(), "application/json")

    def store_avatar(self, session):
        if session is None:
            self.reply(404, b"No such session")
            return
        if not session.nick:
            self.reply(409, b"Register a nickname first")
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("image/"):
            self.reply(415, b"Not an image")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_AVATAR:
            self.reply(413, b"Picture too large")
            return
        room = parse_qs(urlparse(self.path).query).get("room", [""])[0]
        if avatar_key(session.nick, room or None) in LOCKED_AVATARS:
            self.reply(403, b"That picture is fixed and cannot be changed")
            return
        if room:
            # A room's picture is the owner's to set. The lobby has no owner, so
            # anyone in the chat may set that one.
            with AVATAR_LOCK:
                owner = ROOM_OWNERS.get(room.lower())
            if owner and owner.lower() != session.nick.lower():
                self.reply(403, b"Only the room's owner can set its picture")
                return
        blob = self.rfile.read(length)
        key = avatar_key(session.nick, room or None)
        kind = content_type.split(";")[0]
        with AVATAR_LOCK:
            AVATARS[key] = (kind, blob)
            save_avatar(key, kind, blob)
        self.reply(204, b"")

    def open_session(self):
        try:
            session = self.server.open_session()
        except OSError:
            self.reply(502, b'{"error": "chat server is not reachable"}', "application/json")
            return
        self.reply(200, json.dumps({"session": session.id}).encode(), "application/json")

    def send_line(self, session):
        if session is None:
            self.reply(404, b"No such session")
            return
        length = int(self.headers.get("Content-Length", 0))
        if length > P.MAX_LINE:
            self.reply(413, b"Line too long")
            return
        line = self.rfile.read(length).decode(P.ENCODING, errors="replace")
        try:
            session.send_line(line)
        except OSError:
            self.reply(502, b"Chat server connection closed")
            return
        self.reply(204, b"")

    def stream_events(self, session):
        # A session already streaming elsewhere is not available; one whose stream
        # dropped is, which is what makes picking it up again work.
        if session is None or (session.attached and not session.detached):
            self.reply(404, b"No such session")
            return
        session.attached = True
        session.detached = False
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        # Asks nginx-style proxies not to buffer; harmless where unrecognised.
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        idle = 0
        try:
            while True:
                try:
                    line = session.lines.get(timeout=1)
                except queue.Empty:
                    # Check once a second so a closed tab leaves the chat promptly.
                    if self.browser_gone():
                        break
                    idle += 1
                    if idle >= KEEPALIVE:
                        idle = 0
                        self.write_chunk(b": ping\n\n")
                    continue
                if line is None:
                    self.write_chunk(b"event: closed\ndata: \n\n")
                    break
                self.write_chunk(f"data: {line}\n\n".encode(P.ENCODING))
        except OSError:
            pass  # browser tab closed or navigated away
        finally:
            try:
                self.wfile.write(b"0\r\n\r\n")  # the chunked stream ends here
                self.wfile.flush()
            except OSError:
                pass
            # Hold the session briefly rather than closing it. Dropping it here is
            # what makes the chat server announce a departure, and a phone that
            # merely locked its screen has not left.
            self.server.detach_session(session)
            self.close_connection = True

    def write_chunk(self, payload):
        """Send one HTTP chunk: its length in hex, the bytes, then a blank line."""
        self.wfile.write(b"%X\r\n" % len(payload) + payload + b"\r\n")
        self.wfile.flush()

    # ---- helpers ---------------------------------------------------------

    def browser_gone(self):
        """True if the browser closed the event stream (tab closed or reloaded).

        The browser never sends anything on this connection after the request,
        so "readable" can only mean it was closed.
        """
        readable, _, _ = select.select([self.connection], [], [], 0)
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def session_from(self, url):
        sid = parse_qs(url.query).get("s", [""])[0]
        return self.server.get_session(sid)

    def reply(self, status, body, content_type="text/plain; charset=utf-8", no_store=False):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)


def lan_addresses():
    """Best-effort list of this machine's IPv4 addresses, to print for the demo."""
    addrs = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # UDP connect sends nothing; it just picks a route
            addrs.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(addrs)


def main():
    ap = argparse.ArgumentParser(description="Web front end for the CS 475 chat server")
    ap.add_argument("--host", default="0.0.0.0", help="address to serve the web page on")
    ap.add_argument("--port", type=int, default=8080, help="web port (default 8080)")
    ap.add_argument("--chat-host", default="127.0.0.1", help="where server.py is running")
    ap.add_argument("--chat-port", type=int, default=5050)
    args = ap.parse_args()

    load_avatars()
    gateway = Gateway((args.host, args.port), args.chat_host, args.chat_port)
    print(f"Web chat on http://localhost:{args.port}/ -> chat server "
          f"{args.chat_host}:{args.chat_port}", flush=True)
    for ip in lan_addresses():
        print(f"Other devices on this network can open http://{ip}:{args.port}/", flush=True)
    try:
        gateway.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down", flush=True)
    finally:
        gateway.server_close()


if __name__ == "__main__":
    main()
