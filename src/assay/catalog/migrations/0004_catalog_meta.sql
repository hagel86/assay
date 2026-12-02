-- One row of catalog-wide metadata. The canary id is set once, when the schema is created or
-- migrated, and lets a test of a copied catalog tell a re-read from a fresh store.
CREATE TABLE catalog_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    canary_id TEXT NOT NULL
);
INSERT INTO catalog_meta (id, canary_id) VALUES (1, lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4' || substr(lower(hex(randomblob(2))), 2) || '-' || substr('89ab', 1 + (abs(random()) % 4), 1) || substr(lower(hex(randomblob(2))), 2) || '-' || lower(hex(randomblob(6))))
