-- The pmm database schema: the one master copy (design doc 2.3).
-- pmm-db (Rust) runs it with include_str! and owns every later version change; pmm-worker (Python) runs it only
-- to make a new database (init, demo) and otherwise stops if meta.schema_version differs (exit code 5).
-- Change it only together with schema_version and an upgrade step in pmm-db, and update
-- tests/golden/schema_objects.json (both the Rust and the Python test compare against it). Each version as it was
-- is kept in app/crates/pmm-db/tests/fixtures/schema_v{N}.sql, for the upgrade tests.
--
-- Every connection sets: PRAGMA journal_mode=WAL; foreign_keys=ON; busy_timeout=5000

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
-- keys: schema_version='5' (2: person_reps, 3: face_vecs and frame_vecs, 4: framegrab_checked.kind,
--       5: without the places of buffalo_l's and DINOv2's vectors),
--       migrated_from_v25, real_moves_confirmed (of a DB made from the old pmm's; nothing reads them any more),
--       data_version (a number: +1 on every change that makes the candidates stale; design doc 6.4),
--       video_fp_settings (JSON: the [analysis] settings the video fingerprints were taken with; written by scan),
--       face_model ('face_kprpe': whose face vectors the candidates are made from. Vectors of two models cannot be
--       compared; a database with another value is refused by pmm-worker),
--       former_person:<batch> ('folder person is_primary': the operation made a new person's folder where this
--       merged-away person's was; given back when it is undone, and then removed),
--       turned_videos ('done', or JSON: how far analyze has looked for videos analysed before their frames were
--       turned upright; analysis/turned.py),
--       demo (this is pmm-worker demo's made-up data: serve finds the drawn faces without the models)

-- ===== the analysis core (compatible with the old pmm; ids are carried over as they are) =====
CREATE TABLE files (
    id                  INTEGER PRIMARY KEY,
    root                TEXT NOT NULL,          -- the [[roots]] name in the settings
    rel_path            TEXT NOT NULL,          -- "\"-separated
    kind                TEXT NOT NULL CHECK (kind IN ('image','video','sidecar','other')),
    parent_id           INTEGER NULL REFERENCES files(id),   -- a sidecar's parent
    size                INTEGER,
    mtime_ns            INTEGER,
    fp                  TEXT NULL,              -- video: "size:blake2b128" (scan), image: "b2:blake2b256" (analysis)
    full_hash           TEXT NULL,
    width INTEGER, height INTEGER, duration REAL, codec TEXT,
    keyframe_interval_s REAL, frame_interval_s REAL, audio_bps INTEGER NULL,
    analysis_state      TEXT NOT NULL DEFAULT 'pending' CHECK (analysis_state IN ('pending','done','error')),
    analysis_error      TEXT,
    model_failures      INTEGER NOT NULL DEFAULT 0,
    analyzed_at         TEXT NULL,
    present             INTEGER NOT NULL DEFAULT 1,
    UNIQUE (root, rel_path)
);
-- dropped from the old pmm: detail_q, detail_fp (only duplicate detection used them)
CREATE INDEX idx_files_fp        ON files(fp);
CREATE INDEX idx_files_full_hash ON files(full_hash);
CREATE INDEX idx_files_parent    ON files(parent_id);
CREATE INDEX idx_files_state     ON files(analysis_state);

CREATE TABLE frames (                                  -- a picture has one, a video one per moment looked at
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    idx INTEGER NOT NULL, pts REAL NULL, phash INTEGER,
    UNIQUE (file_id, idx)
);
CREATE INDEX idx_frames_file ON frames(file_id);

CREATE TABLE faces (                                   -- the boxes are in the original's pixels
    id INTEGER PRIMARY KEY,
    file_id  INTEGER NOT NULL REFERENCES files(id),
    frame_id INTEGER NOT NULL REFERENCES frames(id),
    x1 REAL, y1 REAL, x2 REAL, y2 REAL,
    det_score REAL, face_px REAL, blur REAL, yaw REAL, pitch REAL, roll REAL
);
CREATE INDEX idx_faces_file  ON faces(file_id);
CREATE INDEX idx_faces_frame ON faces(frame_id);

CREATE TABLE feature_shards (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('face_kprpe','siglip2','dinov3')),
    path TEXT NOT NULL,                                -- "00001.f16" (the name under data_dir/features/<kind>/)
    dim INTEGER,
    committed_rows INTEGER
);

-- the vectors: kind says which model made it, (shard, row) is the place in a shard of the same
-- kind. No row: not made yet. They go away with their face or frame (a re-analysis makes those anew)
CREATE TABLE face_vecs (
    face_id INTEGER NOT NULL REFERENCES faces(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL CHECK (kind IN ('face_kprpe')),
    shard   INTEGER NOT NULL,                          -- feature_shards.id
    row     INTEGER NOT NULL,
    PRIMARY KEY (face_id, kind)
) WITHOUT ROWID;

CREATE TABLE frame_vecs (
    frame_id INTEGER NOT NULL REFERENCES frames(id) ON DELETE CASCADE,
    kind     TEXT NOT NULL CHECK (kind IN ('siglip2','dinov3')),
    shard    INTEGER NOT NULL,                         -- feature_shards.id
    row      INTEGER NOT NULL,
    PRIMARY KEY (frame_id, kind)
) WITHOUT ROWID;

-- ===== persons and folders =====
CREATE TABLE persons (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,          -- the shown name = the last part of the primary folder (renaming renames it)
    cover_face_id INTEGER NULL,           -- the cover face (no REFERENCES: re-analysis changes faces.id; pick again if gone)
    merged_into   INTEGER NULL REFERENCES persons(id),   -- set on the merged-away side; the row is kept
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX idx_persons_merged ON persons(merged_into);
-- a person with no folder at all (e.g. its folder's role was changed) is not shown

-- every folder in a person root (kind=person). scan makes the rows and sets present=0 when one is gone (rows are kept)
CREATE TABLE folders (
    id          INTEGER PRIMARY KEY,
    root        TEXT NOT NULL,
    rel_dir     TEXT NOT NULL,                 -- "" is the root itself
    present     INTEGER NOT NULL DEFAULT 1,
    role        TEXT NOT NULL DEFAULT 'unset' CHECK (role IN (
                    'category',   -- sorts persons into genres
                    'person',     -- a person's folder (everything below is this person's content)
                    'content',    -- a subfolder inside a person's folder
                    'group',      -- kept as several people (can be a destination; not used as a reference for matching)
                    'sort',       -- its content goes to each person until it is empty (a mixed bag, or people to split)
                    'unset')),    -- not decided yet (before the estimate)
    role_source TEXT NOT NULL DEFAULT 'estimated' CHECK (role_source IN ('estimated','owner')),
    needs_check INTEGER NOT NULL DEFAULT 0,    -- the estimate is unsure (several people: group or sort?)
    person_id   INTEGER NULL REFERENCES persons(id),   -- only when role='person'
    is_primary  INTEGER NOT NULL DEFAULT 0,             -- the folder files of the person are moved to (one per person)
    -- below: statistics that folder-stats rebuilds (material for the estimate, and for the screens)
    n_direct      INTEGER,     -- photos and videos directly in this folder
    n_tree        INTEGER,     -- photos and videos anywhere below it
    n_faced_tree  INTEGER,
    top_share     REAL,        -- of the files below with a face, the share of the largest group of faces
    second_share  REAL,
    n_clusters    INTEGER,     -- face groups of at least multi_share
    top_face_ids  TEXT,        -- the cover faces of the top 3 groups (JSON): shows whose folder it is
    stats_at      TEXT,
    UNIQUE (root, rel_dir)
);
CREATE INDEX idx_folders_person ON folders(person_id);
CREATE INDEX idx_folders_role   ON folders(role);
CREATE UNIQUE INDEX idx_folders_primary ON folders(person_id) WHERE is_primary = 1;

-- the owner's decisions in the new app. Never rebuilt. A new decision on the same target overwrites (UNIQUE);
-- undoing one sets revoked_at
CREATE TABLE verdicts (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN (
                    'different',     -- persons a and b are different people (never a merge candidate again)
                    'member',        -- the file is person a (never an outlier candidate again)
                    'not_member',    -- the file is not person a (left out of sort candidates and outliers)
                    'skip')),        -- the file was passed over (not "has candidates" until its content changes)
    a_person    INTEGER NULL REFERENCES persons(id),   -- NULL for skip
    b_person    INTEGER NOT NULL DEFAULT 0,             -- only for different; a < b
    file_id     INTEGER NOT NULL DEFAULT 0,             -- member / not_member / skip
    file_fp     TEXT,                                   -- the content when decided; the decision lapses if it changes
    decided_at  TEXT NOT NULL,
    revoked_at  TEXT NULL,
    UNIQUE (kind, a_person, b_person, file_id)
);
CREATE INDEX idx_verdicts_file ON verdicts(file_id);

-- ===== computed candidates (the worker rebuilds them whole) =====
CREATE TABLE match_candidates (       -- the top 3 "maybe this person" for each file to sort (Pre and role='sort')
    file_id     INTEGER NOT NULL,
    rank        INTEGER NOT NULL,
    person_id   INTEGER NOT NULL,
    score       REAL NOT NULL,
    via         TEXT NOT NULL CHECK (via IN (
                    'face',
                    'same_content',   -- a file with the same content is the person's
                    'scene')),        -- no face to compare: the place and clothes look like the person's files
    q_face_id   INTEGER, ref_face_id INTEGER,          -- the most alike pair of faces (shown side by side);
                                                       -- via 'scene': of pictures or frames, so frames.id
    run_id      INTEGER NOT NULL REFERENCES worker_runs(id),
    PRIMARY KEY (file_id, rank)
);
CREATE INDEX idx_match_person ON match_candidates(person_id);

CREATE TABLE person_pairs (           -- merge candidates: pairs of persons that look like the same person
    a_person INTEGER NOT NULL, b_person INTEGER NOT NULL,
    score REAL NOT NULL, n_matched INTEGER, n_reps INTEGER,
    a_face_id INTEGER, b_face_id INTEGER,
    run_id INTEGER NOT NULL REFERENCES worker_runs(id),
    PRIMARY KEY (a_person, b_person), CHECK (a_person < b_person)
);

CREATE TABLE member_outliers (        -- outlier candidates: files in a person's folder that do not look like them
    file_id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL,
    own_score REAL,                   -- the best likeness to the person's cover faces (NULL without a face)
    best_other_person INTEGER NULL, best_other_score REAL NULL,
    reason TEXT NOT NULL CHECK (reason IN ('other_person','minority')),
    run_id INTEGER NOT NULL REFERENCES worker_runs(id)
);
CREATE INDEX idx_outliers_person ON member_outliers(person_id);

CREATE TABLE person_reps (            -- each person's representative faces (match-people rebuilds them whole)
    person_id INTEGER NOT NULL,
    rank      INTEGER NOT NULL,       -- 1 is the face that stands for the person best (the list's face without a cover)
    face_id   INTEGER NOT NULL,       -- no REFERENCES, like the other candidates: re-analysis changes faces.id
    run_id    INTEGER NOT NULL REFERENCES worker_runs(id),
    PRIMARY KEY (person_id, rank)
);

-- ===== frame grabs =====
CREATE TABLE framegrab_matches (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES files(id),
    video_id INTEGER NOT NULL REFERENCES files(id),
    pts REAL, coarse_sim REAL, ncc REAL, inliers INTEGER, scale REAL,
    not_grab INTEGER,                 -- the image is larger (probably not a frame grab)
    frame_thumb TEXT,                 -- "thumbs/framegrab/<id>.jpg"
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','retreated','dismissed')),
    decided_at TEXT NULL
);
CREATE INDEX idx_fgm_image  ON framegrab_matches(image_id);
CREATE INDEX idx_fgm_video  ON framegrab_matches(video_id);
CREATE INDEX idx_fgm_status ON framegrab_matches(status);

CREATE TABLE framegrab_checked (      -- as in the old pmm, and which vectors the coarse search used
    image_id INTEGER PRIMARY KEY REFERENCES files(id),
    fp TEXT, checked_at TEXT, matched INTEGER,
    kind TEXT NOT NULL CHECK (kind IN ('dino','dinov3'))  -- 'dino': the old pmm's DINOv2; 'dinov3': this worker's
);

-- ===== the record =====
CREATE TABLE move_log (
    id          INTEGER PRIMARY KEY,
    batch       INTEGER NOT NULL,          -- one operation (one button, one key): the unit of undo
    seq         INTEGER NOT NULL,
    action      TEXT NOT NULL CHECK (action IN (
                    'move',        -- moved a file
                    'retreat',     -- moved a file to the retreat folder (frame grabs, junk files)
                    'move_dir',    -- moved a whole folder (a person to another category; content subfolders on merge)
                    'rename_dir',  -- renamed a folder (a person's name changed)
                    'mkdir',       -- made a folder
                    'rmdir')),     -- removed an empty folder (RemoveDirectoryW: always fails if anything is inside)
    file_id     INTEGER NULL,
    src         TEXT NOT NULL,             -- absolute path
    dst         TEXT NOT NULL,             -- absolute path (the real name after numbering; empty for rmdir)
    state       TEXT NOT NULL CHECK (state IN ('planned','done','failed','undone','undo_failed')),
    error       TEXT NULL,
    reason      TEXT NOT NULL DEFAULT '',  -- 'sort','merge','split','category','rename','framegrab','cleanup','manual'
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX idx_move_log_batch ON move_log(batch, seq);
CREATE INDEX idx_move_log_file  ON move_log(file_id);
CREATE INDEX idx_move_log_src   ON move_log(src);
CREATE INDEX idx_move_log_dst   ON move_log(dst);

CREATE TABLE worker_runs (
    id          INTEGER PRIMARY KEY,
    command     TEXT NOT NULL,             -- 'scan','analyze','folder-stats','match-people','framegrab','init' ...
    args_json   TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT NULL,
    status      TEXT NOT NULL CHECK (status IN ('running','done','failed','cancelled','aborted')),
    data_version INTEGER NULL,             -- the meta.data_version the computation used (to tell stale results)
    summary_json TEXT NULL
);

INSERT INTO meta (key, value) VALUES ('schema_version', '5'), ('data_version', '0'), ('face_model', 'face_kprpe');
