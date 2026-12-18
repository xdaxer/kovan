BEGIN IMMEDIATE;
CREATE TABLE streams (
    s TEXT NOT NULL PRIMARY KEY, local_kid TEXT NOT NULL, peer_kid TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('server','client')),
    tx_next INTEGER NOT NULL CHECK(tx_next >= 1), rx_next INTEGER NOT NULL CHECK(rx_next >= 1),
    state TEXT NOT NULL CHECK(state IN ('active','frozen','retired')),
    reason TEXT, created INTEGER NOT NULL, UNIQUE(local_kid,peer_kid)
);
CREATE UNIQUE INDEX active_stream ON streams(state) WHERE state='active';

CREATE TABLE items (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL,
    dir TEXT NOT NULL CHECK(dir IN ('in','out')),
    type TEXT NOT NULL CHECK(type IN ('msg','relay.msg','tool.call','file.offer')),
    state TEXT NOT NULL CHECK(state IN (
        'draft','cancelled','approved','signed','queued','sent','acked','rejected',
        'accepted','completed','received','pending_owner','ready','running','result_queued',
        'closed','staged','offered','transferring','verifying','complete','failed','purged')),
    thread TEXT, created INTEGER NOT NULL, read_at INTEGER,
    auto_turns INTEGER NOT NULL DEFAULT 0 CHECK(auto_turns >= 0),
    origin TEXT NOT NULL CHECK(origin IN ('human','auto','peer','system')), UNIQUE(s,id)
);
CREATE INDEX items_read ON items(s,dir,read_at,n);
CREATE INDEX items_thread ON items(s,thread,n);

CREATE TABLE drafts (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL,
    intent BLOB NOT NULL, digest TEXT NOT NULL, author INTEGER NOT NULL,
    approver INTEGER, approved INTEGER, policy_rev TEXT NOT NULL,
    PRIMARY KEY(s,id), FOREIGN KEY(s,id) REFERENCES items(s,id) ON DELETE RESTRICT
);

CREATE TABLE outbox (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT,
    seq INTEGER NOT NULL CHECK(seq >= 1), id TEXT NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('msg','relay.msg','tool.list','tool.call','tool.result',
                                      'file.offer','file.chunk','file.done')),
    body BLOB, sig BLOB NOT NULL, digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','sent','acked','rejected')),
    tries INTEGER NOT NULL CHECK(tries >= 0), last_try INTEGER, receipt BLOB, parent TEXT,
    PRIMARY KEY(s,seq), UNIQUE(s,id),
    CHECK((receipt IS NULL) = (state IN ('queued','sent'))),
    CHECK(body IS NOT NULL OR (type='file.chunk' AND receipt IS NOT NULL))
);
CREATE INDEX outbox_state ON outbox(s,state,seq);

CREATE TABLE inbox (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT,
    seq INTEGER NOT NULL CHECK(seq >= 1), id TEXT NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('msg','relay.msg','tool.list','tool.call','tool.result',
                                      'file.offer','file.chunk','file.done')),
    digest TEXT NOT NULL, body BLOB, sig BLOB NOT NULL, receipt BLOB NOT NULL,
    received INTEGER NOT NULL, outcome TEXT NOT NULL CHECK(outcome IN ('accepted','rejected')),
    PRIMARY KEY(s,seq), UNIQUE(s,id), CHECK((body IS NULL) = (type='file.chunk' OR outcome='rejected'))
);
CREATE INDEX inbox_type ON inbox(s,type,seq);

CREATE TABLE threads (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL,
    subject TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(s,id)
);
CREATE TABLE messages (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL,
    thread TEXT NOT NULL, reply_to TEXT, text TEXT NOT NULL, PRIMARY KEY(s,id),
    FOREIGN KEY(s,id) REFERENCES items(s,id) ON DELETE RESTRICT,
    FOREIGN KEY(s,thread) REFERENCES threads(s,id) ON DELETE RESTRICT,
    FOREIGN KEY(s,reply_to) REFERENCES messages(s,id) ON DELETE RESTRICT
);
CREATE TABLE catalogs (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT,
    dir TEXT NOT NULL CHECK(dir IN ('in','out')), rev TEXT NOT NULL,
    tools BLOB NOT NULL, changed INTEGER NOT NULL, PRIMARY KEY(s,dir)
);
CREATE TABLE calls (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL,
    name TEXT NOT NULL, rev TEXT NOT NULL, args BLOB NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('draft','cancelled','queued','accepted','completed',
        'rejected','received','pending_owner','ready','running','result_queued','closed')),
    plan_digest TEXT, decision_uid INTEGER, result_id TEXT, result BLOB, started INTEGER,
    PRIMARY KEY(s,id), UNIQUE(s,result_id),
    FOREIGN KEY(s,id) REFERENCES items(s,id) ON DELETE RESTRICT
);
CREATE INDEX calls_state ON calls(s,state);
CREATE TABLE files (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL, mime TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('file','code')),
    size INTEGER NOT NULL CHECK(size >= 0),
    chunk INTEGER NOT NULL CHECK(chunk IN (65536,131072,262144,524288,1048576)),
    sha256 TEXT NOT NULL, next INTEGER NOT NULL CHECK(next BETWEEN 0 AND size),
    state TEXT NOT NULL CHECK(state IN ('staged','offered','transferring','verifying','complete','failed','purged')),
    step_id TEXT, updated INTEGER NOT NULL, PRIMARY KEY(s,id), UNIQUE(s,step_id),
    FOREIGN KEY(s,id) REFERENCES items(s,id) ON DELETE RESTRICT
);
CREATE INDEX files_state ON files(s,state);

CREATE TABLE auto_jobs (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, trigger_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','done','skipped','failed')),
    lease TEXT, uid INTEGER, started INTEGER, policy_rev TEXT NOT NULL, catalog_rev TEXT,
    action_id TEXT, reason TEXT, created INTEGER NOT NULL,
    job_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('auto','talimat')),
    source TEXT, instruction TEXT, owner_uid INTEGER,
    PRIMARY KEY(s,job_id),
    CHECK((kind='auto' AND job_id=trigger_id AND source IS NULL
           AND instruction IS NULL AND owner_uid IS NULL) OR
          (kind='talimat' AND source IS 'telegram' AND instruction IS NOT NULL AND owner_uid IS NOT NULL)),
    UNIQUE(s,action_id), FOREIGN KEY(s,trigger_id) REFERENCES items(s,id) ON DELETE RESTRICT
);
CREATE INDEX jobs_state ON auto_jobs(s,state,created);
CREATE INDEX jobs_trigger ON auto_jobs(s,trigger_id,lease);
CREATE UNIQUE INDEX running_job ON auto_jobs(state) WHERE state='running';
CREATE TABLE auto_days (
    day TEXT NOT NULL PRIMARY KEY, used INTEGER NOT NULL CHECK(used >= 0),
    warned INTEGER NOT NULL CHECK(warned IN (0,1))
);
CREATE TABLE auto_debits (
    action_id TEXT NOT NULL PRIMARY KEY, day TEXT NOT NULL REFERENCES auto_days(day) ON DELETE RESTRICT,
    kind TEXT NOT NULL CHECK(kind IN ('send_msg','send_call','send_file','run_call',
                                      'msg','tool.call','file.offer','tool.result')),
    created INTEGER NOT NULL
);
CREATE TABLE events (
    n INTEGER PRIMARY KEY AUTOINCREMENT, s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT,
    kind TEXT NOT NULL CHECK(kind IN ('message','call','result','file','approval','delivery',
                                      'policy','limit','job','fault')),
    item_id TEXT, created INTEGER NOT NULL
);
CREATE INDEX events_cursor ON events(s,n);
CREATE TABLE notices (
    key TEXT NOT NULL PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('message','call','result','file','approval','limit','thread_limit',
                                      'thread_budget','thread_done')),
    item_n INTEGER REFERENCES items(n) ON DELETE RESTRICT, day TEXT,
    state TEXT NOT NULL CHECK(state IN ('pending','sent','failed')),
    tries INTEGER NOT NULL CHECK(tries >= 0), retry_at INTEGER NOT NULL,
    reason TEXT CHECK(reason IN ('tur','butce','sure','olcum')),
    open_count INTEGER CHECK(open_count >= 0),
    CHECK((kind='thread_done') = (reason IS NOT NULL AND open_count IS NOT NULL))
);
CREATE INDEX notices_retry ON notices(state,retry_at);
CREATE TABLE thread_tokens (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, thread TEXT NOT NULL,
    used INTEGER NOT NULL CHECK(used >= 0), owner_used INTEGER NOT NULL CHECK(owner_used >= 0),
    jobs INTEGER NOT NULL CHECK(jobs >= 0), warned INTEGER NOT NULL CHECK(warned IN (0,1)),
    updated INTEGER NOT NULL, PRIMARY KEY(s,thread),
    FOREIGN KEY(s,thread) REFERENCES threads(s,id) ON DELETE RESTRICT
);
CREATE TABLE auto_halts (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, job_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN ('olcum')), created INTEGER NOT NULL,
    cleared INTEGER, cleared_by INTEGER, PRIMARY KEY(s,job_id),
    CHECK((cleared IS NULL) = (cleared_by IS NULL))
);
CREATE TABLE decisions (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open','accepted','rejected','deferred')),
    uid INTEGER NOT NULL, updated INTEGER NOT NULL, PRIMARY KEY(s,id),
    FOREIGN KEY(s,id) REFERENCES messages(s,id) ON DELETE RESTRICT
);
CREATE TABLE audit (
    n INTEGER PRIMARY KEY AUTOINCREMENT, s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT,
    item_id TEXT, uid INTEGER, action TEXT NOT NULL, digest TEXT, time INTEGER NOT NULL, code TEXT NOT NULL
);
CREATE INDEX audit_time ON audit(s,time);
CREATE TABLE meta (
    key TEXT NOT NULL PRIMARY KEY CHECK(key IN ('last_utc_day','last_wall_ms','policy_rev','migration')),
    value TEXT NOT NULL
);
PRAGMA user_version=1;
COMMIT;
