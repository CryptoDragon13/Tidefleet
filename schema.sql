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
CREATE TABLE IF NOT EXISTS tidefleet.wallet_settings (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 address varchar(48) NOT NULL CHECK(length(address)=48),
 updated_by bigint NOT NULL REFERENCES tidefleet.players(id),
 updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE tidefleet.transfers
 ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'recorded' CHECK(status IN ('recorded','pending','approved','rejected')),
 ADD COLUMN IF NOT EXISTS reviewed_by bigint REFERENCES tidefleet.players(id),
 ADD COLUMN IF NOT EXISTS reviewed_at timestamptz;
CREATE INDEX IF NOT EXISTS pending_withdrawal_idx ON tidefleet.transfers(id) WHERE status='pending';
REVOKE ALL ON tidefleet.wallet_settings FROM PUBLIC;
CREATE TABLE IF NOT EXISTS tidefleet.sandbox_payments (
 order_id uuid PRIMARY KEY,
 player bigint NOT NULL REFERENCES tidefleet.players(id),
 currency text NOT NULL,
 amount numeric(12,2) NOT NULL CHECK(amount BETWEEN 1 AND 10000),
 payment_id text UNIQUE,
 status text NOT NULL DEFAULT 'creating',
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sandbox_player_idx ON tidefleet.sandbox_payments(player,created_at DESC);
REVOKE ALL ON tidefleet.sandbox_payments FROM PUBLIC;
