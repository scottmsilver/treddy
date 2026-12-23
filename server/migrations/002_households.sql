CREATE TABLE households (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at INTEGER NOT NULL
) STRICT;

-- A person. Either they signed in with a phone (account_id), or a household looks after them.
CREATE TABLE profiles (
  id TEXT PRIMARY KEY,
  account_id TEXT UNIQUE REFERENCES accounts (id) ON DELETE CASCADE,
  managed_by TEXT REFERENCES households (id) ON DELETE CASCADE,
  name TEXT, -- null for someone with an account, whose name is kept there
  created_at INTEGER NOT NULL,
  CHECK ((account_id IS NULL) <> (managed_by IS NULL)),
  CHECK ((account_id IS NULL) = (name IS NOT NULL))
) STRICT;

-- A random version 4 UUID for everyone who already has an account.
INSERT INTO profiles (id, account_id, created_at)
SELECT lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || substr(hex(randomblob(2)), 2)
             || '-a' || substr(hex(randomblob(2)), 2) || '-' || hex(randomblob(6))),
       id, created_at
FROM accounts;

CREATE TABLE members (
  household_id TEXT NOT NULL REFERENCES households (id) ON DELETE CASCADE,
  profile_id TEXT NOT NULL REFERENCES profiles (id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('manager', 'member')),
  added_at INTEGER NOT NULL,
  PRIMARY KEY (household_id, profile_id)
) STRICT;
CREATE INDEX members_by_profile ON members (profile_id);

CREATE TABLE treadmills (
  id TEXT PRIMARY KEY,
  household_id TEXT NOT NULL REFERENCES households (id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  key_hash BLOB UNIQUE, -- null once removed, so its key opens nothing
  created_at INTEGER NOT NULL,
  last_seen_at INTEGER,
  removed_at INTEGER,
  CHECK ((key_hash IS NULL) = (removed_at IS NOT NULL))
) STRICT;

-- Which person each profile on a tablet is. A null person means: don't send this one.
CREATE TABLE treadmill_people (
  treadmill_id TEXT NOT NULL REFERENCES treadmills (id) ON DELETE CASCADE,
  local_id TEXT NOT NULL,
  profile_id TEXT REFERENCES profiles (id) ON DELETE SET NULL,
  name TEXT NOT NULL, -- as this tablet last sent it, to notice a new one
  PRIMARY KEY (treadmill_id, local_id)
) STRICT;
CREATE INDEX treadmill_people_by_profile ON treadmill_people (profile_id);

CREATE TABLE pairings (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('treadmill', 'phone')),
  code_hash BLOB NOT NULL UNIQUE,
  key_hash BLOB NOT NULL, -- who may ask about it; for a treadmill, becomes its key once approved
  name TEXT, -- the treadmill's name
  people_json TEXT, -- who is on the tablet
  treadmill_id TEXT REFERENCES treadmills (id) ON DELETE CASCADE, -- which one asks to link a phone
  local_id TEXT, -- for whom
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  done_at INTEGER
) STRICT;

CREATE TABLE runs (
  profile_id TEXT NOT NULL REFERENCES profiles (id) ON DELETE CASCADE,
  id TEXT NOT NULL,
  treadmill_id TEXT REFERENCES treadmills (id) ON DELETE SET NULL,
  body_json TEXT NOT NULL,
  ended_at INTEGER NOT NULL,
  utc_offset_min INTEGER NOT NULL,
  local_day TEXT NOT NULL, -- YYYY-MM-DD where the walker was
  elapsed_s REAL NOT NULL,
  distance_mi REAL NOT NULL,
  calories REAL NOT NULL,
  program_name TEXT,
  received_at INTEGER NOT NULL,
  PRIMARY KEY (profile_id, id)
) STRICT;
CREATE INDEX runs_newest ON runs (profile_id, ended_at, id);
CREATE INDEX runs_by_treadmill ON runs (treadmill_id, profile_id);
