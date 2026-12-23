BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '6');

CREATE TABLE IF NOT EXISTS requests (
    id              TEXT PRIMARY KEY CHECK (id GLOB 'req_*'),
    scope_type      TEXT NOT NULL CHECK (scope_type IN ('project', 'personal')),
    project_slug    TEXT,
    question        TEXT NOT NULL,
    prompt_text     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL,
    ingestion_state TEXT NOT NULL DEFAULT 'awaiting_report'
                    CHECK (ingestion_state IN ('awaiting_report', 'ingested')),
    CHECK ((scope_type = 'project') = (project_slug IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_requests_project ON requests(project_slug);

CREATE TABLE IF NOT EXISTS reports (
    id              TEXT PRIMARY KEY CHECK (id GLOB 'rep_*'),
    request_id      TEXT REFERENCES requests(id),
    scope_type      TEXT NOT NULL CHECK (scope_type IN ('project', 'personal')),
    project_slug    TEXT,
    raw_bytes       BLOB NOT NULL,
    content_sha256  TEXT NOT NULL CHECK (length(content_sha256) = 64),
    source_filename TEXT,
    provider_label  TEXT,
    imported_at     TEXT NOT NULL,
    imported_by     TEXT NOT NULL,
    review_state    TEXT NOT NULL DEFAULT 'unreviewed' CHECK (review_state IN ('unreviewed', 'reviewed')),
    reviewed_at     TEXT,
    reviewed_by     TEXT,
    digest_json     TEXT CHECK (digest_json IS NULL OR json_valid(digest_json)),
    CHECK ((scope_type = 'project') = (project_slug IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_reports_request_sha
    ON reports(request_id, content_sha256) WHERE request_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_reports_standalone_sha
    ON reports(scope_type, COALESCE(project_slug, ''), content_sha256) WHERE request_id IS NULL;
CREATE INDEX IF NOT EXISTS ix_reports_project ON reports(project_slug, review_state);

CREATE TABLE IF NOT EXISTS decisions (
    id                     TEXT PRIMARY KEY CHECK (id GLOB 'dec_*'),
    project_slug           TEXT NOT NULL,
    choice                 TEXT NOT NULL,
    rationale              TEXT NOT NULL,
    rules_out              TEXT,
    status                 TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded')),
    supersedes_decision_id TEXT REFERENCES decisions(id),
    created_at             TEXT NOT NULL,
    created_by             TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_decisions_supersedes
    ON decisions(supersedes_decision_id) WHERE supersedes_decision_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_decisions_project ON decisions(project_slug, status);

CREATE TABLE IF NOT EXISTS card_revisions (
    card_id                 TEXT NOT NULL REFERENCES cards(id),
    revision                INTEGER NOT NULL CHECK (revision >= 1),
    title                   TEXT NOT NULL,
    problem                 TEXT NOT NULL,
    when_applies            TEXT NOT NULL,
    how_to_try              TEXT NOT NULL,
    result_kind             TEXT NOT NULL CHECK (result_kind IN ('observed', 'hypothesis')),
    result_text             TEXT NOT NULL,
    limits                  TEXT NOT NULL,
    example_prompt          TEXT,
    tags_json               TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tags_json) AND json_type(tags_json) = 'array'),
    concepts_json           TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(concepts_json) AND json_type(concepts_json) = 'array'),
    public_citations_json   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(public_citations_json) AND json_type(public_citations_json) = 'array'),
    private_provenance_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(private_provenance_json) AND json_type(private_provenance_json) = 'array'),
    last_tested_at          TEXT,
    last_edited_at          TEXT NOT NULL,
    edited_by               TEXT NOT NULL,
    PRIMARY KEY (card_id, revision)
);

CREATE TABLE IF NOT EXISTS decision_evidence (
    id            INTEGER PRIMARY KEY,
    decision_id   TEXT NOT NULL REFERENCES decisions(id),
    report_id     TEXT REFERENCES reports(id),
    card_id       TEXT,
    card_revision INTEGER,
    FOREIGN KEY (card_id, card_revision) REFERENCES card_revisions(card_id, revision),
    CHECK ((report_id IS NOT NULL AND card_id IS NULL AND card_revision IS NULL)
        OR (report_id IS NULL AND card_id IS NOT NULL AND card_revision IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_evidence_report
    ON decision_evidence(decision_id, report_id) WHERE report_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_evidence_card
    ON decision_evidence(decision_id, card_id, card_revision) WHERE card_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS implementations (
    id          TEXT PRIMARY KEY CHECK (id GLOB 'imp_*'),
    decision_id TEXT NOT NULL REFERENCES decisions(id),
    repo        TEXT NOT NULL,
    change_ref  TEXT NOT NULL,
    verify_cmd  TEXT,
    notes       TEXT,
    created_at  TEXT NOT NULL,
    created_by  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_impl_decision ON implementations(decision_id);

CREATE TABLE IF NOT EXISTS verifications (
    id                TEXT PRIMARY KEY CHECK (id GLOB 'ver_*'),
    implementation_id TEXT NOT NULL REFERENCES implementations(id),
    status            TEXT NOT NULL CHECK (status IN ('pass', 'fail', 'partial')),
    notes             TEXT,
    proof_json        TEXT CHECK (proof_json IS NULL OR json_valid(proof_json)),
    verified_at       TEXT NOT NULL,
    verified_by       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ver_impl ON verifications(implementation_id);

CREATE TABLE IF NOT EXISTS cards (
    id                       TEXT PRIMARY KEY CHECK (id GLOB 'card_*'),
    scope                    TEXT NOT NULL DEFAULT 'owner' CHECK (scope = 'owner'),
    origin                   TEXT NOT NULL CHECK (origin IN ('local', 'imported')),
    current_revision         INTEGER NOT NULL CHECK (current_revision >= 1),
    imported_edition_id      TEXT,
    imported_edition_version INTEGER,
    imported_attribution     TEXT,
    imported_reuse_terms     TEXT,
    created_at               TEXT NOT NULL,
    created_by               TEXT NOT NULL,
    CHECK ((origin = 'imported') = (imported_edition_id IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cards_imported_edition
    ON cards(imported_edition_id, imported_edition_version)
    WHERE imported_edition_id IS NOT NULL AND imported_edition_version IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_cards_imported_lineage
    ON cards(imported_edition_id) WHERE imported_edition_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS share_editions (
    id                   TEXT NOT NULL CHECK (id GLOB 'ed_*'),
    edition_version      INTEGER NOT NULL DEFAULT 1 CHECK (edition_version >= 1),
    source_card_id       TEXT,
    source_card_revision INTEGER,
    share_type           TEXT NOT NULL CHECK (share_type IN ('private', 'public')),
    state                TEXT NOT NULL DEFAULT 'draft'
                         CHECK (state IN ('draft', 'exported', 'published', 'unpublished')),
    payload_json         TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    frozen_at            TEXT,
    created_by           TEXT NOT NULL,
    PRIMARY KEY (id, edition_version),
    FOREIGN KEY (source_card_id, source_card_revision) REFERENCES card_revisions(card_id, revision),
    CHECK ((state = 'draft') = (frozen_at IS NULL))
);

CREATE TABLE IF NOT EXISTS scan_cache (
    file_path  TEXT PRIMARY KEY,
    file_size  INTEGER NOT NULL,
    mtime_ns   INTEGER NOT NULL,
    status     TEXT NOT NULL,
    reason     TEXT,
    report_id  TEXT,
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_items (
    rowid        INTEGER PRIMARY KEY,
    item_key     TEXT NOT NULL UNIQUE,
    item_type    TEXT NOT NULL CHECK (item_type IN
                 ('active_decision', 'superseded_decision', 'use_case_card', 'finding', 'unreviewed_report', 'request')),
    scope        TEXT NOT NULL CHECK (scope IN ('project', 'personal', 'owner')),
    project_slug TEXT,
    date         TEXT,
    title        TEXT NOT NULL,
    tags_json    TEXT NOT NULL DEFAULT '[]',
    trust        TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    title, body, tags, concepts, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS report_sections (
    id          INTEGER PRIMARY KEY,
    report_id   TEXT NOT NULL REFERENCES reports(id),
    heading     TEXT NOT NULL,
    level       INTEGER NOT NULL,
    char_offset INTEGER NOT NULL,
    body        TEXT NOT NULL,
    UNIQUE (report_id, char_offset)
);
CREATE INDEX IF NOT EXISTS ix_report_sections_report ON report_sections(report_id);

CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
    heading, body, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS graph_nodes (
    node_key     TEXT PRIMARY KEY,
    node_type    TEXT NOT NULL,
    scope        TEXT NOT NULL,
    project_slug TEXT,
    weight       REAL NOT NULL DEFAULT 1.0,
    vec          BLOB,
    embed_model  TEXT,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_graph_nodes_scope ON graph_nodes(scope, project_slug);

CREATE TABLE IF NOT EXISTS graph_edges (
    src_key TEXT NOT NULL,
    dst_key TEXT NOT NULL,
    kind    TEXT NOT NULL,
    weight  REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (src_key, dst_key, kind)
);
CREATE INDEX IF NOT EXISTS ix_graph_edges_dst ON graph_edges(dst_key);

-- Immutability guards (defence in depth; the application never attempts these).
CREATE TRIGGER IF NOT EXISTS trg_reports_bytes_immutable
BEFORE UPDATE ON reports
WHEN NEW.raw_bytes IS NOT OLD.raw_bytes OR NEW.content_sha256 IS NOT OLD.content_sha256
  OR NEW.id IS NOT OLD.id OR NEW.request_id IS NOT OLD.request_id
BEGIN SELECT RAISE(ABORT, 'report bytes are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_reports_no_delete
BEFORE DELETE ON reports
BEGIN SELECT RAISE(ABORT, 'reports cannot be deleted'); END;

CREATE TRIGGER IF NOT EXISTS trg_card_revisions_no_update
BEFORE UPDATE ON card_revisions
BEGIN SELECT RAISE(ABORT, 'card revisions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_card_revisions_no_delete
BEFORE DELETE ON card_revisions
BEGIN SELECT RAISE(ABORT, 'card revisions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_decisions_record_immutable
BEFORE UPDATE ON decisions
WHEN NEW.id IS NOT OLD.id OR NEW.project_slug IS NOT OLD.project_slug
  OR NEW.choice IS NOT OLD.choice OR NEW.rationale IS NOT OLD.rationale
  OR NEW.supersedes_decision_id IS NOT OLD.supersedes_decision_id
  OR NEW.created_at IS NOT OLD.created_at OR NEW.created_by IS NOT OLD.created_by
  OR (OLD.status = 'superseded' AND NEW.status = 'active')
BEGIN SELECT RAISE(ABORT, 'decision records are immutable (only active -> superseded is allowed)'); END;

CREATE TRIGGER IF NOT EXISTS trg_evidence_no_update
BEFORE UPDATE ON decision_evidence
BEGIN SELECT RAISE(ABORT, 'decision evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_evidence_no_delete
BEFORE DELETE ON decision_evidence
BEGIN SELECT RAISE(ABORT, 'decision evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_share_payload_allowlist_insert
BEFORE INSERT ON share_editions
WHEN json_valid(NEW.payload_json) = 0
  OR json_type(NEW.payload_json) <> 'object'
  OR EXISTS (SELECT 1 FROM json_each(NEW.payload_json) WHERE key NOT IN ('title', 'problem', 'when_applies', 'how_to_try', 'result_kind', 'result_text', 'limits', 'example_prompt', 'tags', 'concepts', 'last_tested_at', 'attribution', 'reuse_terms', 'approved_citations'))
BEGIN SELECT RAISE(ABORT, 'share payload contains non-allowlisted keys'); END;

CREATE TRIGGER IF NOT EXISTS trg_share_payload_allowlist_update
BEFORE UPDATE OF payload_json ON share_editions
WHEN json_valid(NEW.payload_json) = 0
  OR json_type(NEW.payload_json) <> 'object'
  OR EXISTS (SELECT 1 FROM json_each(NEW.payload_json) WHERE key NOT IN ('title', 'problem', 'when_applies', 'how_to_try', 'result_kind', 'result_text', 'limits', 'example_prompt', 'tags', 'concepts', 'last_tested_at', 'attribution', 'reuse_terms', 'approved_citations'))
BEGIN SELECT RAISE(ABORT, 'share payload contains non-allowlisted keys'); END;

CREATE TRIGGER IF NOT EXISTS trg_share_frozen_immutable
BEFORE UPDATE ON share_editions
WHEN OLD.frozen_at IS NOT NULL AND (
       NEW.payload_json IS NOT OLD.payload_json
    OR NEW.frozen_at IS NOT OLD.frozen_at
    OR NEW.id IS NOT OLD.id
    OR NEW.edition_version IS NOT OLD.edition_version
    OR NEW.share_type IS NOT OLD.share_type
    OR NEW.source_card_id IS NOT OLD.source_card_id
    OR NEW.source_card_revision IS NOT OLD.source_card_revision)
BEGIN SELECT RAISE(ABORT, 'frozen share editions are immutable'); END;

-- Schema 2: which git repo belongs to which project. Matched on the repo's top folder first,
-- then on its remote address (so a moved or re-cloned repo still finds its project).
CREATE TABLE IF NOT EXISTS repo_links (
    repo_root    TEXT PRIMARY KEY,
    remote_url   TEXT,
    project_slug TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_repo_links_remote ON repo_links(remote_url);

COMMIT;
