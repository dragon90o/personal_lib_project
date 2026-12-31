"""Hand one MP3 to a phone on the same wifi.

The library's own server only listens on this computer. So "Send to phone" opens
a second, much smaller one on the local network, and only while its QR code is
on screen: it knows a single file, at an address with a random key in it that
only the QR carries, and answers 404 to everything else. Nothing goes through
the internet.

    share(file, title, lang, secs)  -> {"url": ..., "qr": "<svg ...>"}
    status()            -> {"state": "waiting" | "sending" | "done" | "off", "percent": n}
    stop()
"""

import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

import segno

# with nobody asking for anything for this long, it closes by itself
IDLE = 20 * 60

LOCK = threading.Lock()
# what is being shared now, None when nothing is
NOW = {"share": None}

# the QR is a link to mantisbit.com that phones know belongs to the ReadAloud app:
# with the app installed it opens there and then, and without it that page leads
# to the store. What follows the # is this computer's address on the home wifi:
# browsers do not send that part, and the audio goes straight from here to the phone
LINK = "https://mantisbit.com/readaloud/audio.html#"


def network_address():
    """This computer's address on the home network, or None without one.

    Asking which address would be used to go out says it at once, except with a
    VPN on: then it is the VPN's. So every address is looked at, and the ones
    home routers give (192.168...) go first. No packet is sent.
    """
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            found.append(s.getsockname()[0])
        except OSError:
            pass
    try:
        found += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    usable = [a for a in dict.fromkeys(found)
              if ipaddress.ip_address(a).is_private
              and not a.startswith(("127.", "169.254.", "192.168.56."))]  # .56: VirtualBox's own
    ranks = ("192.168.", "10.", "172.")
    usable.sort(key=lambda a: next((i for i, r in enumerate(ranks) if a.startswith(r)), 9))
    return usable[0] if usable else None


class Share:
    def __init__(self, file, title, lang, secs):
        self.lang = lang
        self.secs = secs
        self.file = file
        self.title = title
        self.size = os.path.getsize(file)
        self.key = secrets.token_urlsafe(9)
        self.sent = 0
        self.sending = 0  # downloads under way
        self.done = False
        self.seen = time.monotonic()
        address = network_address()
        if not address:
            raise OSError("no network")
        self.server = PhoneServer((address, 0), Phone)
        self.server.share = self
        self.url = "http://%s:%d/%s" % (address, self.server.server_address[1], self.key)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PhoneServer(ThreadingHTTPServer):
    daemon_threads = True
    # see Server in server.py
    allow_reuse_address = sys.platform != "win32"
    # closing must not wait for a phone that is halfway through
    block_on_close = False

    def handle_error(self, request, client_address):
        pass  # a phone that hung up


class Phone(BaseHTTPRequestHandler):
    timeout = 60

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        share = self.server.share
        parts = urlsplit(self.path)
        if secrets.compare_digest(parts.path.encode(), ("/%s/info.json" % share.key).encode()):
            # what the app asks first (src/recibir.ts in readaloud-mobile)
            share.seen = time.monotonic()
            self.send(json.dumps({"title": share.title, "bytes": share.size, "secs": share.secs,
                                  "lang": share.lang}).encode("utf-8"), "application/json")
        elif secrets.compare_digest(parts.path.encode(), ("/%s/audio.mp3" % share.key).encode()):
            share.seen = time.monotonic()
            self.audio(share, "save=1" in parts.query)
        else:
            self.send_error(404)

    def send(self, data, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(data)

    def audio(self, share, saving):
        """The file, or the piece asked for: phones play in pieces, and a cut
        download carries on from where it was. Only a download moves the bar."""
        start, end = 0, share.size - 1
        piece = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if piece and (piece.group(1) or piece.group(2)):
            if piece.group(1):
                start = int(piece.group(1))
                if piece.group(2):
                    end = min(int(piece.group(2)), end)
            else:
                start = max(0, share.size - int(piece.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % share.size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, share.size))
        else:
            self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if saving:
            self.send_header("Content-Disposition", "attachment; filename=\"audio.mp3\"; filename*=UTF-8''%s"
                             % quote(share.title + ".mp3", safe=""))
        self.end_headers()
        if self.command == "HEAD":
            return
        if saving:
            share.sending += 1
            share.done = False
        try:
            with open(share.file, "rb") as f:
                f.seek(start)
                at = start
                while at <= end:
                    chunk = f.read(min(end - at + 1, 1 << 16))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    at += len(chunk)
                    share.seen = time.monotonic()
                    if saving:
                        share.sent = at
            if saving and at >= share.size:
                share.done = True
        except OSError:
            pass  # the phone moved on to another piece, or left the wifi
        finally:
            if saving:
                share.sending -= 1

    def log_message(self, *args):
        pass


def share(file, title, lang, secs):
    """Start handing this file over, in place of whatever was before."""
    stop()
    new = Share(file, title, lang, secs)
    with LOCK:
        NOW["share"] = new
    threading.Thread(target=watch, args=(new,), daemon=True).start()
    # dark on white with its margin: some phones do not read a light QR on dark
    qr = segno.make(LINK + new.url.removeprefix("http://"), error="m", micro=False).svg_inline(scale=6, border=3, dark="#000", light="#fff", omitsize=True)
    return {"url": new.url, "qr": qr}


def watch(share_):
    while NOW["share"] is share_:
        time.sleep(5)
        if not share_.sending and time.monotonic() - share_.seen > IDLE:
            stop(share_)


def status():
    s = NOW["share"]
    if not s:
        return {"state": "off", "percent": 0}
    state = "sending" if s.sending else "done" if s.done else "waiting"
    return {"state": state, "percent": 100 * s.sent // max(1, s.size)}


def sending():
    """Whether a phone is downloading right now (the program must not close)."""
    s = NOW["share"]
    return bool(s and s.sending)


def stop(only=None):
    with LOCK:
        s = NOW["share"]
        if not s or (only and s is not only):
            return
        NOW["share"] = None
    s.close()
