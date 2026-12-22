-- Milestone 2: teams, hashed API keys, budgets and the request ledger.
-- Runs as gw_owner, inside one transaction (llm_gateway.store.migrate).
-- Design: research/02 §5 and ADR-003. Money is integer micro-USD.
-- The app role (gw_app) can only SELECT what auth needs and EXECUTE gw_open/gw_settle.
-- It has no INSERT, UPDATE or DELETE on any table: every write goes through a
-- SECURITY DEFINER function with a fixed search_path.

CREATE TABLE teams (
  id uuid PRIMARY KEY DEFAULT uuidv7(),
  name text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
  id uuid PRIMARY KEY DEFAULT uuidv7(),
  team_id uuid NOT NULL REFERENCES teams,
  key_id text NOT NULL UNIQUE CHECK (key_id ~ '^[a-z2-7]{12}$'),  -- public part
  key_env text NOT NULL CHECK (key_env IN ('live', 'test')),
  secret_mac bytea NOT NULL CHECK (length(secret_mac) = 32),    -- HMAC-SHA-256, peppered
  pepper_version smallint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz,
  revoked_at timestamptz,
  UNIQUE (id, team_id)
);

CREATE TABLE pepper_checks (                   -- detects a wrong or missing pepper at startup
  version smallint PRIMARY KEY,
  check_mac bytea NOT NULL CHECK (length(check_mac) = 32)
);

CREATE TABLE budgets (                         -- period is immutable; the limit may change
  id uuid PRIMARY KEY DEFAULT uuidv7(),
  team_id uuid NOT NULL REFERENCES teams,
  api_key_id uuid,                             -- NULL = whole team
  period text NOT NULL CHECK (period IN ('day', 'month', 'total')),
  limit_micro bigint NOT NULL CHECK (limit_micro >= 0),
  enforce boolean NOT NULL DEFAULT true,       -- false = record only
  active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (api_key_id, team_id) REFERENCES api_keys (id, team_id)
);
CREATE UNIQUE INDEX budgets_one_active ON budgets (team_id, api_key_id, period)
  NULLS NOT DISTINCT WHERE active;

CREATE TABLE budget_periods (                  -- the row that serialises one budget
  budget_id uuid NOT NULL REFERENCES budgets,
  period_start timestamptz NOT NULL,           -- UTC, from the database clock
  reserved_micro bigint NOT NULL DEFAULT 0 CHECK (reserved_micro >= 0),
  settled_micro bigint NOT NULL DEFAULT 0 CHECK (settled_micro >= 0),
  PRIMARY KEY (budget_id, period_start)
);

CREATE TABLE gateway_requests (                -- the ledger; never prompt or output text
  id uuid PRIMARY KEY,                         -- = X-Gateway-Request-Id
  team_id uuid NOT NULL REFERENCES teams,
  api_key_id uuid NOT NULL REFERENCES api_keys,
  route text NOT NULL,
  streaming boolean NOT NULL,
  hold_micro bigint NOT NULL CHECK (hold_micro >= 0),
  state text NOT NULL DEFAULT 'in_progress' CHECK (state IN
    ('in_progress', 'succeeded', 'failed', 'cancelled', 'interrupted', 'expired')),
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,             -- now() + hard request limit + grace
  finished_at timestamptz,
  cost_micro bigint CHECK (cost_micro >= 0),
  usage_source text CHECK (usage_source IN ('provider', 'estimated', 'none', 'unknown')),
  error_code text CHECK (length(error_code) <= 64),
  CHECK ((state = 'in_progress') = (cost_micro IS NULL)),
  CHECK ((state = 'in_progress') = (finished_at IS NULL))
);
CREATE INDEX requests_due ON gateway_requests (expires_at) WHERE state = 'in_progress';
CREATE INDEX requests_team_time ON gateway_requests (team_id, created_at);

CREATE TABLE request_attempts (                -- inserted by gw_settle, same transaction
  request_id uuid NOT NULL REFERENCES gateway_requests,
  attempt_no smallint NOT NULL CHECK (attempt_no >= 1),
  provider text NOT NULL,
  upstream_model text NOT NULL,
  input_price_micro bigint NOT NULL CHECK (input_price_micro >= 0),   -- per 1M tokens,
  output_price_micro bigint NOT NULL CHECK (output_price_micro >= 0), -- pinned at send
  outcome text NOT NULL,
  http_status smallint,
  input_tokens bigint CHECK (input_tokens >= 0),
  output_tokens bigint CHECK (output_tokens >= 0),
  usage_source text NOT NULL CHECK (usage_source IN ('provider', 'estimated', 'none', 'unknown')),
  cost_micro bigint NOT NULL CHECK (cost_micro >= 0),
  duration_ms integer NOT NULL CHECK (duration_ms >= 0),
  PRIMARY KEY (request_id, attempt_no)
);

CREATE TABLE budget_reservations (
  request_id uuid NOT NULL REFERENCES gateway_requests,
  budget_id uuid NOT NULL,
  period_start timestamptz NOT NULL,
  reserved_micro bigint NOT NULL CHECK (reserved_micro >= 0),
  charged_micro bigint CHECK (charged_micro >= 0),   -- NULL while the hold is live
  PRIMARY KEY (request_id, budget_id),
  FOREIGN KEY (budget_id, period_start) REFERENCES budget_periods
);

-- Open a request: insert its ledger row and, when it costs anything, hold p_hold on
-- every active budget that covers the key. All or nothing: if any budget refuses,
-- the caller rolls the whole transaction back, so a refused request leaves no row.
-- One conditional UPDATE per budget, which also rechecks that the key and team are
-- active, so a revocation stops paid calls as soon as it commits. Budgets are locked
-- in id order (the same order gw_settle uses), so two requests cannot deadlock.
-- Must run under READ COMMITTED: a waiter re-evaluates the WHERE on the updated row.
CREATE FUNCTION gw_open(p_request uuid, p_team uuid, p_key uuid, p_route text,
                        p_streaming boolean, p_ttl_s integer, p_hold bigint,
                        OUT ok boolean, OUT reason text, OUT blocked_by uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  b record;
  ps timestamptz;
  created timestamptz;
  key_active boolean;
BEGIN
  IF p_hold IS NULL OR p_hold < 0 OR p_ttl_s IS NULL OR p_ttl_s < 1 THEN
    RAISE EXCEPTION 'gw_open: invalid hold or ttl' USING ERRCODE = '22023';
  END IF;

  SELECT EXISTS (SELECT 1 FROM api_keys k JOIN teams t ON t.id = k.team_id
                  WHERE k.id = p_key AND k.team_id = p_team AND k.revoked_at IS NULL
                    AND (k.expires_at IS NULL OR k.expires_at > now())
                    AND t.status = 'active')
    INTO key_active;
  IF NOT key_active THEN
    ok := false; reason := 'key_inactive'; RETURN;
  END IF;

  INSERT INTO gateway_requests (id, team_id, api_key_id, route, streaming, hold_micro, expires_at)
  VALUES (p_request, p_team, p_key, p_route, p_streaming, p_hold,
          now() + make_interval(secs => p_ttl_s))
  RETURNING created_at INTO created;

  ok := true; reason := NULL;
  IF p_hold = 0 THEN                           -- free attempts never touch the hot rows
    RETURN;
  END IF;

  ok := false; reason := 'no_budget';          -- a paid call with no budget is refused
  FOR b IN SELECT id, period, limit_micro, enforce FROM budgets
            WHERE active AND team_id = p_team
              AND (api_key_id IS NULL OR api_key_id = p_key)
            ORDER BY id
  LOOP
    ps := CASE b.period WHEN 'total' THEN 'epoch'::timestamptz
                        ELSE date_trunc(b.period, created, 'UTC') END;
    INSERT INTO budget_periods (budget_id, period_start) VALUES (b.id, ps)
      ON CONFLICT DO NOTHING;
    UPDATE budget_periods bp SET reserved_micro = bp.reserved_micro + p_hold
     WHERE bp.budget_id = b.id AND bp.period_start = ps
       AND (NOT b.enforce OR bp.reserved_micro + bp.settled_micro + p_hold <= b.limit_micro)
       AND EXISTS (SELECT 1 FROM api_keys k JOIN teams t ON t.id = k.team_id
                    WHERE k.id = p_key AND k.revoked_at IS NULL
                      AND (k.expires_at IS NULL OR k.expires_at > now())
                      AND t.status = 'active');
    IF NOT FOUND THEN
      ok := false; blocked_by := b.id;
      -- The caller rolls back, which also undoes holds already taken on earlier budgets.
      reason := CASE WHEN EXISTS (SELECT 1 FROM api_keys k JOIN teams t ON t.id = k.team_id
                                   WHERE k.id = p_key AND k.revoked_at IS NULL
                                     AND (k.expires_at IS NULL OR k.expires_at > now())
                                     AND t.status = 'active')
                     THEN 'budget_exceeded' ELSE 'key_inactive' END;
      RETURN;
    END IF;
    INSERT INTO budget_reservations (request_id, budget_id, period_start, reserved_micro)
    VALUES (p_request, b.id, ps, p_hold);
    ok := true; reason := NULL;
  END LOOP;
END $$;

-- Settle a request exactly once: move every live hold from reserved to settled at the
-- final cost, record the attempts, set the final state. A repeat, or a settle of a
-- request that is not in progress, changes nothing and returns false.
-- Locks the request row first, then budget periods in budget id order (as gw_open).
CREATE FUNCTION gw_settle(p_request uuid, p_state text, p_cost bigint, p_usage_source text,
                          p_error_code text, p_attempts jsonb)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  h record;
BEGIN
  IF p_state NOT IN ('succeeded', 'failed', 'cancelled', 'interrupted') THEN
    RAISE EXCEPTION 'gw_settle: invalid state' USING ERRCODE = '22023';
  END IF;
  IF p_cost IS NULL OR p_cost < 0 THEN
    RAISE EXCEPTION 'gw_settle: invalid cost' USING ERRCODE = '22023';
  END IF;

  PERFORM 1 FROM gateway_requests WHERE id = p_request AND state = 'in_progress' FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;

  FOR h IN SELECT budget_id, period_start, reserved_micro FROM budget_reservations
            WHERE request_id = p_request AND charged_micro IS NULL
            ORDER BY budget_id
  LOOP
    UPDATE budget_periods
       SET reserved_micro = reserved_micro - h.reserved_micro,
           settled_micro = settled_micro + p_cost
     WHERE budget_id = h.budget_id AND period_start = h.period_start;
    UPDATE budget_reservations SET charged_micro = p_cost
     WHERE request_id = p_request AND budget_id = h.budget_id;
  END LOOP;

  INSERT INTO request_attempts (request_id, attempt_no, provider, upstream_model,
                                input_price_micro, output_price_micro, outcome, http_status,
                                input_tokens, output_tokens, usage_source, cost_micro,
                                duration_ms)
  SELECT p_request, a.attempt_no, a.provider, a.upstream_model, a.input_price_micro,
         a.output_price_micro, a.outcome, a.http_status, a.input_tokens, a.output_tokens,
         a.usage_source, a.cost_micro, a.duration_ms
    FROM jsonb_to_recordset(COALESCE(p_attempts, '[]'::jsonb)) AS a(
         attempt_no smallint, provider text, upstream_model text, input_price_micro bigint,
         output_price_micro bigint, outcome text, http_status smallint, input_tokens bigint,
         output_tokens bigint, usage_source text, cost_micro bigint, duration_ms integer);

  UPDATE gateway_requests
     SET state = p_state, cost_micro = p_cost, usage_source = p_usage_source,
         error_code = p_error_code, finished_at = now()
   WHERE id = p_request;
  RETURN true;
END $$;

-- Least privilege for the serving process.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION gw_open(uuid, uuid, uuid, text, boolean, integer, bigint) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION gw_settle(uuid, text, bigint, text, text, jsonb) FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO gw_app;
GRANT SELECT ON teams, api_keys, pepper_checks TO gw_app;
GRANT EXECUTE ON FUNCTION gw_open(uuid, uuid, uuid, text, boolean, integer, bigint) TO gw_app;
GRANT EXECUTE ON FUNCTION gw_settle(uuid, text, bigint, text, text, jsonb) TO gw_app;
