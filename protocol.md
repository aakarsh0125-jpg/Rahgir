# Traveler server protocol, version 1

Plain HTTP. Requests and answers are `text/plain` with one record per line, so
neither side needs a JSON library and any of it can be driven by hand with curl.

- A request body is `key=value` lines. Values are URL-encoded.
- An answer starts with `ok 1` or `err <reason>`.
- Records are tab separated: `type<TAB>field<TAB>field...`
- Every answer ends with a newline. Nothing is chunked or streamed.

The name `traveler-1` in the answers is the protocol version. The client sends
`ver=1` when it joins; if the numbers ever stop matching, the client says so.

## GET /health

Answers with the state of the server. Useful as a host health check.

```
ok 1
protocol traveler-1
version 1
players 3
storage supabase
uptime 3600
```

## POST /join

Request: `name=Alice`, optional `ver=1`.
Answer:

```
ok 1
token 9f3c...
name Alice
world city
protocol traveler-1
players 2
```

`token` is the only credential. It is random, 32 hex characters, and it is the
key to every later call, so it travels in the body of a request over HTTPS.
Joining again with a name that is already on the server replaces the older
session, which is what a reconnect looks like.

## POST /sync

Request: `token=...` plus any of `x`, `y`, `z`, `facing`, `map`.
Answer:

```
ok 1
protocol traveler-1
you Alice 4 7 1 2 map.txt
player	Bob	5	6	1	2	map.txt
chat	Bob	local	hello there
players 1
```

`player` records are everyone else seen in the last 30 seconds. `chat` records
are the last 20 lines said on the server. Syncing is also the heartbeat: a
player who stops syncing for 30 seconds drops off the list.

## POST /say

Request: `token=...`, `text=hello there`, `channel=local` (the channel is free
text, up to 12 characters; `local` is what the client sends today).
Answer: `ok 1`.

## POST /leave

Request: `token=...`. Answer: `ok 1`. The player disappears from everyone's list
straight away instead of after the idle timeout.

## Errors

| answer | meaning |
| --- | --- |
| `err name_required` | a join with no name |
| `err no_token` | a token the server does not know, or a player who timed out |
| `err empty` | a chat line with no text |
| `err too_big` | a body over 8 KB |
| `err not_found` | an endpoint that does not exist |
| `err server_error` | something unexpected; the server logs it and keeps running |

## What is not in version 1

Kicking, banning, muting, teleporting, private messages to one player, and
anything that changes the world. Those need rules about who may do them and a
real account system, and the server refuses to pretend. The game's own rows for
them say so when pressed.
