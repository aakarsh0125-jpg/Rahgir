#!/usr/bin/env python3
"""Traveler server.

A small HTTP server that lets copies of the game see each other: who is online,
where they are, and what they say. It is written to run on a host like Render:
the port comes from the environment, it logs to stdout, and it shuts down
cleanly when the host sends SIGTERM.

Wire format: text/plain, one record per line, fields separated by a tab.
Requests are key=value lines. Nothing here needs a JSON library on either side.

Storage: Supabase over its REST API when SUPABASE_URL and SUPABASE_KEY are set,
otherwise a JSON file next to this program, otherwise memory.
"""

import json
import os
import random
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1"
PROTOCOL = "traveler-1"

PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "0.0.0.0")
IDLE_SECONDS = int(os.environ.get("TRAVELER_IDLE_SECONDS", "30"))
MAX_BODY = 8192
MAX_NAME = 24
MAX_TEXT = 240
WORLD = os.environ.get("TRAVELER_WORLD", "city")
FILE_PATH = os.environ.get("TRAVELER_FILE", "server-state.json")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

START = time.time()
LOCK = threading.Lock()
PLAYERS = {}          # token -> dict(id, name, x, y, z, facing, map, last_seen)
CHAT = []             # list of dict(player, channel, body, ts)
CHAT_KEEP = 200


def log(line):
    print("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), line), flush=True)


def clean(text, limit):
    text = (text or "").replace("\t", " ").replace("\n", " ").replace("\r", " ").strip()
    return text[:limit]


def new_token():
    return "%016x%016x" % (random.getrandbits(64), random.getrandbits(64))


class Store:
    name = "memory"

    def load(self):
        return

    def save_player(self, p):
        return

    def drop_player(self, token):
        return

    def save_chat(self, c):
        return

    def flush(self):
        return


class FileStore(Store):
    name = "file"

    def load(self):
        global PLAYERS, CHAT
        try:
            with open(FILE_PATH) as f:
                data = json.load(f)
            for p in data.get("players", []):
                if time.time() - p.get("last_seen", 0) < IDLE_SECONDS * 4:
                    PLAYERS[p["token"]] = p
            CHAT.extend(data.get("chat", [])[-CHAT_KEEP:])
            log("loaded %d players and %d chat lines from %s" % (len(PLAYERS), len(CHAT), FILE_PATH))
        except FileNotFoundError:
            log("no state file yet at %s, starting empty" % FILE_PATH)
        except Exception as e:  # a broken state file must not stop the server
            log("could not read %s: %s" % (FILE_PATH, e))

    def flush(self):
        try:
            tmp = FILE_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"players": list(PLAYERS.values()), "chat": CHAT[-CHAT_KEEP:]}, f)
            os.replace(tmp, FILE_PATH)
        except Exception as e:
            log("could not write %s: %s" % (FILE_PATH, e))


class SupabaseStore(Store):
    """Supabase through its REST API. No SDK, no dependencies."""

    name = "supabase"

    def _call(self, method, path, body=None, prefer="return=minimal"):
        url = "%s/rest/v1/%s" % (SUPABASE_URL, path)
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("apikey", SUPABASE_KEY)
        req.add_header("Authorization", "Bearer " + SUPABASE_KEY)
        req.add_header("Content-Type", "application/json")
        req.add_header("Prefer", prefer)
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def load(self):
        global PLAYERS
        try:
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - IDLE_SECONDS * 4))
            rows = self._call("GET", "players?select=*&last_seen=gte.%s" % urllib.parse.quote(cutoff), prefer="return=representation")
            for r in rows or []:
                PLAYERS[r["token"]] = {
                    "token": r["token"], "id": r["id"], "name": r["name"],
                    "x": r["x"], "y": r["y"], "z": r["z"],
                    "facing": r.get("facing", 0), "map": r.get("map", WORLD),
                    "last_seen": time.time(),
                }
            log("loaded %d players from Supabase" % len(PLAYERS))
        except Exception as e:
            log("Supabase load failed: %s (the server keeps running in memory)" % e)

    def save_player(self, p):
        try:
            self._call("POST", "players?on_conflict=token", {
                "id": p["id"], "name": p["name"], "token": p["token"],
                "x": p["x"], "y": p["y"], "z": p["z"],
                "facing": p["facing"], "map": p["map"],
                "last_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p["last_seen"])),
            }, prefer="resolution=merge-duplicates,return=minimal")
        except Exception as e:
            log("Supabase save_player failed: %s" % e)

    def drop_player(self, token):
        try:
            self._call("DELETE", "players?token=eq.%s" % urllib.parse.quote(token))
        except Exception as e:
            log("Supabase drop_player failed: %s" % e)

    def save_chat(self, c):
        try:
            self._call("POST", "chat", {
                "player": c["player"], "channel": c["channel"], "body": c["body"],
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(c["ts"])),
            })
        except Exception as e:
            log("Supabase save_chat failed: %s" % e)


def make_store():
    if SUPABASE_URL and SUPABASE_KEY:
        log("storage: Supabase at %s" % SUPABASE_URL)
        return SupabaseStore()
    log("storage: file at %s (Supabase is not configured)" % FILE_PATH)
    return FileStore()


STORE = make_store()


def parse_body(raw):
    out = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = urllib.parse.unquote(v.strip())
        else:
            out[line.strip()] = "1"
    return out


def visible_players(me):
    now = time.time()
    out = []
    for p in PLAYERS.values():
        if now - p["last_seen"] > IDLE_SECONDS:
            continue
        if me is not None and p["token"] == me:
            continue
        out.append(p)
    out.sort(key=lambda p: p["name"])
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "Traveler/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log("%s %s" % (self.address_string(), fmt % args))

    def send_text(self, body, code=200):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/health", "/"):
            with LOCK:
                live = len(visible_players(None))
            self.send_text("ok 1\nprotocol %s\nversion %s\nplayers %d\nstorage %s\nuptime %d\n" %
                           (PROTOCOL, VERSION, live, STORE.name, int(time.time() - START)))
            return
        self.send_text("err not_found\n", 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > MAX_BODY:
            self.send_text("err too_big\n", 413)
            return
        raw = self.rfile.read(length) if length else b""
        body = parse_body(raw)
        try:
            if path == "/join":
                self.handle_join(body)
            elif path == "/sync":
                self.handle_sync(body)
            elif path == "/say":
                self.handle_say(body)
            elif path == "/leave":
                self.handle_leave(body)
            else:
                self.send_text("err not_found\n", 404)
        except Exception as e:
            log("error on %s: %s" % (path, e))
            self.send_text("err server_error\n", 500)

    def handle_join(self, body):
        name = clean(body.get("name", ""), MAX_NAME)
        if not name:
            self.send_text("err name_required\n")
            return
        token = new_token()
        now = time.time()
        player = {"token": token, "id": token[:12], "name": name,
                  "x": 0, "y": 0, "z": 0, "facing": 0, "map": WORLD, "last_seen": now}
        with LOCK:
            # the same name joining again is the same person reconnecting
            for old in [t for t, p in PLAYERS.items() if p["name"] == name and t != token]:
                PLAYERS.pop(old, None)
                STORE.drop_player(old)
                log("reconnect: %s replaced an older session" % name)
            PLAYERS[token] = player
            live = len(visible_players(token))
            STORE.save_player(player)
        log("join: %s (%d others online)" % (name, live))
        self.send_text("ok 1\ntoken %s\nname %s\nworld %s\nprotocol %s\nplayers %d\n" %
                       (token, name, WORLD, PROTOCOL, live))

    def handle_sync(self, body):
        token = body.get("token", "")
        with LOCK:
            player = PLAYERS.get(token)
            if player is None:
                self.send_text("err no_token\n")
                return
            player["last_seen"] = time.time()
            for key in ("x", "y", "z", "facing"):
                if key in body:
                    try:
                        player[key] = int(body[key])
                    except ValueError:
                        pass
            if "map" in body:
                player["map"] = clean(body["map"], 40)
            others = visible_players(token)
            STORE.save_player(player)
            recent = CHAT[-20:]
            lines = ["ok 1", "protocol %s" % PROTOCOL, "you %s %d %d %d %d %s" %
                     (player["name"], player["x"], player["y"], player["z"], player["facing"], player["map"])]
            for p in others:
                lines.append("player\t%s\t%d\t%d\t%d\t%d\t%s" % (p["name"], p["x"], p["y"], p["z"], p["facing"], p["map"]))
            for c in recent:
                lines.append("chat\t%s\t%s\t%s" % (c["player"], c["channel"], c["body"]))
            lines.append("players %d" % len(others))
        self.send_text("\n".join(lines) + "\n")

    def handle_say(self, body):
        token = body.get("token", "")
        text = clean(body.get("text", ""), MAX_TEXT)
        channel = clean(body.get("channel", "local"), 12) or "local"
        if not text:
            self.send_text("err empty\n")
            return
        with LOCK:
            player = PLAYERS.get(token)
            if player is None:
                self.send_text("err no_token\n")
                return
            entry = {"player": player["name"], "channel": channel, "body": text, "ts": time.time()}
            CHAT.append(entry)
            del CHAT[:-CHAT_KEEP]
            STORE.save_chat(entry)
        log("say: %s [%s] %s" % (player["name"], channel, text))
        self.send_text("ok 1\n")

    def handle_leave(self, body):
        token = body.get("token", "")
        with LOCK:
            player = PLAYERS.pop(token, None)
            if player is not None:
                STORE.drop_player(token)
        log("leave: %s" % (player["name"] if player else token[:8]))
        self.send_text("ok 1\n")


def main():
    STORE.load()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpd.daemon_threads = True
    log("traveler server %s (protocol %s) listening on %s:%d, world %s" % (VERSION, PROTOCOL, HOST, PORT, WORLD))

    stopping = threading.Event()

    def stop(signum, frame):
        if stopping.is_set():
            return
        stopping.set()
        log("signal %d received, shutting down" % signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        with LOCK:
            STORE.flush()
        log("stopped cleanly")


if __name__ == "__main__":
    main()
