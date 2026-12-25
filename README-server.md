# The Traveler server

This is the small program that lets two or more copies of the game see each
other: who is online, where they are, and what they say. It is not the game, and
the game works without it.

## What it is, in plain words

- One file, `server.py`, Python 3, standard library only. Nothing to install.
- It answers four things: join, sync, say, leave. `protocol.md` has the details.
- It reads its port from the environment, prints a line for everything that
  happens, and stops cleanly when the host asks it to.
- It keeps players and chat in Supabase when Supabase is configured, and in a
  file called `server-state.json` when it is not. With neither, it still runs
  and keeps everything in memory until it stops.

## Run it on this machine

    cd server
    python3 server.py
    # in another window:
    curl localhost:8080/health

Then in the game, put the address into `traveler-prefs.txt` next to the program:

    server=http://127.0.0.1:8080

Open the main menu with Alt plus F11, then People, then "Who is online".

## Put it on GitHub

Create a repository, put this `server` folder in it at the top level, and push.
The files that matter are `server.py`, `requirements.txt`, `render.yaml`,
`supabase-schema.sql`, `protocol.md` and this file. Add `server-state.json` to
`.gitignore` so a local run's data never gets committed.

## Put it on Render

1. New, then Web Service, then connect the repository.
2. Language: Python 3. Build command: `pip install -r requirements.txt`.
   Start command: `python3 server.py`. Health check path: `/health`.
3. Add the environment variables below. Render sets `PORT` itself.
4. Deploy. The address it gives you, like `https://traveler-server.onrender.com`,
   is what goes into the game's `server=` line.

`render.yaml` in this folder does steps 2 and 3 for you if Render reads the
repository as a Blueprint.

## Put the database on Supabase

1. Create a project. In the SQL editor, paste all of `supabase-schema.sql` and
   run it once. That makes the `players` and `chat` tables.
2. In Project Settings, API, copy the Project URL and the `service_role` key.
3. Put them on Render as `SUPABASE_URL` and `SUPABASE_KEY`.

The service key is a secret. It never goes in the game, in the repository, or in
a message; it lives in the host's environment variables only. Row level security
is on for both tables with no policies, so that key is the only way in.

## The environment variables, exactly

| name | what to put | needed |
| --- | --- | --- |
| `PORT` | the port to listen on. Render sets it; locally it defaults to 8080 | set by the host |
| `SUPABASE_URL` | `https://<project>.supabase.co` | yes, for the database |
| `SUPABASE_KEY` | the `service_role` key from Supabase | yes, for the database |
| `HOST` | address to bind. Default `0.0.0.0`, which is what a host wants | no |
| `TRAVELER_WORLD` | name of the world, sent to clients. Default `city` | no |
| `TRAVELER_IDLE_SECONDS` | how long without a sync before a player drops off. Default 30 | no |
| `TRAVELER_FILE` | where the file store writes. Default `server-state.json` | no |

Without `SUPABASE_URL` and `SUPABASE_KEY` the server still runs: it says so in
its first log line and uses the file. That is the honest default for a laptop.

## What it will not do

- It will not run the game's own raw network class. Ultra World's server uses
  NVGT's reliable UDP network object, and a host like Render gives you a public
  HTTP address, not a public UDP port, so that shape cannot be reached there.
  This server is HTTP on purpose, and the game talks to it with the same HTTP
  client it uses for everything else.
- It has no accounts. A name and a random token are the whole of identity, so
  anyone with the address can join as any name. Passwords, roles and bans belong
  with the account system, not here.
- It does not change the world. It carries presence and chat. Spawning, doors,
  money and hunger are the game's business.
- It is one process holding its state in memory. That is fine for a few players
  on one instance; a second instance would not share the list unless the
  Supabase table is used as the source, which version 1 does on start only.

## What it costs, and the free tier catch

Render's free web service sleeps after a period without traffic, and the first
request after that takes several seconds to wake it. The game says "the server
did not answer" rather than hanging, so a sleeping host looks like an offline
host until it wakes. A paid instance, or a periodic ping, is what keeps it awake.
