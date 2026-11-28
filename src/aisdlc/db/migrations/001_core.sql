-- Core tables, rules and grants. See specs/001-control-plane/data-model.md.
-- The schema and the roles are created by aisdlc.db.init before this file runs.

-- Run ------------------------------------------------------------------------------------
CREATE TABLE aisdlc.run (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tracker_item_id text        NOT NULL,
    repository      text        NOT NULL,
    kind            text        NOT NULL CHECK (kind IN ('normal', 'evaluation')),
    priority        text        NOT NULL CHECK (priority IN ('p0', 'normal')),
    state           text        NOT NULL CHECK (state IN (
        'received', 'clarifying', 'triaging', 'planning', 'awaiting_plan_approval',
        'test_authoring', 'coding', 'verifying', 'push_check', 'awaiting_change_approval',
        'merged', 'releasing', 'released', 'rolled_back', 'shadow_complete', 'parked',
        'stopped')),
    parked_from     text        CHECK (parked_from IN (
        'received', 'clarifying', 'triaging', 'planning', 'awaiting_plan_approval',
        'test_authoring', 'coding', 'verifying', 'push_check', 'awaiting_change_approval',
        'merged', 'releasing')),
    reason          text        CHECK (reason <> ''),
    is_final        boolean     NOT NULL,
    release_enabled boolean     NOT NULL DEFAULT false,
    retry_of        bigint      REFERENCES aisdlc.run (id),
    risk_tier       text        CONSTRAINT risk_tier_empty_until_003 CHECK (risk_tier IS NULL),
    attempts        integer     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    step_seq        integer     NOT NULL DEFAULT 0 CHECK (step_seq >= 0),
    format_version  integer     NOT NULL CHECK (format_version > 0),
    script          text        NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT reason_required CHECK (state NOT IN ('parked', 'stopped') OR reason IS NOT NULL),
    CONSTRAINT parked_from_only_when_parked CHECK ((state = 'parked') = (parked_from IS NOT NULL)),
    CONSTRAINT is_final_matches_state CHECK (is_final = (
        state IN ('released', 'rolled_back', 'shadow_complete', 'stopped')
        OR (state = 'merged' AND NOT release_enabled)))
);
-- One run from triggers per item, and one unfinished run per item (FR-001).
CREATE UNIQUE INDEX run_one_from_triggers ON aisdlc.run (tracker_item_id) WHERE retry_of IS NULL;
CREATE UNIQUE INDEX run_one_unfinished ON aisdlc.run (tracker_item_id) WHERE NOT is_final;

CREATE FUNCTION aisdlc.guard_retry_of() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_user <> 'aisdlc_owner' AND (
        (TG_OP = 'INSERT' AND NEW.retry_of IS NOT NULL)
        OR (TG_OP = 'UPDATE' AND NEW.retry_of IS DISTINCT FROM OLD.retry_of)) THEN
        RAISE EXCEPTION 'only the owner may set run.retry_of';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER run_retry_of BEFORE INSERT OR UPDATE ON aisdlc.run
    FOR EACH ROW EXECUTE FUNCTION aisdlc.guard_retry_of();

-- Job ------------------------------------------------------------------------------------
CREATE SEQUENCE aisdlc.claim_token_seq;

CREATE TABLE aisdlc.job (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id           bigint      NOT NULL REFERENCES aisdlc.run (id),
    class            smallint    NOT NULL CHECK (class IN (0, 1, 2)),
    status           text        NOT NULL DEFAULT 'queued'
                                 CHECK (status IN ('queued', 'claimed', 'done')),
    enqueued_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    claim_token      bigint,
    claimed_by       text,
    lease_expires_at timestamptz,
    CONSTRAINT claimed_has_lease CHECK (
        status <> 'claimed' OR (claim_token IS NOT NULL AND lease_expires_at IS NOT NULL))
);
CREATE UNIQUE INDEX job_one_open_per_run ON aisdlc.job (run_id) WHERE status <> 'done';
CREATE INDEX job_claim_order ON aisdlc.job (class, enqueued_at) WHERE status <> 'done';

-- Blockers -------------------------------------------------------------------------------
CREATE TABLE aisdlc.run_blocker (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id     bigint      NOT NULL REFERENCES aisdlc.run (id),
    kind       text        NOT NULL CHECK (kind IN (
        'approval_timeout', 'set_aside_action', 'rate_limit', 'format_version', 'step',
        'step_failure')),
    ref        text        NOT NULL DEFAULT '',
    reason     text        NOT NULL CHECK (reason <> ''),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    cleared_at timestamptz
);
CREATE UNIQUE INDEX run_blocker_one_open ON aisdlc.run_blocker (run_id, kind, ref)
    WHERE cleared_at IS NULL;

-- A run that is not final is parked exactly when it has an open blocker. Checked at
-- commit, so both sides can be changed in one transaction.
CREATE FUNCTION aisdlc.check_parked_blockers() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    target bigint;
    r      aisdlc.run%ROWTYPE;
    open   boolean;
BEGIN
    IF TG_TABLE_NAME = 'run' THEN target := NEW.id; ELSE target := NEW.run_id; END IF;
    SELECT * INTO r FROM aisdlc.run WHERE id = target;
    IF NOT FOUND OR r.is_final THEN RETURN NULL; END IF;
    SELECT EXISTS (SELECT 1 FROM aisdlc.run_blocker
                   WHERE run_id = target AND cleared_at IS NULL) INTO open;
    IF (r.state = 'parked') <> open THEN
        RAISE EXCEPTION 'run % must be parked exactly when it has an open blocker', target;
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER run_parked_rule AFTER INSERT OR UPDATE ON aisdlc.run
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION aisdlc.check_parked_blockers();
CREATE CONSTRAINT TRIGGER blocker_parked_rule AFTER INSERT OR UPDATE ON aisdlc.run_blocker
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION aisdlc.check_parked_blockers();

-- Step attempts and results --------------------------------------------------------------
CREATE TABLE aisdlc.step_attempt (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint      NOT NULL REFERENCES aisdlc.run (id),
    step_seq    integer     NOT NULL CHECK (step_seq >= 0),
    claim_token bigint      NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at    timestamptz,
    outcome     text        CHECK (outcome IN ('succeeded', 'failed', 'abandoned')),
    reason      text,
    reset_at    timestamptz
);
CREATE INDEX step_attempt_by_step ON aisdlc.step_attempt (run_id, step_seq);

CREATE FUNCTION aisdlc.guard_attempt_reset() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_user <> 'aisdlc_owner' AND (
        (TG_OP = 'INSERT' AND NEW.reset_at IS NOT NULL)
        OR (TG_OP = 'UPDATE' AND NEW.reset_at IS DISTINCT FROM OLD.reset_at)) THEN
        RAISE EXCEPTION 'only the owner may reset step attempts';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER step_attempt_reset BEFORE INSERT OR UPDATE ON aisdlc.step_attempt
    FOR EACH ROW EXECUTE FUNCTION aisdlc.guard_attempt_reset();

CREATE TABLE aisdlc.step_result (
    run_id       bigint      NOT NULL REFERENCES aisdlc.run (id),
    step_seq     integer     NOT NULL CHECK (step_seq >= 0),
    node         text        NOT NULL,
    output       jsonb,
    claim_token  bigint      NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, step_seq)
);

-- Intended actions -----------------------------------------------------------------------
CREATE TABLE aisdlc.intended_action (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id           bigint      NOT NULL REFERENCES aisdlc.run (id),
    work_item_id     text        NOT NULL,
    step             text        NOT NULL,
    fingerprint      text        NOT NULL,
    kind             text        NOT NULL,
    target           text        NOT NULL,
    content          jsonb       NOT NULL,
    status           text        NOT NULL DEFAULT 'pending'
                                 CHECK (status IN ('pending', 'delivered', 'set_aside',
                                                   'cancelled')),
    failures         integer     NOT NULL DEFAULT 0 CHECK (failures >= 0),
    next_attempt_at  timestamptz,
    claim_token      bigint,
    lease_expires_at timestamptz,
    external_ref     text,
    last_error       text,
    CONSTRAINT action_key UNIQUE (run_id, work_item_id, step, fingerprint)
);

CREATE FUNCTION aisdlc.guard_action_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status AND (OLD.status, NEW.status) NOT IN (
        ('pending', 'delivered'), ('pending', 'set_aside'), ('pending', 'cancelled'),
        ('set_aside', 'cancelled'), ('set_aside', 'pending')) THEN
        RAISE EXCEPTION 'intended_action cannot move from % to %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER intended_action_status BEFORE UPDATE ON aisdlc.intended_action
    FOR EACH ROW EXECUTE FUNCTION aisdlc.guard_action_status();

-- Approvals ------------------------------------------------------------------------------
CREATE TABLE aisdlc.approval (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       bigint      NOT NULL REFERENCES aisdlc.run (id),
    gate         text        NOT NULL CHECK (gate IN ('plan', 'change')),
    fingerprint  text        NOT NULL CHECK (fingerprint <> ''),
    status       text        NOT NULL DEFAULT 'waiting'
                             CHECK (status IN ('waiting', 'approved', 'rejected', 'void')),
    approver     text,
    decided_at   timestamptz,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reminded_at  timestamptz,
    timed_out_at timestamptz,
    CONSTRAINT decision_names_a_human_and_time CHECK (
        status NOT IN ('approved', 'rejected')
        OR (approver IS NOT NULL AND approver <> '' AND decided_at IS NOT NULL)),
    CONSTRAINT waiting_is_undecided CHECK (
        status <> 'waiting' OR (approver IS NULL AND decided_at IS NULL))
);
CREATE UNIQUE INDEX approval_one_waiting ON aisdlc.approval (run_id, gate)
    WHERE status = 'waiting';

CREATE FUNCTION aisdlc.guard_approval() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IN ('approved', 'rejected') AND current_user <> 'aisdlc_owner'
       AND (TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status) THEN
        RAISE EXCEPTION 'only the owner may decide an approval';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF (NEW.run_id, NEW.gate, NEW.fingerprint, NEW.requested_at)
           IS DISTINCT FROM (OLD.run_id, OLD.gate, OLD.fingerprint, OLD.requested_at) THEN
            RAISE EXCEPTION 'what was asked for cannot change';
        END IF;
        IF OLD.status = 'void' AND NEW.status <> 'void' THEN
            RAISE EXCEPTION 'a void approval stays void';
        END IF;
        IF OLD.status IN ('approved', 'rejected') AND (
            NEW.status NOT IN (OLD.status, 'void')
            OR (NEW.approver, NEW.decided_at) IS DISTINCT FROM (OLD.approver, OLD.decided_at))
        THEN
            RAISE EXCEPTION 'a decision cannot be rewritten, only voided';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approval_rules BEFORE INSERT OR UPDATE ON aisdlc.approval
    FOR EACH ROW EXECUTE FUNCTION aisdlc.guard_approval();

-- Notices --------------------------------------------------------------------------------
CREATE TABLE aisdlc.notice (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          bigint      REFERENCES aisdlc.run (id),
    cause_key       text        NOT NULL UNIQUE,
    message         text        NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    acknowledged_at timestamptz,
    comment_status  text        NOT NULL DEFAULT 'pending'
                                CHECK (comment_status IN ('pending', 'delivered', 'failed'))
);

-- Audit log ------------------------------------------------------------------------------
-- `seq` is assigned under the audit lock, not by a sequence, so it has no gaps.
-- No foreign key to run: the log stands on its own.
CREATE TABLE aisdlc.audit_entry (
    seq                bigint      PRIMARY KEY CHECK (seq > 0),
    at                 timestamptz NOT NULL,
    role               text        NOT NULL CHECK (role <> ''),
    event              text        NOT NULL,
    run_id             bigint,
    input_fingerprints jsonb       NOT NULL,
    detail             jsonb       NOT NULL,
    prev_hash          text        NOT NULL,
    hash               text        NOT NULL UNIQUE
);

CREATE FUNCTION aisdlc.refuse_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit entries cannot be changed or removed';
END $$;
CREATE TRIGGER audit_insert_only BEFORE UPDATE OR DELETE ON aisdlc.audit_entry
    FOR EACH ROW EXECUTE FUNCTION aisdlc.refuse_audit_change();

-- Kill switch ----------------------------------------------------------------------------
CREATE TABLE aisdlc.kill_switch (
    id                 boolean     PRIMARY KEY DEFAULT true CHECK (id),
    active             boolean     NOT NULL DEFAULT false,
    changed_by         text,
    changed_at         timestamptz,
    activation_audited boolean     NOT NULL DEFAULT true
);
INSERT INTO aisdlc.kill_switch (id) VALUES (true);

-- Grants. No role may delete; only the admin owns anything. -------------------------------
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA aisdlc TO aisdlc_owner, aisdlc_host;
GRANT SELECT ON aisdlc.run, aisdlc.job, aisdlc.run_blocker, aisdlc.step_attempt,
    aisdlc.step_result, aisdlc.intended_action, aisdlc.approval, aisdlc.notice,
    aisdlc.audit_entry, aisdlc.kill_switch TO aisdlc_owner, aisdlc_host;
GRANT INSERT ON aisdlc.run, aisdlc.job, aisdlc.run_blocker, aisdlc.step_attempt,
    aisdlc.step_result, aisdlc.intended_action, aisdlc.approval, aisdlc.notice,
    aisdlc.audit_entry TO aisdlc_owner, aisdlc_host;
GRANT UPDATE ON aisdlc.run, aisdlc.job, aisdlc.run_blocker, aisdlc.step_attempt,
    aisdlc.intended_action, aisdlc.approval, aisdlc.notice TO aisdlc_owner, aisdlc_host;
GRANT UPDATE ON aisdlc.kill_switch TO aisdlc_owner;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA aisdlc TO aisdlc_owner, aisdlc_host;
