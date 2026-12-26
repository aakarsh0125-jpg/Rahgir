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
STAFF = {}            # name -> role, the server's own table, not the client's
BANNED = {}           # name -> why
MUTED = {}            # name -> why
FROZEN = {}           # name -> True
ROLES = ("admin", "moderator", "player")

# Every right the server enforces, and which roles have it. The client shows the
# same list, but the check that counts is this one: a client-side check is a
# suggestion, and this is the door.
RIGHTS = {
    "kick a player": ("admin", "moderator"),
    "ban a player": ("admin",),
    "unban a player": ("admin",),
    "mute a player": ("admin", "moderator"),
    "unmute a player": ("admin", "moderator"),
    "see who is banned or muted": ("admin", "moderator"),
    "whisper to a player": ("admin", "moderator"),
    "broadcast to everyone": ("admin", "moderator"),
    "see who is online": ("admin", "moderator"),
    "teleport a player": ("admin", "moderator"),
    "teleport myself": ("admin", "moderator"),
    "give money to a player": ("admin",),
    "take money from a player": ("admin",),
    "set a player's health": ("admin",),
    "set a player's level and performance": ("admin",),
    "freeze a player": ("admin", "moderator"),
    "unfreeze a player": ("admin", "moderator"),
}
META_PATH = os.environ.get("TRAVELER_META", "server-staff.json")
BOOT_ADMIN = os.environ.get("TRAVELER_ADMIN", "").strip()
CHAT = []             # list of dict(player, channel, body, ts)
CHAT_KEEP = 200


RIGHT_FOR_ACTION = {
    "kick": "kick a player",
    "ban": "ban a player",
    "unban": "unban a player",
    "mute": "mute a player",
    "unmute": "unmute a player",
    "list_bans": "see who is banned or muted",
    "whisper": "whisper to a player",
    "broadcast": "broadcast to everyone",
    "who": "see who is online",
    "teleport_them": "teleport a player",
    "teleport_me": "teleport myself",
    "give_money": "give money to a player",
    "take_money": "take money from a player",
    "set_health": "set a player's health",
    "set_level": "set a player's level and performance",
    "freeze": "freeze a player",
    "unfreeze": "unfreeze a player",
}


def meta():
    return {"staff": STAFF, "banned": BANNED, "muted": MUTED}


def load_meta():
    data = STORE.load_meta() or {}
    STAFF.update(data.get("staff", {}))
    BANNED.update(data.get("banned", {}))
    MUTED.update(data.get("muted", {}))
    if BOOT_ADMIN and BOOT_ADMIN not in STAFF:
        STAFF[BOOT_ADMIN] = "admin"
        log("staff: %s is admin from TRAVELER_ADMIN" % BOOT_ADMIN)
        STORE.save_meta(meta())
    if STAFF:
        log("staff loaded: %s" % ", ".join("%s is %s" % (k, v) for k, v in sorted(STAFF.items())))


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

    def load_meta(self):
        return {}

    def save_meta(self, meta):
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


class FileStore(Store):
    def load_meta(self):
        try:
            with open(META_PATH) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except Exception as e:
            log("could not read %s: %s" % (META_PATH, e))
            return {}

    def save_meta(self, meta):
        try:
            tmp = META_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(meta, f)
            os.replace(tmp, META_PATH)
        except Exception as e:
            log("could not write %s: %s" % (META_PATH, e))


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

    def load_meta(self):
        try:
            rows = self._call("GET", "meta?select=body&id=eq.traveler", prefer="return=representation")
            if rows:
                return json.loads(rows[0]["body"])
        except Exception as e:
            log("Supabase load_meta failed: %s" % e)
        return {}

    def save_meta(self, meta):
        try:
            self._call("POST", "meta?on_conflict=id", {"id": "traveler", "body": json.dumps(meta)},
                       prefer="resolution=merge-duplicates,return=minimal")
        except Exception as e:
            log("Supabase save_meta failed: %s" % e)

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
            elif path == "/admin":
                self.handle_admin(body)
            elif path == "/staff":
                self.handle_staff(body)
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
        if name in BANNED:
            log("join refused, banned: %s" % name)
            self.send_text("err banned\nmsg %s is banned on this server.\n" % name)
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
                if FROZEN.get(player["name"]) and key in ("x", "y", "z"):
                    continue                    # frozen where they stand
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
            for c in recent:
                if c.get("channel") == "whisper" and not c["player"].endswith(player["name"]) and not c["player"].startswith(player["name"]):
                    recent = [x for x in recent if x is not c]
            lines = ["ok 1", "protocol %s" % PROTOCOL, "you %s %d %d %d %d %s" %
                     (player["name"], player["x"], player["y"], player["z"], player["facing"], player["map"])]
            for p in others:
                lines.append("player\t%s\t%d\t%d\t%d\t%d\t%s" % (p["name"], p["x"], p["y"], p["z"], p["facing"], p["map"]))
            for c in recent:
                lines.append("chat\t%s\t%s\t%s" % (c["player"], c["channel"], c["body"]))
            for cmd in player.get("commands", []):
                lines.append("command\t%s\t%s" % (cmd["what"], cmd["amount"]))
            if player.get("commands"):
                player["commands"] = []
                STORE.save_player(player)
            if FROZEN.get(player["name"]):
                lines.append("frozen 1")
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
            if player["name"] in MUTED:
                self.send_text("err muted\nmsg %s is muted on this server.\n" % player["name"])
                return
            entry = {"player": player["name"], "channel": channel, "body": text, "ts": time.time()}
            CHAT.append(entry)
            del CHAT[:-CHAT_KEEP]
            STORE.save_chat(entry)
        log("say: %s [%s] %s" % (player["name"], channel, text))
        self.send_text("ok 1\n")

    def handle_admin(self, body):
        """Every staff action on another player, checked here and answered in words."""
        token = body.get("token", "")
        action = clean(body.get("action", ""), 24)
        target = clean(body.get("target", ""), MAX_NAME)
        amount = body.get("amount", "")
        text = clean(body.get("text", ""), MAX_TEXT)
        with LOCK:
            me = PLAYERS.get(token)
            if me is None:
                self.send_text("err no_token\n")
                return
            role = STAFF.get(me["name"], "")
            if not role:
                self.send_text("err not_allowed %s\nmsg You are %s on this server and you have no staff role, so you cannot %s.\n"
                               % (action, me["name"], action))
                return
            need = RIGHT_FOR_ACTION.get(action, "")
            if not need:
                self.send_text("err unknown_action %s\n" % action)
                return
            if role not in RIGHTS.get(need, ()):
                self.send_text("err not_allowed %s\nmsg %s is %s on this server and that role does not have the right to %s.\n"
                               % (need, me["name"], role, need))
                return
            out = self.do_staff_action(me, action, target, amount, text)
            if out is not None:
                self.send_text(out)
                return
        self.send_text("ok 1\n")

    def do_staff_action(self, me, action, target, amount, text):
        """Returns a text answer, or None when the action already answered."""
        others = [p for p in PLAYERS.values() if p["name"] != me["name"]]
        if action == "who":
            names = sorted(p["name"] for p in others)
            if not names:
                return "ok 1\nmsg Nobody else is here yet. %d of you on the server.\n" % (len(others) + 1)
            return "ok 1\nmsg %d other %s here: %s.\n" % (len(names), "player" if len(names) == 1 else "players", ", ".join(names))
        if action == "list_bans":
            if not BANNED and not MUTED:
                return "ok 1\nmsg Nobody is banned and nobody is muted.\n"
            b = ", ".join(sorted(BANNED)) if BANNED else "nobody"
            m = ", ".join(sorted(MUTED)) if MUTED else "nobody"
            return "ok 1\nmsg Banned: %s. Muted: %s.\n" % (b, m)
        if action == "broadcast":
            if not text:
                return "err empty\nmsg There is nothing to broadcast.\n"
            CHAT.append({"player": "server", "channel": "broadcast", "body": "%s says: %s" % (me["name"], text), "ts": time.time()})
            del CHAT[:-CHAT_KEEP]
            STORE.save_chat(CHAT[-1])
            log("broadcast by %s: %s" % (me["name"], text))
            return "ok 1\nmsg Broadcast to %d players: %s\n" % (len(PLAYERS), text)
        if not target:
            return "err target_required\nmsg That needs a player's name.\n"
        them = None
        for p in others:
            if p["name"].lower() == target.lower():
                them = p
                break
        if action == "unban":
            BANNED.pop(target, None)
            STORE.save_meta(meta())
            return "ok 1\nmsg %s is not banned any more.\n" % target
        if action == "unmute":
            MUTED.pop(target, None)
            STORE.save_meta(meta())
            return "ok 1\nmsg %s can talk again.\n" % target
        if them is None:
            # ban and mute stick to a name, so they work even when they are offline
            if action in ("ban", "mute"):
                pass
            else:
                return "err no_such_player\nmsg %s is not connected. Nobody else is here yet if the list is empty.\n" % target
        if action == "kick":
            PLAYERS.pop(them["token"], None)
            STORE.drop_player(them["token"])
            log("kick: %s by %s" % (them["name"], me["name"]))
            return "ok 1\nmsg Kicked %s.\n" % them["name"]
        if action == "ban":
            BANNED[target] = "by " + me["name"]
            STORE.save_meta(meta())
            if them is not None:
                PLAYERS.pop(them["token"], None)
                STORE.drop_player(them["token"])
            log("ban: %s by %s" % (target, me["name"]))
            return "ok 1\nmsg Banned %s. It is written down and it survives a restart.\n" % target
        if action == "mute":
            MUTED[target] = "by " + me["name"]
            STORE.save_meta(meta())
            log("mute: %s by %s" % (target, me["name"]))
            return "ok 1\nmsg Muted %s. It is written down and it survives a restart.\n" % target
        if action == "whisper":
            if not text:
                return "err empty\nmsg There is nothing to whisper.\n"
            CHAT.append({"player": "%s to %s" % (me["name"], them["name"]), "channel": "whisper",
                         "body": text, "ts": time.time()})
            del CHAT[:-CHAT_KEEP]
            STORE.save_chat(CHAT[-1])
            return "ok 1\nmsg Whispered to %s: %s\n" % (them["name"], text)
        if action == "teleport_them":
            them["x"], them["y"], them["z"] = me["x"], me["y"], me["z"]
            STORE.save_player(them)
            return "ok 1\nmsg Teleported %s to you, X %d Y %d Z %d.\n" % (them["name"], me["x"], me["y"], me["z"])
        if action == "teleport_me":
            me["x"], me["y"], me["z"] = them["x"], them["y"], them["z"]
            STORE.save_player(me)
            return "ok 1\nmsg Teleported you to %s, X %d Y %d Z %d.\n" % (them["name"], them["x"], them["y"], them["z"])
        if action in ("freeze", "unfreeze"):
            if action == "freeze":
                FROZEN[them["name"]] = True
            else:
                FROZEN.pop(them["name"], None)
            STORE.save_meta(meta())
            return "ok 1\nmsg %s %s.\n" % (them["name"], "is frozen where they stand" if action == "freeze" else "can move again")
        if action in ("give_money", "take_money", "set_health", "set_level"):
            try:
                n = int(amount)
            except (TypeError, ValueError):
                return "err bad_amount\nmsg That needs a number.\n"
            them.setdefault("commands", [])
            them["commands"].append({"what": action, "amount": n, "by": me["name"], "ts": time.time()})
            STORE.save_player(them)
            words = {"give_money": "Gave %s %d money.", "take_money": "Took %d money from %s.",
                     "set_health": "Set %s's health to %d.", "set_level": "Set %s's level to %d."}[action]
            said = words % ((n, them["name"]) if action == "take_money" else (them["name"], n))
            return "ok 1\nmsg %s It reaches them the next time their game checks in.\n" % said
        return "err unknown_action\nmsg I do not know how to %s.\n" % action

    def handle_staff(self, body):
        """Give, take and list staff roles. Only an admin can change them."""
        token = body.get("token", "")
        action = clean(body.get("action", ""), 16)
        name = clean(body.get("name", ""), MAX_NAME)
        role = clean(body.get("role", ""), 12)
        with LOCK:
            me = PLAYERS.get(token)
            if me is None:
                self.send_text("err no_token\n")
                return
            mine = STAFF.get(me["name"], "")
            if mine != "admin":
                self.send_text("err not_allowed\nmsg Only an admin can change staff roles. %s is %s.\n"
                               % (me["name"], mine or "not staff"))
                return
            if action == "list":
                if not STAFF:
                    self.send_text("ok 1\nmsg No staff yet.\n")
                    return
                self.send_text("ok 1\nmsg Staff: %s.\n" % ", ".join("%s is %s" % (k, v) for k, v in sorted(STAFF.items())))
                return
            if not name or role not in ROLES:
                self.send_text("err bad_args\nmsg That needs a name and a role of admin, moderator or player.\n")
                return
            if action == "set":
                STAFF[name] = role
                STORE.save_meta(meta())
                log("staff: %s is %s (by %s)" % (name, role, me["name"]))
                self.send_text("ok 1\nmsg %s is %s on this server now.\n" % (name, role))
                return
            if action == "clear":
                STAFF.pop(name, None)
                STORE.save_meta(meta())
                self.send_text("ok 1\nmsg %s is not staff any more.\n" % name)
                return
        self.send_text("err unknown_action\n")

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
    load_meta()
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
