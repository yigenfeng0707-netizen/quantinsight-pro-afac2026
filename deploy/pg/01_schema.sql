-- ============================================================================
-- QuantInsight Pro · PostgreSQL schema v1.0
-- 目标：PG 16/17（实测 17.12）。幂等：可重复执行；重复执行会把三个 LOGIN
--       角色的密码重置为本次传入值。
-- 执行（连接到目标库 qi，执行者须为超级用户或 qi_owner 的成员）：
--   psql "$QI_ADMIN_DSN" -v ON_ERROR_STOP=1 \
--        -v qi_app_pw="$QI_APP_PW" -v qi_etl_pw="$QI_ETL_PW" -v qi_ro_pw="$QI_RO_PW" \
--        -f 01_schema.sql
-- 口令不要写进仓库 / docker-compose 以外的任何文件；生产用 secrets 注入。
-- ============================================================================
\set ON_ERROR_STOP on
\pset pager off

\if :{?qi_app_pw}
\else
  \echo 'FATAL: missing -v qi_app_pw=... (also qi_etl_pw, qi_ro_pw); nothing was changed.'
  \quit
\endif

-- ----------------------------------------------------------------------------
-- 1. 角色
--    qi_owner          NOLOGIN  所有对象的属主（应用永远不用它登录）
--    qi_audit_writer   NOLOGIN  只持有 audit.audit_log / audit.event_log 的列级 INSERT 权限
--    qi_app            LOGIN    应用读写（qi_data + auth），经成员资格写审计
--    qi_etl             LOGIN    离线刷新 / 全量替换，只碰 qi_data
--    qi_dataagent_ro   LOGIN    LLM 生成 SQL 的只读执行角色，只碰 qi_data
-- ----------------------------------------------------------------------------
SELECT format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
              r.name)
FROM unnest(ARRAY['qi_owner', 'qi_audit_writer']) AS r(name)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles p WHERE p.rolname = r.name)
\gexec

SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT %s PASSWORD %L',
              r.name, r.max_conn, r.pw)
FROM (VALUES
        ('qi_app',          20, :'qi_app_pw'),
        ('qi_etl',           5, :'qi_etl_pw'),
        ('qi_dataagent_ro',  4, :'qi_ro_pw')
     ) AS r(name, max_conn, pw)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles p WHERE p.rolname = r.name)
\gexec

SELECT format('ALTER ROLE %I PASSWORD %L', r.name, r.pw)
FROM (VALUES ('qi_app', :'qi_app_pw'),
             ('qi_etl', :'qi_etl_pw'),
             ('qi_dataagent_ro', :'qi_ro_pw')) AS r(name, pw)
WHERE EXISTS (SELECT 1 FROM pg_roles p WHERE p.rolname = r.name)
\gexec

GRANT qi_audit_writer TO qi_app;      -- qi_app 因此可在“同一事务”内写审计，但仍不能读/改/删审计

-- ----------------------------------------------------------------------------
-- 2. 库级设置与 schema
--    时区决策：列类型用 timestamptz（内部 UTC），会话 TimeZone=Asia/Shanghai，
--    使 naive datetime 参数的隐式转换、timestamptz 的文本输出都按中国本地时间。
-- ----------------------------------------------------------------------------
SELECT current_database() AS db \gset
ALTER DATABASE :"db" SET timezone TO 'Asia/Shanghai';
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"db" TO qi_app, qi_etl;   -- 应用/ETL 需要 TEMP（to_sql 暂存表）
GRANT CONNECT ON DATABASE :"db" TO qi_dataagent_ro;             -- DataAgent 不给 TEMPORARY

CREATE SCHEMA IF NOT EXISTS qi_data   AUTHORIZATION qi_owner;
CREATE SCHEMA IF NOT EXISTS auth      AUTHORIZATION qi_owner;
CREATE SCHEMA IF NOT EXISTS audit     AUTHORIZATION qi_owner;
CREATE SCHEMA IF NOT EXISTS app_state AUTHORIZATION qi_owner;  -- 运行期文档状态（QI-DL-035 运行期 JSON 入 PG）
REVOKE ALL ON SCHEMA public FROM PUBLIC;                        -- public 留空，不放任何业务对象
REVOKE ALL ON SCHEMA app_state FROM PUBLIC;

-- ----------------------------------------------------------------------------
-- 3. 表（以 qi_owner 身份创建 → 应用角色即使拿到表级全权限也改不了触发器/约束）
-- ----------------------------------------------------------------------------
SET ROLE qi_owner;

-- ===== qi_data：行情 =====
CREATE TABLE IF NOT EXISTS qi_data.stock_history (
    code        text             NOT NULL CHECK (code ~ '^[0-9]{6}$'),   -- 保留前导零，禁止 integer 化
    date        date             NOT NULL,
    open        double precision,                                    -- 列序严格镜像源表，保证 SELECT * 形状不变
    close       double precision,
    high        double precision,
    low         double precision,
    volume      bigint,                                               -- 单位：手，整数值
    amount      double precision,
    pct_change  double precision,                                     -- 百分数单位（与源一致）
    turnover    double precision,
    CONSTRAINT stock_history_pk PRIMARY KEY (code, date)
);
CREATE INDEX IF NOT EXISTS idx_stock_history_date ON qi_data.stock_history (date);  -- WHERE date=? / MAX(date)

CREATE TABLE IF NOT EXISTS qi_data.stock_spot (
    code           text NOT NULL CHECK (code ~ '^[0-9]{6}$'),
    name           text,
    latest_price   double precision,
    change_pct     double precision,
    pe_ttm         double precision,
    pb             double precision,
    total_mv       double precision,
    turnover_rate  double precision,
    amount         double precision,
    change_pct_60d double precision,
    updated_at     timestamptz,
    CONSTRAINT stock_spot_pk PRIMARY KEY (code)
);

CREATE TABLE IF NOT EXISTS qi_data.stock_profile (
    code        text NOT NULL CHECK (code ~ '^[0-9]{6}$'),
    data_json   json,                        -- 展示型文档用 json：逐字保留键序（jsonb 会按长度/字节序重排键，
    updated_at  timestamptz,                 --   实测会把股票资料的渲染顺序打乱）
    CONSTRAINT stock_profile_pk PRIMARY KEY (code)
);

-- ===== qi_data：资金 / 宏观 / 板块 =====
CREATE TABLE IF NOT EXISTS qi_data.northbound_flow (
    date      date NOT NULL,
    net_flow  double precision,
    sh_flow   double precision,
    sz_flow   double precision,
    CONSTRAINT northbound_flow_pk PRIMARY KEY (date)
);

CREATE TABLE IF NOT EXISTS qi_data.sector_flow (
    id          bigint GENERATED BY DEFAULT AS IDENTITY,
    date        date   NOT NULL,
    sector_name text   NOT NULL,
    change_pct  double precision,
    net_flow    double precision,
    lead_stock  text,
    CONSTRAINT sector_flow_pk PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_sector_flow_date ON qi_data.sector_flow (date);

CREATE TABLE IF NOT EXISTS qi_data.macro_indices (
    id             bigint GENERATED BY DEFAULT AS IDENTITY,
    date           date NOT NULL,
    indicator_name text NOT NULL,
    value          double precision,
    CONSTRAINT macro_indices_pk PRIMARY KEY (id),
    CONSTRAINT macro_indices_uniq UNIQUE (date, indicator_name)   -- 支撑 ON CONFLICT(date, indicator_name)
);

CREATE TABLE IF NOT EXISTS qi_data.fund_flow (
    date        date NOT NULL,
    main_flow   double precision,
    retail_flow double precision,
    north_flow  double precision,
    CONSTRAINT fund_flow_pk PRIMARY KEY (date)
);

CREATE TABLE IF NOT EXISTS qi_data.margin_trading (
    date        date NOT NULL,
    buy_amount  double precision,
    sell_amount double precision,
    balance     double precision,
    CONSTRAINT margin_trading_pk PRIMARY KEY (date)
);

CREATE TABLE IF NOT EXISTS qi_data.concept_board (
    id         bigint GENERATED BY DEFAULT AS IDENTITY,
    date       date   NOT NULL,
    board_name text   NOT NULL,
    change_pct double precision,
    net_flow   double precision,
    lead_stock text,
    CONSTRAINT concept_board_pk PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_concept_board_date ON qi_data.concept_board (date);

CREATE TABLE IF NOT EXISTS qi_data.market_breadth (
    date        date NOT NULL,
    limit_up    integer,
    limit_down  integer,
    up_count    integer,
    down_count  integer,
    flat_count  integer,
    total       integer,
    CONSTRAINT market_breadth_pk PRIMARY KEY (date)
);

CREATE TABLE IF NOT EXISTS qi_data.macro_snapshot (
    date       date NOT NULL,
    data_json  json,                          -- 展示型文档：json 保留键序（同 stock_profile）
    updated_at timestamptz,
    CONSTRAINT macro_snapshot_pk PRIMARY KEY (date)
);

-- ===== qi_data：财务 / 模型 / 治理 =====
CREATE TABLE IF NOT EXISTS qi_data.financials (
    code       text NOT NULL,
    period     date NOT NULL,                 -- 报告期
    metric_key text NOT NULL,
    value      double precision,              -- 13 位有效数字(元) + 6dp(%) 混合：float8，与源 REAL 逐位一致
    unit       text NOT NULL DEFAULT '元',
    source     text NOT NULL DEFAULT 'akshare.stock_financial_abstract',
    updated_at timestamptz,
    CONSTRAINT financials_pk PRIMARY KEY (code, period, metric_key)
);   -- 原 idx(code) 是主键前缀，冗余，不建

CREATE TABLE IF NOT EXISTS qi_data.quality_log (
    id           bigint GENERATED BY DEFAULT AS IDENTITY,
    ts           timestamptz NOT NULL,
    overall      text NOT NULL CHECK (overall IN ('PASS', 'WARN', 'FAIL')),
    details_json jsonb,
    CONSTRAINT quality_log_pk PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS qi_data.predictions_log (
    id         bigint GENERATED BY DEFAULT AS IDENTITY,
    ts         timestamptz NOT NULL,
    model_id   text   NOT NULL,
    code       text   NOT NULL CHECK (code ~ '^[0-9]{6}$'),
    asof_date  date   NOT NULL,
    pred_20d   double precision,              -- 完整 float64，禁止 real/numeric(p,s)
    CONSTRAINT predictions_log_pk PRIMARY KEY (id),
    CONSTRAINT predictions_log_uniq UNIQUE (model_id, asof_date, code)   -- 幂等键：重复渲染不再翻倍
);
CREATE INDEX IF NOT EXISTS idx_predictions_log_code ON qi_data.predictions_log (code, asof_date);

CREATE TABLE IF NOT EXISTS qi_data.data_meta (
    table_name  text   NOT NULL,
    last_updated timestamptz,
    row_count   integer,
    source      text,
    CONSTRAINT data_meta_pk PRIMARY KEY (table_name)
);

-- ===== auth：用户与账号安全 =====
CREATE TABLE IF NOT EXISTS auth.users (
    id               bigint GENERATED BY DEFAULT AS IDENTITY,
    username         text   NOT NULL,
    email            text,
    password_hash    text   NOT NULL,          -- bcrypt 与 sha256: 回退哈希原样迁移，由应用层识别前缀
    created_at       timestamptz NOT NULL,
    is_admin         boolean NOT NULL DEFAULT false,
    trial_used       boolean NOT NULL DEFAULT false,
    trial_started_at timestamptz,
    is_active        boolean NOT NULL DEFAULT true,   -- 只软删；硬删被下列 FK RESTRICT 拦住
    CONSTRAINT users_pk PRIMARY KEY (id),
    CONSTRAINT users_username_uniq UNIQUE (username)
);

CREATE TABLE IF NOT EXISTS auth.login_history (
    id         bigint GENERATED BY DEFAULT AS IDENTITY,
    user_id    bigint NOT NULL REFERENCES auth.users (id) ON DELETE RESTRICT,
    login_time timestamptz NOT NULL,
    ip_address text,
    user_agent text,
    CONSTRAINT login_history_pk PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_login_history_user_time ON auth.login_history (user_id, login_time);

CREATE TABLE IF NOT EXISTS auth.usage_log (
    id           bigint GENERATED BY DEFAULT AS IDENTITY,
    user_id      bigint NOT NULL REFERENCES auth.users (id) ON DELETE RESTRICT,
    action       text   NOT NULL,
    page         text,
    "timestamp"  timestamptz NOT NULL,
    details_json jsonb,                         -- 源值全为 ''：非法 JSON，迁移时转为 NULL
    CONSTRAINT usage_log_pk PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_usage_log_user_time ON auth.usage_log (user_id, "timestamp");

CREATE TABLE IF NOT EXISTS auth.activation_codes (
    id         bigint GENERATED BY DEFAULT AS IDENTITY,
    code       text   NOT NULL,
    created_by bigint REFERENCES auth.users (id) ON DELETE SET NULL,
    is_used    boolean NOT NULL DEFAULT false,
    used_by    bigint REFERENCES auth.users (id) ON DELETE SET NULL,
    used_at    timestamptz,
    created_at timestamptz NOT NULL,
    note       text,
    CONSTRAINT activation_codes_pk PRIMARY KEY (id),
    CONSTRAINT activation_codes_code_uniq UNIQUE (code)
);

CREATE TABLE IF NOT EXISTS auth.registration_attempts (
    id           bigint GENERATED BY DEFAULT AS IDENTITY,
    ip_address   text   NOT NULL,
    attempt_time timestamptz NOT NULL,
    CONSTRAINT registration_attempts_pk PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_registration_attempts_ip_time ON auth.registration_attempts (ip_address, attempt_time);

-- ===== audit：DataAgent 问答审计（append-only） =====
CREATE TABLE IF NOT EXISTS audit.audit_log (
    id            bigint GENERATED BY DEFAULT AS IDENTITY,
    ts            timestamptz NOT NULL DEFAULT now(),
    user_id       bigint      REFERENCES auth.users (id) ON DELETE RESTRICT,  -- 有审计记录的用户不可硬删（只能软删），
                                                              -- 与 append-only 一致；勿用 SET NULL（RI 更新会被触发器拒绝）
    username      text,                          -- 用户名快照（只靠 user_id 不足以读懂历史）
    session_id    text,
    question      text   NOT NULL,               -- 提问
    sql_text      text,                          -- 实际执行的 SQL
    status        text   NOT NULL CHECK (status IN ('OK', 'DENIED', 'ERROR', 'TRUNCATED')),
    row_count     integer NOT NULL DEFAULT 0 CHECK (row_count >= 0),
    truncated     boolean NOT NULL DEFAULT false,
    result_sha256 text,                          -- 结果摘要：规范化行串的 SHA-256
    result_sample jsonb,                         -- 结果摘要：前 N 行样例（可选）
    latency_ms    integer,
    error_msg     text,
    app_version   text,
    CONSTRAINT audit_log_pk PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit.audit_log (ts);
CREATE INDEX IF NOT EXISTS idx_audit_log_user_time ON audit.audit_log (user_id, ts);

CREATE OR REPLACE FUNCTION audit.audit_log_block_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit.audit_log is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

DROP TRIGGER IF EXISTS audit_log_block_mutation ON audit.audit_log;
CREATE TRIGGER audit_log_block_mutation
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit.audit_log_block_mutation();

-- ===== audit.event_log：通用 AuditEvent 审计（QI-DL-037，与 db/audit.py AuditEvent 列一一对应） =====
-- 与上面 DataAgent 问答审计 audit.audit_log 分表：不改 audit.audit_log 既有列与权限自检口径。
CREATE TABLE IF NOT EXISTS audit.event_log (
    event_id    text PRIMARY KEY,
    ts          timestamptz NOT NULL DEFAULT now(),
    actor       text,
    action      text NOT NULL,
    resource    text,
    outcome     text NOT NULL,
    detail_json text NOT NULL DEFAULT '{}',
    schema_v    integer NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_event_log_ts ON audit.event_log (ts);
CREATE INDEX IF NOT EXISTS idx_event_log_action_ts ON audit.event_log (action, ts);

CREATE OR REPLACE FUNCTION audit.event_log_block_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit.event_log is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

DROP TRIGGER IF EXISTS event_log_block_mutation ON audit.event_log;
CREATE TRIGGER event_log_block_mutation
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit.event_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit.event_log_block_mutation();

-- ===== app_state.documents：运行期 JSON 文档的 PG 落点（QI-DL-035 orders/tasks/alerts 等） =====
CREATE TABLE IF NOT EXISTS app_state.documents (
    namespace  text NOT NULL,
    doc_id     text NOT NULL,
    payload    jsonb NOT NULL,
    version    bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, doc_id)
);

RESET ROLE;

-- ----------------------------------------------------------------------------
-- 4. 权限（最小化、显式到表）
-- ----------------------------------------------------------------------------
REVOKE ALL ON audit.audit_log FROM PUBLIC;

GRANT USAGE ON SCHEMA qi_data, auth TO qi_app;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA qi_data TO qi_app;        -- 不给 TRUNCATE
GRANT DELETE ON qi_data.stock_spot, qi_data.sector_flow, qi_data.concept_board TO qi_app;
                                                                              -- 仅这三张“先删后写”的表给 DELETE：
                                                                              -- predictions_log 曾被越权删除 ~16 万行，应用无权再删日志类表
GRANT SELECT, INSERT, UPDATE       ON auth.users              TO qi_app;          -- 不给 DELETE：用户只软删
GRANT SELECT, INSERT               ON auth.login_history      TO qi_app;
GRANT SELECT, INSERT               ON auth.usage_log          TO qi_app;
GRANT SELECT, INSERT, UPDATE       ON auth.activation_codes   TO qi_app;
GRANT SELECT, INSERT, DELETE       ON auth.registration_attempts TO qi_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA qi_data, auth TO qi_app;

GRANT USAGE ON SCHEMA audit TO qi_audit_writer;
GRANT INSERT (ts, user_id, username, session_id, question, sql_text, status, row_count,
              truncated, result_sha256, result_sample, latency_ms, error_msg, app_version)
    ON audit.audit_log TO qi_audit_writer;       -- 列级 INSERT：无表级 SELECT/UPDATE/DELETE 权限
GRANT SELECT (id) ON audit.audit_log TO qi_audit_writer;   -- 仅允许 RETURNING id（回答页脚可展示审计编号）

REVOKE ALL ON audit.event_log FROM PUBLIC;
GRANT INSERT (event_id, ts, actor, action, resource, outcome, detail_json, schema_v)
    ON audit.event_log TO qi_audit_writer;      -- 列级 INSERT：qi_app 经成员资格写入，不能读正文/改/删
GRANT SELECT (event_id) ON audit.event_log TO qi_audit_writer;  -- 仅供主键存在性核对，正文列不可 SELECT

GRANT USAGE ON SCHEMA app_state TO qi_app;
REVOKE ALL ON app_state.documents FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON app_state.documents TO qi_app;  -- 业务状态 CRUD；qi_dataagent_ro 无 USAGE

GRANT USAGE ON SCHEMA qi_data TO qi_etl;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA qi_data TO qi_etl;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA qi_data TO qi_etl;

GRANT USAGE ON SCHEMA qi_data TO qi_dataagent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA qi_data TO qi_dataagent_ro;   -- 无 auth/audit/public 的 USAGE

-- 今后由 qi_owner 新建的对象自动继承同样的授权
ALTER DEFAULT PRIVILEGES FOR ROLE qi_owner IN SCHEMA qi_data
    GRANT SELECT ON TABLES TO qi_dataagent_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE qi_owner IN SCHEMA qi_data
    GRANT SELECT, INSERT, UPDATE ON TABLES TO qi_app;
ALTER DEFAULT PRIVILEGES FOR ROLE qi_owner IN SCHEMA qi_data
    GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLES TO qi_etl;

-- ----------------------------------------------------------------------------
-- 5. 角色级 GUC（随该角色的每个会话生效；按角色分池即可“按角色分护栏”）
-- ----------------------------------------------------------------------------
ALTER ROLE qi_app          SET search_path = qi_data, auth, pg_catalog;
ALTER ROLE qi_app          SET statement_timeout = '30s';
ALTER ROLE qi_app          SET lock_timeout = '5s';
ALTER ROLE qi_app          SET idle_in_transaction_session_timeout = '30s';

ALTER ROLE qi_etl          SET search_path = qi_data, pg_catalog;
ALTER ROLE qi_etl          SET statement_timeout = '15min';
ALTER ROLE qi_etl          SET lock_timeout = '30s';
ALTER ROLE qi_etl          SET idle_in_transaction_session_timeout = '10min';

ALTER ROLE qi_dataagent_ro SET search_path = qi_data, pg_catalog;
ALTER ROLE qi_dataagent_ro SET default_transaction_read_only = on;    -- 会话内任何写都被拒
ALTER ROLE qi_dataagent_ro SET statement_timeout = '5s';              -- 超时熔断（兜底；应用再按查询 SET LOCAL）
ALTER ROLE qi_dataagent_ro SET lock_timeout = '2s';
ALTER ROLE qi_dataagent_ro SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE qi_dataagent_ro SET temp_file_limit = '256MB';             -- 防大排序/哈希撑爆临时文件
ALTER ROLE qi_dataagent_ro SET work_mem = '16MB';

-- ----------------------------------------------------------------------------
-- 6. 自检输出
-- ----------------------------------------------------------------------------
SELECT rolname, rolcanlogin, rolconnlimit, rolconfig
FROM pg_roles WHERE rolname LIKE 'qi\_%' ORDER BY 1;
SELECT schemaname, tablename, tableowner FROM pg_tables
WHERE schemaname IN ('qi_data', 'auth', 'audit') ORDER BY 1, 2;
