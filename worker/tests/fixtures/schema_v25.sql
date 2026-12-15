-- The old pmm's schema at version 25 (src/pmm/schema.sql as it was when migrate was written; never edit it):
-- the migrate tests make made-up v25 databases from it. The old pmm writes schema_version into meta itself.
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('image','video','sidecar','other')),
    parent_id INTEGER NULL REFERENCES files(id),
    size INTEGER,
    mtime_ns INTEGER,
    fp TEXT NULL,
    full_hash TEXT NULL,
    width INTEGER,
    height INTEGER,
    duration REAL,
    codec TEXT,
    keyframe_interval_s REAL,
    frame_interval_s REAL,
    analysis_state TEXT NOT NULL DEFAULT 'pending' CHECK (analysis_state IN ('pending','done','error')),
    analysis_error TEXT,
    model_failures INTEGER NOT NULL DEFAULT 0,
    detail_q TEXT NULL,
    detail_fp TEXT NULL,
    audio_bps INTEGER NULL,
    present INTEGER NOT NULL DEFAULT 1,
    analyzed_at TEXT NULL,
    UNIQUE (root, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_files_fp ON files(fp);
CREATE INDEX IF NOT EXISTS idx_files_full_hash ON files(full_hash);
CREATE INDEX IF NOT EXISTS idx_files_parent ON files(parent_id);
CREATE INDEX IF NOT EXISTS idx_files_state ON files(analysis_state);

CREATE TABLE IF NOT EXISTS frames (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    idx INTEGER NOT NULL,
    pts REAL NULL,
    phash INTEGER,
    dino_shard INTEGER,
    dino_row INTEGER,
    UNIQUE (file_id, idx)
);
CREATE INDEX IF NOT EXISTS idx_frames_file ON frames(file_id);

CREATE TABLE IF NOT EXISTS faces (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    frame_id INTEGER NOT NULL REFERENCES frames(id),
    x1 REAL, y1 REAL, x2 REAL, y2 REAL,
    det_score REAL,
    face_px REAL,
    blur REAL,
    yaw REAL, pitch REAL, roll REAL,
    emb_shard INTEGER,
    emb_row INTEGER
);
CREATE INDEX IF NOT EXISTS idx_faces_file ON faces(file_id);
CREATE INDEX IF NOT EXISTS idx_faces_frame ON faces(frame_id);

CREATE TABLE IF NOT EXISTS feature_shards (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('dino','face','siglip')),
    path TEXT NOT NULL,
    dim INTEGER,
    committed_rows INTEGER
);

CREATE TABLE IF NOT EXISTS dup_groups (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('exact','visual','video','partial','framegrab')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','decided','dismissed'))
);

CREATE TABLE IF NOT EXISTS dup_members (
    group_id INTEGER NOT NULL REFERENCES dup_groups(id),
    file_id INTEGER NOT NULL REFERENCES files(id),
    role TEXT CHECK (role IN ('keep','retreat','undecided')),
    detail TEXT,
    PRIMARY KEY (group_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_dup_members_file ON dup_members(file_id);

CREATE TABLE IF NOT EXISTS framegrab_matches (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES files(id),
    video_id INTEGER NOT NULL REFERENCES files(id),
    pts REAL,
    coarse_sim REAL,
    ncc REAL,
    inliers INTEGER,
    scale REAL,
    not_grab INTEGER,
    frame_thumb TEXT,
    group_id INTEGER NULL REFERENCES dup_groups(id)
);
CREATE INDEX IF NOT EXISTS idx_fgm_image ON framegrab_matches(image_id);
CREATE INDEX IF NOT EXISTS idx_fgm_video ON framegrab_matches(video_id);
CREATE INDEX IF NOT EXISTS idx_fgm_group ON framegrab_matches(group_id);

CREATE TABLE IF NOT EXISTS framegrab_checked (
    image_id INTEGER PRIMARY KEY REFERENCES files(id),
    fp TEXT,
    checked_at TEXT,
    matched INTEGER
);

CREATE TABLE IF NOT EXISTS video_pair_checks (
    a_id INTEGER NOT NULL REFERENCES files(id),
    b_id INTEGER NOT NULL REFERENCES files(id),
    a_fp TEXT,
    b_fp TEXT,
    matched INTEGER NOT NULL,
    cand_offset_s REAL,
    max_dist INTEGER,
    offset_s REAL,
    checked INTEGER,
    passed INTEGER,
    checked_at TEXT,
    PRIMARY KEY (a_id, b_id)
);

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('dup_retreat','framegrab_retreat','person_move')),
    created_at TEXT,
    state TEXT NOT NULL CHECK (state IN ('planned','running','done','undone','partially_undone')),
    snapshot_name TEXT,
    db_backup TEXT,
    runner TEXT NULL,
    runner_since TEXT NULL
);

CREATE TABLE IF NOT EXISTS move_ops (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    seq INTEGER NOT NULL,
    file_id INTEGER NOT NULL REFERENCES files(id),
    src TEXT,
    dst TEXT,
    fp TEXT,
    state TEXT NOT NULL CHECK (state IN ('planned','running','done','skipped','ambiguous','undone','undo_skipped')),
    reason TEXT,
    undo_dst TEXT,
    updated_at TEXT,
    keep_file_id INTEGER NULL REFERENCES files(id)
);
CREATE INDEX IF NOT EXISTS idx_move_ops_batch ON move_ops(batch_id, seq);
CREATE INDEX IF NOT EXISTS idx_move_ops_batch_file ON move_ops(batch_id, file_id);
-- the batches that moved a file (undo_blockers: which later batches touched this batch's files)
CREATE INDEX IF NOT EXISTS idx_move_ops_file ON move_ops(file_id);

CREATE TABLE IF NOT EXISTS created_dirs (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    path TEXT,
    depth INTEGER
);

CREATE TABLE IF NOT EXISTS people_runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    stats_json TEXT
);

CREATE TABLE IF NOT EXISTS people_folders (
    id INTEGER PRIMARY KEY,
    root TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    n_files INTEGER,
    n_faced INTEGER,
    n_faceless INTEGER,
    est_kind TEXT NOT NULL CHECK (est_kind IN ('single','multi','mixed','few','none')),
    UNIQUE (root, rel_dir)
);

CREATE TABLE IF NOT EXISTS people_reps (
    folder_id INTEGER NOT NULL REFERENCES people_folders(id),
    face_id INTEGER NOT NULL,  -- no REFERENCES: 1a deletes a file's faces when analysing it again
    PRIMARY KEY (folder_id, face_id)
);

CREATE TABLE IF NOT EXISTS people_members (
    file_id INTEGER PRIMARY KEY REFERENCES files(id),
    folder_id INTEGER NOT NULL REFERENCES people_folders(id),
    has_face INTEGER NOT NULL,
    in_majority INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_people_members_folder ON people_members(folder_id);

CREATE TABLE IF NOT EXISTS people_proposals (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES people_runs(id),
    lane TEXT NOT NULL CHECK (lane IN ('pairs','files','mix','kinds')),
    sub TEXT NOT NULL CHECK (sub IN ('normal','attention')),
    a_folder_id INTEGER NOT NULL REFERENCES people_folders(id),
    b_folder_id INTEGER NULL REFERENCES people_folders(id),
    file_id INTEGER NULL REFERENCES files(id),
    score REAL,
    n_matched INTEGER,
    n_reps INTEGER,
    person_level INTEGER NOT NULL DEFAULT 0,
    matches TEXT
);
CREATE INDEX IF NOT EXISTS idx_people_proposals_lane ON people_proposals(lane, sub, id);
CREATE INDEX IF NOT EXISTS idx_people_proposals_run ON people_proposals(run_id, lane);

CREATE TABLE IF NOT EXISTS people_decisions (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('pair','file','mix','kind')),
    a_root TEXT NOT NULL,
    a_dir TEXT NOT NULL,
    b_root TEXT NOT NULL DEFAULT '',
    b_dir TEXT NOT NULL DEFAULT '',
    file_id INTEGER NOT NULL DEFAULT 0,
    file_fp TEXT,
    verdict TEXT NOT NULL,
    score REAL,
    person_level INTEGER NOT NULL DEFAULT 0,
    decided_at TEXT NOT NULL,
    UNIQUE (kind, a_root, a_dir, b_root, b_dir, file_id)
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY,
    parent_id INTEGER NULL REFERENCES categories(id),
    name TEXT NOT NULL,
    sort INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS persons (
    id INTEGER PRIMARY KEY,
    number INTEGER NOT NULL UNIQUE,
    memo TEXT NOT NULL DEFAULT '',
    category_id INTEGER NULL REFERENCES categories(id),
    merged_into INTEGER NULL REFERENCES persons(id),
    single INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    name_tags TEXT NULL
);

CREATE TABLE IF NOT EXISTS person_folders (
    person_id INTEGER NOT NULL REFERENCES persons(id),
    root TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    PRIMARY KEY (root, rel_dir)
);
CREATE INDEX IF NOT EXISTS idx_person_folders_person ON person_folders(person_id);
CREATE INDEX IF NOT EXISTS idx_persons_merged ON persons(merged_into);

CREATE TABLE IF NOT EXISTS combos (
    id INTEGER PRIMARY KEY,
    number INTEGER NULL UNIQUE,
    persons TEXT NOT NULL UNIQUE,
    category_id INTEGER NULL REFERENCES categories(id)
);

CREATE TABLE IF NOT EXISTS person_files (
    file_id INTEGER PRIMARY KEY REFERENCES files(id),
    person_id INTEGER NULL REFERENCES persons(id),
    combo_id INTEGER NULL REFERENCES combos(id),
    reason TEXT NOT NULL CHECK (reason IN ('majority','faceless','folder','file','main','combo','single','pre','dup'))
);
CREATE INDEX IF NOT EXISTS idx_person_files_person ON person_files(person_id);
CREATE INDEX IF NOT EXISTS idx_person_files_combo ON person_files(combo_id);

CREATE TABLE IF NOT EXISTS main_choices (
    file_id INTEGER PRIMARY KEY REFERENCES files(id),
    persons TEXT NOT NULL,
    decided_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS main_pending (
    file_id INTEGER PRIMARY KEY REFERENCES files(id),
    persons TEXT NOT NULL,
    ratios TEXT NOT NULL DEFAULT '{}',
    suggested TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS placed (
    person_id INTEGER NULL REFERENCES persons(id),
    combo_id INTEGER NULL REFERENCES combos(id),
    path TEXT NOT NULL,
    batch_id INTEGER NOT NULL REFERENCES batches(id)
);
CREATE INDEX IF NOT EXISTS idx_placed_path ON placed(path);  -- relocate looks a folder up once per moved file

CREATE TABLE IF NOT EXISTS dir_ops (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    seq INTEGER NOT NULL,
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('planned','running','done','skipped','ambiguous','undone','undo_skipped')),
    reason TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS tag_runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    model TEXT NOT NULL,
    vocab_fp TEXT NOT NULL,
    stats_json TEXT
);

-- scene features: photos use cell = -1, videos use cells 0..8
CREATE TABLE IF NOT EXISTS tag_scene_feats (
    file_id INTEGER NOT NULL REFERENCES files(id),
    cell INTEGER NOT NULL,
    fp TEXT,
    shard INTEGER NOT NULL,
    row INTEGER NOT NULL,
    PRIMARY KEY (file_id, cell)
);

-- face-crop features, no REFERENCES on face_id (same reason as people_reps), failed = missing | changed | decode
CREATE TABLE IF NOT EXISTS tag_look_feats (
    face_id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL,
    fp TEXT,
    shard INTEGER NULL,
    row INTEGER NULL,
    failed TEXT NULL
);

-- person_id for numbered persons, (root, rel_dir) for unnumbered ones
CREATE TABLE IF NOT EXISTS unit_tags (
    person_id INTEGER NULL,
    root TEXT NOT NULL DEFAULT '',
    rel_dir TEXT NOT NULL DEFAULT '',
    tag_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('look','scene')),
    value REAL NOT NULL,
    in_name INTEGER NOT NULL,
    name TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_unit_tags_person ON unit_tags(person_id);
CREATE INDEX IF NOT EXISTS idx_unit_tags_dir ON unit_tags(root, rel_dir);

CREATE TABLE IF NOT EXISTS tag_hidden (
    root TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    tag_id TEXT NOT NULL,
    hidden_at TEXT NOT NULL,
    PRIMARY KEY (root, rel_dir, tag_id)
);

-- lumps (spec 2026-11-21-lumps-design 5.1): files that move together and have one destination. Worked out
-- again in full by pmm.lumps.assemble from the owner's decisions. A lump's id is never a decision's key
CREATE TABLE IF NOT EXISTS lumps (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('folder','file','pre')),
    root TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    file_id INTEGER NULL,
    dest TEXT NOT NULL CHECK (dest IN ('person','combo','unknown','undecided')),
    person_root TEXT NULL,
    person_dir TEXT NULL,
    combo TEXT NULL,
    why TEXT NOT NULL CHECK (why IN ('folder','approved','choice','main','main_pending','removed','unknown',
                                  'pre','pre_open','pre_combo','pre_pending','pre_faceless','dup','pre_main','pre_person','scene')),
    maybe_mixed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_lumps_place ON lumps(root, rel_dir);
CREATE INDEX IF NOT EXISTS idx_lumps_person ON lumps(person_root, person_dir);

CREATE TABLE IF NOT EXISTS lump_files (
    file_id INTEGER PRIMARY KEY REFERENCES files(id),
    lump_id INTEGER NOT NULL REFERENCES lumps(id)
);
CREATE INDEX IF NOT EXISTS idx_lump_files_lump ON lump_files(lump_id);

-- the owner sent a folder (file_id 0) or one file of it to the unknown-person place (spec 5.5)
CREATE TABLE IF NOT EXISTS lump_unknown (
    root TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    file_id INTEGER NOT NULL DEFAULT 0,
    file_fp TEXT,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (root, rel_dir, file_id)
);

-- stage 2 (spec 2026-11-21-lumps-design 5.2, 5.4): Pre candidates, worked out again in full by pmm pre
CREATE TABLE IF NOT EXISTS pre_runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    stats_json TEXT
);
-- spec 2026-11-23-pre-tiles 5.1: one question of tiles, each tile is a pre_candidates row (question_id). The
-- anchor is the file the answers to the whole question are about
CREATE TABLE IF NOT EXISTS pre_questions (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES pre_runs(id),
    anchor_file_id INTEGER NOT NULL,
    n_tiles INTEGER NOT NULL,
    n_files INTEGER NOT NULL
);
-- one per group with open files (a tile of a question). anchor_file_id is the file the owner's answers are about.
-- approved 1: the anchor already has approved files (a "these too?"). score: median likeness of the open files to
-- the group mean. question_id: its question (NULL: made before v16). rep_file_id: the open file shown for the tile
-- (nearest the group mean). tile_rank: 0 = the anchor's tile, then the most alike the anchor's group first
CREATE TABLE IF NOT EXISTS pre_candidates (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES pre_runs(id),
    anchor_file_id INTEGER NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    n_open INTEGER NOT NULL,
    score REAL,
    question_id INTEGER NULL REFERENCES pre_questions(id),
    rep_file_id INTEGER NULL,
    tile_rank INTEGER NULL
);
-- sim: the file's main face against the group mean
CREATE TABLE IF NOT EXISTS pre_candidate_files (
    candidate_id INTEGER NOT NULL REFERENCES pre_candidates(id),
    file_id INTEGER NOT NULL,
    sim REAL NOT NULL,
    PRIMARY KEY (candidate_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_pre_candidate_files_file ON pre_candidate_files(file_id);
CREATE INDEX IF NOT EXISTS idx_pre_candidates_question ON pre_candidates(question_id);
-- files left out of the groups (two or more main people, or borderline), worked out again by pmm pre
CREATE TABLE IF NOT EXISTS pre_file_marks (
    file_id INTEGER PRIMARY KEY,
    mark TEXT NOT NULL CHECK (mark IN ('combo','pending'))
);
-- the owner's answers: the file belongs (or not) with the anchor file. Never worked out again
CREATE TABLE IF NOT EXISTS pre_links (
    file_id INTEGER NOT NULL,
    anchor_file_id INTEGER NOT NULL,
    file_fp TEXT,
    verdict TEXT NOT NULL CHECK (verdict IN ('same','different')),
    decided_at TEXT NOT NULL,
    PRIMARY KEY (file_id, anchor_file_id)
);
CREATE INDEX IF NOT EXISTS idx_pre_links_anchor ON pre_links(anchor_file_id);
-- the faceless check of a folder for one Pre person was answered
CREATE TABLE IF NOT EXISTS pre_folder_checks (
    root TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    anchor_file_id INTEGER NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (root, rel_dir, anchor_file_id)
);

-- stage 3 (spec 2026-11-21-lumps-design 5.3, 5.4): the owner's answers about a Pre person (named by the file answered,
-- a member of it or a lone Pre file). Never worked out again. The person: one of its folders (person_root, person_dir)
-- and its number when it has one. '' '' for new / unknown
CREATE TABLE IF NOT EXISTS pre_person_links (
    file_id INTEGER NOT NULL,
    file_fp TEXT,
    verdict TEXT NOT NULL CHECK (verdict IN ('same','different','new','unknown')),
    person_root TEXT NOT NULL DEFAULT '',
    person_dir TEXT NOT NULL DEFAULT '',
    person_id INTEGER NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (file_id, person_root, person_dir)
);
-- the owner's answers about who is mainly in a Pre file of two or more people / borderline: people is a JSON list of
-- [person_root, person_dir, person_id or null]. verdict different: not these people (asked again with others only)
CREATE TABLE IF NOT EXISTS pre_main_links (
    file_id INTEGER NOT NULL,
    file_fp TEXT,
    people TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('same','different')),
    decided_at TEXT NOT NULL,
    PRIMARY KEY (file_id, people)
);
-- worked out again by pmm pre: for each undecided Pre person, the most alike people (rank 0 first). via_dup 1: a
-- member's retreated duplicate was in this person's lump (shown first), via_scene 1: a member's scene is very like a
-- file of this person (shown first)
CREATE TABLE IF NOT EXISTS pre_match_candidates (
    run_id INTEGER NOT NULL REFERENCES pre_runs(id),
    head_file_id INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    person_root TEXT NOT NULL,
    person_dir TEXT NOT NULL,
    score REAL,
    n_matched INTEGER,
    n_reps INTEGER,
    via_dup INTEGER NOT NULL DEFAULT 0,
    via_scene INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, head_file_id, rank)
);
-- worked out again by pmm pre: combo / pending Pre files by the people mainly in them. borderline 1: asked one file
-- at a time
CREATE TABLE IF NOT EXISTS pre_main_candidates (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES pre_runs(id),
    people TEXT NOT NULL,
    borderline INTEGER NOT NULL DEFAULT 0,
    n_open INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pre_main_candidate_files (
    candidate_id INTEGER NOT NULL REFERENCES pre_main_candidates(id),
    file_id INTEGER NOT NULL,
    ratios TEXT,
    PRIMARY KEY (candidate_id, file_id)
);
-- worked out again by pmm pre (spec 2026-11-23-scene-links 5.1): pairs of files (file_a < file_b) whose scene is
-- alike, at the [scene] ask value or more. Scene likeness = dot product of the files' mean frame features
CREATE TABLE IF NOT EXISTS scene_pairs (
    run_id INTEGER NOT NULL REFERENCES pre_runs(id),
    file_a INTEGER NOT NULL,
    file_b INTEGER NOT NULL,
    sim REAL NOT NULL,
    PRIMARY KEY (file_a, file_b),
    CHECK (file_a < file_b)
);
CREATE INDEX IF NOT EXISTS idx_scene_pairs_b ON scene_pairs(file_b);

-- the sidebar's counts depend on these tables: any change to them bumps meta.nav_version, so the web app
-- (pmm.web.navcache) knows its remembered counts are stale, also after writes from another process (CLI, moves)
INSERT OR IGNORE INTO meta(key, value) VALUES ('nav_version', '0');
CREATE TRIGGER IF NOT EXISTS trg_nav_dup_groups_ins AFTER INSERT ON dup_groups BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_dup_groups_del AFTER DELETE ON dup_groups BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_dup_groups_upd AFTER UPDATE OF status ON dup_groups BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_dup_members_ins AFTER INSERT ON dup_members BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_dup_members_del AFTER DELETE ON dup_members BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_dup_members_upd AFTER UPDATE OF role ON dup_members BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_batches_ins AFTER INSERT ON batches BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_batches_del AFTER DELETE ON batches BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_batches_upd AFTER UPDATE OF state ON batches BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_move_ops_ins AFTER INSERT ON move_ops BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_move_ops_del AFTER DELETE ON move_ops BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_move_ops_upd AFTER UPDATE OF state ON move_ops BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_files_upd AFTER UPDATE OF present ON files WHEN OLD.present IS NOT NEW.present BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_people_runs_ins AFTER INSERT ON people_runs BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_people_runs_del AFTER DELETE ON people_runs BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_people_decisions_ins AFTER INSERT ON people_decisions BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_people_decisions_del AFTER DELETE ON people_decisions BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_people_decisions_upd AFTER UPDATE ON people_decisions BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_persons_ins AFTER INSERT ON persons BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_persons_del AFTER DELETE ON persons BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_persons_upd AFTER UPDATE OF merged_into ON persons BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_person_folders_ins AFTER INSERT ON person_folders BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_person_folders_del AFTER DELETE ON person_folders BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;
CREATE TRIGGER IF NOT EXISTS trg_nav_person_folders_upd AFTER UPDATE ON person_folders BEGIN UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key='nav_version'; END;

-- the owner had the tool remove a folder that moves emptied (spec 2026-11-23-empty-folders-design). run: the time of the
-- cleanup the owner started, removed_files: JSON list of the junk file names removed in it, restored_at: an undo
-- recreated it
CREATE TABLE IF NOT EXISTS cleaned_dirs (
    id INTEGER PRIMARY KEY,
    run TEXT NOT NULL,
    root TEXT NOT NULL,
    path TEXT NOT NULL,
    removed_files TEXT NOT NULL DEFAULT '[]',
    restored_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_cleaned_dirs_path ON cleaned_dirs(path);

-- the Pre lookup window (spec 2026-11-23-pre-lookup-design): per Pre file, the people of the person roots its faces are
-- nearest, best first (rank 0..2). person_root/person_dir: the person's key (Persons.person_of). Rebuilt in full by pmm lookup
CREATE TABLE IF NOT EXISTS lookup_runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    stats_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS lookup_files (
    file_id INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    person_root TEXT NOT NULL,
    person_dir TEXT NOT NULL,
    score REAL NOT NULL,
    q_face_id INTEGER,  -- the Pre face of the most alike pair (faces.id), NULL on rows made before version 18
    ref_face_id INTEGER,  -- the person-folder face of that pair
    PRIMARY KEY (file_id, rank)
);

-- the by-person page's plan (spec 2026-11-27-pre-by-person, 予定制 2026-11-29): Pre folders the owner put in the plan for
-- a person, moved together later from the plan page. One row per Pre folder (root, rel: the lookup folder key)
CREATE TABLE IF NOT EXISTS bp_plans (
    root TEXT NOT NULL,
    rel TEXT NOT NULL,
    person_root TEXT NOT NULL,
    person_dir TEXT NOT NULL,
    tier TEXT NOT NULL,
    mark TEXT NOT NULL,  -- by_person.folder_mark of the folder's files when it was put in the plan
    whole INTEGER NOT NULL DEFAULT 0,  -- 1: every file of the folder, 0: only the person's
    n INTEGER NOT NULL,  -- the files it would move when it was put in the plan
    added_at TEXT NOT NULL,
    PRIMARY KEY (root, rel)
);

-- the by-person page's skipped folders (見送る, 2026-11-29): left off the page while their files stay the same (mark)
CREATE TABLE IF NOT EXISTS bp_skips (
    root TEXT NOT NULL,
    rel TEXT NOT NULL,
    person_root TEXT NOT NULL,  -- the top candidate when it was skipped
    person_dir TEXT NOT NULL,
    mark TEXT NOT NULL,  -- by_person.folder_mark of the folder's files when it was skipped
    skipped_at TEXT NOT NULL,
    PRIMARY KEY (root, rel)
);

-- the lookup's accuracy (spec 2026-12-03-lookup-accuracy): one row per pmm lookup, kept
CREATE TABLE IF NOT EXISTS lookup_accuracy_runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    n_people INTEGER NOT NULL,  -- reference people with a face (folders joined by the 1b decisions)
    n_folders INTEGER NOT NULL,
    n_files INTEGER NOT NULL,  -- reference files with a usable face, each looked up with its own faces left out
    n_right INTEGER NOT NULL,
    n_wrong INTEGER NOT NULL,
    n_none INTEGER NOT NULL,
    mid REAL NOT NULL,  -- the [lookup] mid it was judged with
    seconds REAL NOT NULL
);
-- the latest run's "a photo of folder A came out as folder B's person" (one-face files only), replaced each run
CREATE TABLE IF NOT EXISTS lookup_accuracy_pairs (
    a_root TEXT NOT NULL,
    a_dir TEXT NOT NULL,
    b_root TEXT NOT NULL,
    b_dir TEXT NOT NULL,
    n INTEGER NOT NULL,
    a_files INTEGER NOT NULL,  -- one-face files of folder A
    best_score REAL NOT NULL,
    PRIMARY KEY (a_root, a_dir, b_root, b_dir)
);

-- v23: the columns the pages filter by
CREATE INDEX IF NOT EXISTS idx_pre_candidates_run ON pre_candidates(run_id);
CREATE INDEX IF NOT EXISTS idx_pre_main_candidates_run ON pre_main_candidates(run_id);
CREATE INDEX IF NOT EXISTS idx_created_dirs_batch ON created_dirs(batch_id);
CREATE INDEX IF NOT EXISTS idx_people_decisions_file ON people_decisions(file_id, kind);

-- what a move to a person left in its Pre folder, skipped (見送る, spec 2026-12-06-pre-leftovers): off the page while
-- the folder's files stay the same (mark)
CREATE TABLE IF NOT EXISTS leftover_skips (
    root TEXT NOT NULL,
    rel TEXT NOT NULL,  -- the LookupIndex folder key (lower-cased)
    mark TEXT NOT NULL,  -- by_person.folder_mark of the folder's own files when it was skipped
    skipped_at TEXT NOT NULL,
    PRIMARY KEY (root, rel)
);
