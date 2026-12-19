CREATE SCHEMA IF NOT EXISTS tidefleet;
REVOKE ALL ON SCHEMA tidefleet FROM PUBLIC;
CREATE TABLE IF NOT EXISTS tidefleet.players (
 id bigint PRIMARY KEY,
 parent bigint REFERENCES tidefleet.players(id),
 joined date NOT NULL DEFAULT CURRENT_DATE,
 deposits numeric NOT NULL DEFAULT 0,
 rewards numeric NOT NULL DEFAULT 0,
 state jsonb NOT NULL DEFAULT '{}',
 CHECK(parent IS DISTINCT FROM id)
);
CREATE INDEX IF NOT EXISTS players_parent_idx ON tidefleet.players(parent);
CREATE TABLE IF NOT EXISTS tidefleet.transfers (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 player bigint NOT NULL REFERENCES tidefleet.players(id),
 at_ms bigint NOT NULL,
 kind smallint NOT NULL CHECK(kind IN (1,2)),
 method smallint NOT NULL CHECK(method IN (0,1)),
 amount numeric(12,2) NOT NULL CHECK(amount>0)
);
CREATE INDEX IF NOT EXISTS transfers_player_idx ON tidefleet.transfers(player,id DESC);
CREATE TABLE IF NOT EXISTS tidefleet.admins (
 player bigint PRIMARY KEY REFERENCES tidefleet.players(id) ON DELETE CASCADE
);
REVOKE ALL ON tidefleet.admins FROM PUBLIC;
