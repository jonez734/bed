-- Atomic, authenticated message mutation batches for the shared inbox.
--
-- The client stages changes locally and sends one message_commit request on
-- Save. This SECURITY DEFINER function derives the acting member from the
-- hashed Bed token, validates every operation, and applies the complete batch
-- in the caller's transaction. Any exception rolls back every operation and
-- the idempotency row. The service roles receive EXECUTE only; neither bed nor
-- the production bed_zoid6 login receives message-table grants.

CREATE TABLE IF NOT EXISTS engine.__bed_message_commit (
    actor citext NOT NULL,
    batch_id text NOT NULL,
    result jsonb,
    operations jsonb,
    committed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (actor, batch_id)
);
ALTER TABLE engine.__bed_message_commit
    ADD COLUMN IF NOT EXISTS operations jsonb;

CREATE TABLE IF NOT EXISTS engine.__bed_message_commit_outbox (
    actor citext NOT NULL,
    batch_id text NOT NULL,
    op_index integer NOT NULL,
    handler_name text NOT NULL,
    payload jsonb NOT NULL,
    claim_token text,
    attempts integer NOT NULL DEFAULT 0,
    last_error text,
    completed_at timestamptz,
    PRIMARY KEY (actor, batch_id, op_index)
);
ALTER TABLE engine.__bed_message_commit_outbox
    ADD COLUMN IF NOT EXISTS claim_token text;

-- Earlier development installs used a persisted lease claim. The current
-- implementation holds a row claim only inside the handler transaction, so a
-- committed non-NULL token is stale and must be released during install.
UPDATE engine.__bed_message_commit_outbox
   SET claim_token = NULL
 WHERE completed_at IS NULL AND claim_token IS NOT NULL;

CREATE OR REPLACE FUNCTION engine.bed_message_commit(
    p_token_hash bytea,
    p_batch_id text,
    p_operations jsonb,
    p_reply_max_length integer DEFAULT 1024
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = engine, public, pg_temp
AS $$
DECLARE
    v_actor citext;
    v_sysop boolean;
    v_inserted integer;
    v_cached jsonb;
    v_cached_operations jsonb;
    v_operation jsonb;
    v_index integer;
    v_op text;
    v_id bigint;
    v_target citext;
    v_sender citext;
    v_recipients citext[];
    v_content text;
    v_channel text;
    v_urgency text;
    v_type text;
    v_limit integer;
    v_description text;
    v_approval boolean;
    v_parent_channel text;
    v_required boolean;
    v_once boolean;
    v_options jsonb;
    v_handler text;
    v_free_text boolean;
    v_expires timestamptz;
    v_reply text;
    v_word text;
    v_choice text;
    v_reason text;
    v_match_count integer;
    v_reply_id bigint;
    v_once_key text;
    v_results jsonb := '[]'::jsonb;
BEGIN
    IF p_batch_id IS NULL OR btrim(p_batch_id) = '' OR length(p_batch_id) > 128 THEN
        RAISE EXCEPTION 'message_commit: invalid batch_id';
    END IF;
    IF jsonb_typeof(p_operations) IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_operations) < 1
       OR jsonb_array_length(p_operations) > 100 THEN
        RAISE EXCEPTION 'message_commit: operations must be an array of 1..100 items';
    END IF;
    IF p_reply_max_length IS NULL OR p_reply_max_length < 1 OR p_reply_max_length > 100000 THEN
        RAISE EXCEPTION 'message_commit: invalid reply length limit';
    END IF;

    SELECT t.moniker INTO v_actor
      FROM engine.__bed_token t
     WHERE t.token_hash = p_token_hash AND t.expires_at > now();
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'message_commit: no live session for this token';
    END IF;
    v_sysop := engine.bed_is_sysop(v_actor) IS TRUE;

    INSERT INTO engine.__bed_message_commit (actor, batch_id, result, operations)
    VALUES (v_actor, p_batch_id, NULL, p_operations)
    ON CONFLICT (actor, batch_id) DO NOTHING;
    GET DIAGNOSTICS v_inserted = ROW_COUNT;
    IF v_inserted = 0 THEN
        SELECT c.result, c.operations INTO v_cached, v_cached_operations
          FROM engine.__bed_message_commit c
         WHERE c.actor = v_actor AND c.batch_id = p_batch_id;
        IF v_cached IS NULL THEN
            RAISE EXCEPTION 'message_commit: idempotency record is incomplete';
        END IF;
        IF v_cached_operations IS DISTINCT FROM p_operations THEN
            RAISE EXCEPTION 'message_commit: idempotency_key_reused';
        END IF;
        RETURN v_cached || jsonb_build_object('replayed', true);
    END IF;

    FOR v_operation, v_index IN
        SELECT item.value, item.ordinality::integer
          FROM jsonb_array_elements(p_operations) WITH ORDINALITY AS item(value, ordinality)
    LOOP
        IF jsonb_typeof(v_operation) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'message_commit: operation % must be an object', v_index;
        END IF;
        v_op := v_operation->>'op';

        IF v_op = 'send' THEN
            v_content := btrim(COALESCE(v_operation->>'content', ''));
            v_channel := COALESCE(NULLIF(btrim(v_operation->>'channel'), ''), 'member:direct');
            v_urgency := upper(COALESCE(NULLIF(v_operation->>'urgency', ''), 'ROUTINE'));
            v_sender := NULLIF(btrim(v_operation->>'sender'), '')::citext;
            SELECT COALESCE(array_agg(value::citext), '{}') INTO v_recipients
              FROM jsonb_array_elements_text(COALESCE(v_operation->'recipients', '[]'::jsonb));
            IF v_content = '' OR cardinality(v_recipients) = 0 THEN
                RAISE EXCEPTION 'message_commit: send requires content and recipients';
            END IF;
            SELECT engine.bed_message_send(
                p_token_hash, v_channel, v_content, v_urgency, v_recipients, v_sender
            ) INTO v_id;
            v_results := v_results || jsonb_build_array(
                jsonb_build_object('op', v_op, 'ok', true, 'message_id', v_id)
            );

        ELSIF v_op = 'reply' THEN
            v_id := NULLIF(v_operation->>'message_id', '')::bigint;
            v_reply := btrim(COALESCE(v_operation->>'text', ''));
            IF v_id IS NULL OR jsonb_typeof(v_operation->'text') IS DISTINCT FROM 'string' THEN
                RAISE EXCEPTION 'message_commit: reply requires message_id and text';
            END IF;
            IF length(v_reply) > p_reply_max_length THEN
                RAISE EXCEPTION 'message_commit: reply_too_long';
            END IF;

            SELECT m.channel, m.reply_required, m.reply_once, COALESCE(m.reply_options, '[]'::jsonb),
                   m.reply_handler, COALESCE(m.reply_free_text, true), m.reply_expires
              INTO v_parent_channel, v_required, v_once, v_options, v_handler, v_free_text, v_expires
              FROM engine.__message m
             WHERE m.id = v_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'message_commit: no_such_message';
            END IF;
            IF NOT v_required THEN
                RAISE EXCEPTION 'message_commit: no_reply_expected';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM engine.__message_recipient r
                 WHERE r.message_id = v_id AND r.recipient_moniker = v_actor
            ) THEN
                RAISE EXCEPTION 'message_commit: not_recipient';
            END IF;
            IF v_expires IS NOT NULL AND now() > v_expires THEN
                RAISE EXCEPTION 'message_commit: expired';
            END IF;

            v_word := lower((regexp_match(v_reply, '^[A-Za-z0-9]+'))[1]);
            v_choice := NULL;
            v_reason := 'no_match';
            IF COALESCE(v_word, '') <> '' THEN
                SELECT candidate.key INTO v_choice
                  FROM (
                      SELECT option.value->>'key' AS key,
                             lower(option.value->>'key') AS token
                        FROM jsonb_array_elements(v_options) AS option(value)
                      UNION ALL
                      SELECT option.value->>'key', lower(alias.value)
                        FROM jsonb_array_elements(v_options) AS option(value)
                        CROSS JOIN LATERAL jsonb_array_elements_text(
                            COALESCE(option.value->'aliases', '[]'::jsonb)
                        ) AS alias(value)
                  ) AS candidate
                 WHERE candidate.token = v_word
                 LIMIT 1;
                IF v_choice IS NOT NULL THEN
                    v_reason := 'matched';
                ELSE
                    SELECT count(DISTINCT candidate.key)::integer, min(candidate.key)
                      INTO v_match_count, v_choice
                      FROM (
                          SELECT option.value->>'key' AS key,
                                 lower(option.value->>'key') AS token
                            FROM jsonb_array_elements(v_options) AS option(value)
                          UNION ALL
                          SELECT option.value->>'key', lower(alias.value)
                            FROM jsonb_array_elements(v_options) AS option(value)
                            CROSS JOIN LATERAL jsonb_array_elements_text(
                                COALESCE(option.value->'aliases', '[]'::jsonb)
                            ) AS alias(value)
                      ) AS candidate
                     WHERE candidate.token LIKE v_word || '%';
                    IF v_match_count = 1 THEN
                        v_reason := 'matched';
                    ELSIF v_match_count > 1 THEN
                        v_choice := NULL;
                        v_reason := 'ambiguous';
                    ELSE
                        v_choice := NULL;
                    END IF;
                END IF;
            END IF;
            IF v_choice IS NULL AND NOT v_free_text THEN
                RAISE EXCEPTION 'message_commit: invalid_choice';
            END IF;
            v_once_key := CASE WHEN v_once THEN v_id::text || ':' || v_actor::text ELSE NULL END;
            IF v_once_key IS NOT NULL AND EXISTS (
                SELECT 1 FROM engine.__message m WHERE m.reply_once_key = v_once_key
            ) THEN
                RAISE EXCEPTION 'message_commit: already_replied';
            END IF;

            INSERT INTO engine.__message
                (channel, sender_moniker, content, source, parentmessageid, data, reply_once_key)
            VALUES
                (v_parent_channel, v_actor, v_reply, 'member', v_id,
                 jsonb_build_object('choice', v_choice, 'reason', v_reason), v_once_key)
            RETURNING id INTO v_reply_id;
            IF v_handler IS NOT NULL AND btrim(v_handler) <> '' THEN
                INSERT INTO engine.__bed_message_commit_outbox
                    (actor, batch_id, op_index, handler_name, payload)
                VALUES (
                    v_actor, p_batch_id, v_index, v_handler,
                    jsonb_build_object(
                        'parent_message_id', v_id,
                        'reply_message_id', v_reply_id,
                        'replier', v_actor,
                        'choice', v_choice,
                        'body', v_reply,
                        'reason', v_reason
                    )
                );
            END IF;
            v_results := v_results || jsonb_build_array(
                jsonb_build_object('op', v_op, 'ok', true, 'message_id', v_reply_id,
                                   'choice', v_choice, 'reason', v_reason)
            );

        ELSIF v_op IN ('mark_read', 'mark_delivered') THEN
            v_id := NULLIF(v_operation->>'message_id', '')::bigint;
            v_target := COALESCE(NULLIF(btrim(v_operation->>'moniker'), ''), v_actor::text)::citext;
            IF v_id IS NULL THEN
                RAISE EXCEPTION 'message_commit: % requires message_id', v_op;
            END IF;
            IF NOT v_sysop AND v_target IS DISTINCT FROM v_actor THEN
                RAISE EXCEPTION 'message_commit: forbidden';
            END IF;
            IF v_op = 'mark_read' THEN
                UPDATE engine.__message_recipient
                   SET status = 'read', dateread = now()
                 WHERE message_id = v_id AND recipient_moniker = v_target;
            ELSE
                UPDATE engine.__message_recipient
                   SET status = 'delivered', datedelivered = COALESCE(datedelivered, now())
                 WHERE message_id = v_id AND recipient_moniker = v_target AND status = 'pending';
                IF NOT FOUND AND NOT EXISTS (
                    SELECT 1 FROM engine.__message_recipient r
                     WHERE r.message_id = v_id AND r.recipient_moniker = v_target
                ) THEN
                    RAISE EXCEPTION 'message_commit: not_recipient';
                END IF;
            END IF;
            IF v_op = 'mark_read' AND NOT FOUND THEN
                RAISE EXCEPTION 'message_commit: not_recipient';
            END IF;
            v_results := v_results || jsonb_build_array(
                jsonb_build_object('op', v_op, 'ok', true, 'message_id', v_id,
                                   'moniker', v_target)
            );

        ELSIF v_op = 'expunge' THEN
            v_id := NULLIF(v_operation->>'message_id', '')::bigint;
            SELECT m.sender_moniker INTO v_sender
              FROM engine.__message m WHERE m.id = v_id FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'message_commit: no_such_message';
            END IF;
            IF NOT v_sysop AND v_sender IS DISTINCT FROM v_actor THEN
                RAISE EXCEPTION 'message_commit: forbidden';
            END IF;
            DELETE FROM engine.__message WHERE id = v_id;
            v_results := v_results || jsonb_build_array(
                jsonb_build_object('op', v_op, 'ok', true, 'message_id', v_id)
            );

        ELSIF v_op = 'register_type' THEN
            IF NOT v_sysop THEN
                RAISE EXCEPTION 'message_commit: forbidden';
            END IF;
            v_type := btrim(COALESCE(v_operation->>'type_name', ''));
            v_limit := COALESCE(NULLIF(v_operation->>'rate_limit_per_hour', '')::integer, 0);
            v_description := COALESCE(v_operation->>'description', '');
            v_approval := COALESCE((v_operation->>'requires_approval')::boolean, false);
            IF v_type = '' OR v_limit < 0 THEN
                RAISE EXCEPTION 'message_commit: invalid message type';
            END IF;
            INSERT INTO engine.__message_type
                (type_name, description, rate_limit_per_hour, requires_approval, datemodified)
            VALUES (v_type, v_description, v_limit, v_approval, now())
            ON CONFLICT (type_name) DO UPDATE
                SET description = EXCLUDED.description,
                    rate_limit_per_hour = EXCLUDED.rate_limit_per_hour,
                    requires_approval = EXCLUDED.requires_approval,
                    datemodified = now();
            v_results := v_results || jsonb_build_array(
                jsonb_build_object('op', v_op, 'ok', true, 'type_name', v_type)
            );

        ELSE
            RAISE EXCEPTION 'message_commit: unsupported operation %', COALESCE(v_op, '<missing>');
        END IF;
    END LOOP;

    v_cached := jsonb_build_object(
        'ok', true,
        'batch_id', p_batch_id,
        'results', v_results,
        'replayed', false
    );
    UPDATE engine.__bed_message_commit
       SET result = v_cached, operations = p_operations, committed_at = now()
     WHERE actor = v_actor AND batch_id = p_batch_id;
    RETURN v_cached;
END
$$;

CREATE OR REPLACE FUNCTION engine.bed_message_commit_outbox_get(
    p_token_hash bytea,
    p_batch_id text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = engine, public, pg_temp
AS $$
DECLARE
    v_actor citext;
    v_rows jsonb;
BEGIN
    SELECT t.moniker INTO v_actor
      FROM engine.__bed_token t
     WHERE t.token_hash = p_token_hash AND t.expires_at > now();
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'message_commit_outbox_get: no live session for this token';
    END IF;
    WITH candidate AS (
        SELECT o.actor, o.batch_id, o.op_index
          FROM engine.__bed_message_commit_outbox o
         WHERE o.actor = v_actor
           AND (p_batch_id IS NULL OR o.batch_id = p_batch_id)
           AND o.completed_at IS NULL
           AND o.claim_token IS NULL
         ORDER BY o.batch_id, o.op_index
         LIMIT 50
         FOR UPDATE SKIP LOCKED
    ), claimed AS (
        UPDATE engine.__bed_message_commit_outbox o
           SET claim_token = md5(random()::text || clock_timestamp()::text || txid_current()::text
                                 || o.batch_id || o.op_index::text)
          FROM candidate c
         WHERE o.actor = c.actor AND o.batch_id = c.batch_id AND o.op_index = c.op_index
        RETURNING o.op_index, o.batch_id, o.claim_token, o.handler_name, o.payload
    )
    SELECT COALESCE(jsonb_agg(jsonb_build_object(
               'op_index', claimed.op_index,
               'batch_id', claimed.batch_id,
               'claim_token', claimed.claim_token,
               'handler_name', claimed.handler_name,
               'payload', claimed.payload
           ) ORDER BY claimed.batch_id, claimed.op_index), '[]'::jsonb)
      INTO v_rows
      FROM claimed;
    RETURN v_rows;
END
$$;

CREATE OR REPLACE FUNCTION engine.bed_message_commit_outbox_finish(
    p_token_hash bytea,
    p_batch_id text,
    p_op_index integer,
    p_claim_token text,
    p_error text DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = engine, public, pg_temp
AS $$
DECLARE
    v_actor citext;
BEGIN
    SELECT t.moniker INTO v_actor
      FROM engine.__bed_token t
     WHERE t.token_hash = p_token_hash AND t.expires_at > now();
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'message_commit_outbox_finish: no live session for this token';
    END IF;
    UPDATE engine.__bed_message_commit_outbox
       SET attempts = attempts + 1,
           last_error = p_error,
           completed_at = CASE WHEN p_error IS NULL THEN now() ELSE NULL END,
           payload = CASE WHEN p_error IS NULL THEN '{}'::jsonb ELSE payload END,
           claim_token = NULL
     WHERE actor = v_actor AND batch_id = p_batch_id AND op_index = p_op_index
        AND completed_at IS NULL AND claim_token = p_claim_token;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION engine.bed_message_commit(bytea, text, jsonb, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION engine.bed_message_commit_outbox_get(bytea, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION engine.bed_message_commit_outbox_finish(bytea, text, integer, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION engine.bed_message_commit(bytea, text, jsonb, integer) TO bed;
GRANT EXECUTE ON FUNCTION engine.bed_message_commit(bytea, text, jsonb, integer) TO bed_zoid6;
GRANT EXECUTE ON FUNCTION engine.bed_message_commit_outbox_get(bytea, text) TO bed;
GRANT EXECUTE ON FUNCTION engine.bed_message_commit_outbox_get(bytea, text) TO bed_zoid6;
GRANT EXECUTE ON FUNCTION engine.bed_message_commit_outbox_finish(bytea, text, integer, text, text) TO bed;
GRANT EXECUTE ON FUNCTION engine.bed_message_commit_outbox_finish(bytea, text, integer, text, text) TO bed_zoid6;
