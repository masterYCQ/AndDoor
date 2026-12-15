CREATE TABLE categories (
 id VARCHAR(36) PRIMARY KEY NOT NULL,
 name TEXT NOT NULL UNIQUE,
 builtin INTEGER NOT NULL DEFAULT 0 CHECK (builtin IN (0,1))
);
INSERT INTO categories (id,name,builtin) VALUES ('00000000-0000-7000-8000-000000000001','未分类',1);
CREATE TABLE websites (
 id VARCHAR(36) PRIMARY KEY NOT NULL,
 url TEXT NOT NULL,
 url_key CHAR(64) NOT NULL UNIQUE,
 name TEXT NOT NULL,
 description TEXT NOT NULL,
 owner TEXT NOT NULL,
 contact TEXT NOT NULL,
 category_id VARCHAR(36) NOT NULL REFERENCES categories(id),
 version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
 deleted_at VARCHAR(32)
);
CREATE INDEX ix_websites_deleted_at ON websites(deleted_at);
CREATE TABLE catalog_state (id INTEGER PRIMARY KEY CHECK (id=1), version BIGINT NOT NULL);
INSERT INTO catalog_state VALUES (1,0);
CREATE TABLE operations (key_id VARCHAR(36) PRIMARY KEY NOT NULL, fingerprint CHAR(64) NOT NULL, result_id VARCHAR(36) NOT NULL);
