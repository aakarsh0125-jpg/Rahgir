-- Traveler server tables for Supabase.
-- Paste this whole file into the Supabase SQL editor once, then press Run.
-- The server uses the service_role key, which ignores row level security, so
-- these tables stay closed to everyone else.

create table if not exists players (
  id          text primary key,
  name        text not null,
  token       text not null unique,
  x           integer not null default 0,
  y           integer not null default 0,
  z           integer not null default 0,
  facing      integer not null default 0,
  map         text not null default 'city',
  last_seen   timestamptz not null default now(),
  created_at  timestamptz not null default now()
);

create index if not exists players_last_seen on players (last_seen desc);

create table if not exists chat (
  id          bigserial primary key,
  player      text not null,
  channel     text not null default 'local',
  body        text not null,
  created_at  timestamptz not null default now()
);

create index if not exists chat_created_at on chat (created_at desc);

alter table players enable row level security;
alter table chat enable row level security;
-- no policies: with row level security on and no policy, only the service_role
-- key can read or write these tables. That is the key the server holds.
