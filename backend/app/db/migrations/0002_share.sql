-- Share and Receive (BE-70 Same Wi-Fi, BE-71 Anywhere): history of finished and running transfers.
-- Sessions, codes, keys and peers live in memory only and are never written here.
CREATE TABLE share_transfers (
    id             INTEGER PRIMARY KEY,
    mode           TEXT NOT NULL DEFAULT 'lan' CHECK (mode IN ('lan','anywhere')),
    direction      TEXT NOT NULL CHECK (direction IN ('send','receive')),
    peer_label     TEXT NOT NULL,
    file_name      TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL,
    bytes_done     INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL CHECK (status IN ('in_progress','done','failed','cancelled')),
    saved_rel_path TEXT,            -- receive: path relative to the workspace root
    file_id        INTEGER,         -- send: files.id; receive: once indexed (optional)
    error          TEXT,
    started_at     TEXT NOT NULL,   -- ISO 8601 UTC, like everywhere else
    finished_at    TEXT
);
CREATE INDEX idx_share_transfers_started ON share_transfers(started_at DESC);
