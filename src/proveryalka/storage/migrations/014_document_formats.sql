CREATE TABLE source_documents_new (
 source_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
 filename TEXT NOT NULL, format TEXT NOT NULL CHECK(length(format) BETWEEN 1 AND 16),
 media_type TEXT NOT NULL, size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
 sha256 TEXT NOT NULL, characters INTEGER NOT NULL CHECK(characters > 0), created_at TEXT NOT NULL,
 skipped_json TEXT NOT NULL DEFAULT '[]',
 FOREIGN KEY(source_id, session_id) REFERENCES sources(id, session_id)
);
INSERT INTO source_documents_new(source_id,session_id,filename,format,media_type,size_bytes,sha256,characters,created_at)
 SELECT source_id,session_id,filename,format,media_type,size_bytes,sha256,characters,created_at FROM source_documents;
DROP TABLE source_documents;
ALTER TABLE source_documents_new RENAME TO source_documents;
