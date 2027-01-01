-- ============================================================================
-- 03_verify.sql — PostgreSQL 侧迁移后校验（由 gen_verify.py 从 02_migrate.py 的表规格生成）
--   psql "$QI_ADMIN_DSN" -v ON_ERROR_STOP=1 -f 03_verify.sql
--   §1 逐表行数   §2 逐列 count / NULL / min / max / sum（数值列）   §3 结构不变量   §4 data_meta 对账
-- 跨库逐位对账（SQLite ↔ PostgreSQL，float64 按二进制位比较）见 04_reconcile.py。
-- ============================================================================
\pset pager off
\set ON_ERROR_STOP on

-- §1 逐表行数 -------------------------------------------------------------------------
SELECT 'auth.users' AS tbl, count(*) AS n FROM auth.users UNION ALL
SELECT 'auth.login_history' AS tbl, count(*) AS n FROM auth.login_history UNION ALL
SELECT 'auth.usage_log' AS tbl, count(*) AS n FROM auth.usage_log UNION ALL
SELECT 'auth.activation_codes' AS tbl, count(*) AS n FROM auth.activation_codes UNION ALL
SELECT 'auth.registration_attempts' AS tbl, count(*) AS n FROM auth.registration_attempts UNION ALL
SELECT 'qi_data.stock_history' AS tbl, count(*) AS n FROM qi_data.stock_history UNION ALL
SELECT 'qi_data.financials' AS tbl, count(*) AS n FROM qi_data.financials UNION ALL
SELECT 'qi_data.predictions_log' AS tbl, count(*) AS n FROM qi_data.predictions_log UNION ALL
SELECT 'qi_data.concept_board' AS tbl, count(*) AS n FROM qi_data.concept_board UNION ALL
SELECT 'qi_data.data_meta' AS tbl, count(*) AS n FROM qi_data.data_meta UNION ALL
SELECT 'qi_data.quality_log' AS tbl, count(*) AS n FROM qi_data.quality_log UNION ALL
SELECT 'qi_data.stock_profile' AS tbl, count(*) AS n FROM qi_data.stock_profile UNION ALL
SELECT 'qi_data.stock_spot' AS tbl, count(*) AS n FROM qi_data.stock_spot UNION ALL
SELECT 'qi_data.sector_flow' AS tbl, count(*) AS n FROM qi_data.sector_flow UNION ALL
SELECT 'qi_data.macro_indices' AS tbl, count(*) AS n FROM qi_data.macro_indices UNION ALL
SELECT 'qi_data.fund_flow' AS tbl, count(*) AS n FROM qi_data.fund_flow UNION ALL
SELECT 'qi_data.margin_trading' AS tbl, count(*) AS n FROM qi_data.margin_trading UNION ALL
SELECT 'qi_data.northbound_flow' AS tbl, count(*) AS n FROM qi_data.northbound_flow UNION ALL
SELECT 'qi_data.market_breadth' AS tbl, count(*) AS n FROM qi_data.market_breadth UNION ALL
SELECT 'qi_data.macro_snapshot' AS tbl, count(*) AS n FROM qi_data.macro_snapshot;

-- §2 逐列 count(*) / count(col) / min / max / sum（全部转 text 输出，便于与 SQLite 侧比对） --------
-- auth.users
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM auth.users UNION ALL
SELECT 'username' AS col, count(*) AS n, count(username) AS n_not_null, min(username)::text::text AS min_v, max(username)::text::text AS max_v, NULL::text AS sum_v FROM auth.users UNION ALL
SELECT 'email' AS col, count(*) AS n, count(email) AS n_not_null, min(email)::text::text AS min_v, max(email)::text::text AS max_v, NULL::text AS sum_v FROM auth.users UNION ALL
SELECT 'password_hash' AS col, count(*) AS n, count(password_hash) AS n_not_null, min(password_hash)::text::text AS min_v, max(password_hash)::text::text AS max_v, NULL::text AS sum_v FROM auth.users UNION ALL
SELECT 'created_at' AS col, count(*) AS n, count(created_at) AS n_not_null, min(created_at)::timestamptz::text AS min_v, max(created_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.users UNION ALL
SELECT 'is_admin' AS col, count(*) AS n, count(is_admin) AS n_not_null, min(is_admin::int)::int::text AS min_v, max(is_admin::int)::int::text AS max_v, sum(is_admin::int)::text AS sum_v FROM auth.users UNION ALL
SELECT 'trial_used' AS col, count(*) AS n, count(trial_used) AS n_not_null, min(trial_used::int)::int::text AS min_v, max(trial_used::int)::int::text AS max_v, sum(trial_used::int)::text AS sum_v FROM auth.users UNION ALL
SELECT 'trial_started_at' AS col, count(*) AS n, count(trial_started_at) AS n_not_null, min(trial_started_at)::timestamptz::text AS min_v, max(trial_started_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.users UNION ALL
SELECT 'is_active' AS col, count(*) AS n, count(is_active) AS n_not_null, min(is_active::int)::int::text AS min_v, max(is_active::int)::int::text AS max_v, sum(is_active::int)::text AS sum_v FROM auth.users;
-- auth.login_history
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM auth.login_history UNION ALL
SELECT 'user_id' AS col, count(*) AS n, count(user_id) AS n_not_null, min(user_id)::numeric::text AS min_v, max(user_id)::numeric::text AS max_v, sum(user_id)::text AS sum_v FROM auth.login_history UNION ALL
SELECT 'login_time' AS col, count(*) AS n, count(login_time) AS n_not_null, min(login_time)::timestamptz::text AS min_v, max(login_time)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.login_history UNION ALL
SELECT 'ip_address' AS col, count(*) AS n, count(ip_address) AS n_not_null, min(ip_address)::text::text AS min_v, max(ip_address)::text::text AS max_v, NULL::text AS sum_v FROM auth.login_history UNION ALL
SELECT 'user_agent' AS col, count(*) AS n, count(user_agent) AS n_not_null, min(user_agent)::text::text AS min_v, max(user_agent)::text::text AS max_v, NULL::text AS sum_v FROM auth.login_history;
-- auth.usage_log
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM auth.usage_log UNION ALL
SELECT 'user_id' AS col, count(*) AS n, count(user_id) AS n_not_null, min(user_id)::numeric::text AS min_v, max(user_id)::numeric::text AS max_v, sum(user_id)::text AS sum_v FROM auth.usage_log UNION ALL
SELECT 'action' AS col, count(*) AS n, count(action) AS n_not_null, min(action)::text::text AS min_v, max(action)::text::text AS max_v, NULL::text AS sum_v FROM auth.usage_log UNION ALL
SELECT 'page' AS col, count(*) AS n, count(page) AS n_not_null, min(page)::text::text AS min_v, max(page)::text::text AS max_v, NULL::text AS sum_v FROM auth.usage_log UNION ALL
SELECT 'timestamp' AS col, count(*) AS n, count(timestamp) AS n_not_null, min(timestamp)::timestamptz::text AS min_v, max(timestamp)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.usage_log UNION ALL
SELECT 'details_json' AS col, count(*) AS n, count(details_json) AS n_not_null, NULL::text AS min_v, NULL::text AS max_v, NULL::text AS sum_v FROM auth.usage_log;
-- auth.activation_codes
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'code' AS col, count(*) AS n, count(code) AS n_not_null, min(code)::text::text AS min_v, max(code)::text::text AS max_v, NULL::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'created_by' AS col, count(*) AS n, count(created_by) AS n_not_null, min(created_by)::numeric::text AS min_v, max(created_by)::numeric::text AS max_v, sum(created_by)::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'is_used' AS col, count(*) AS n, count(is_used) AS n_not_null, min(is_used::int)::int::text AS min_v, max(is_used::int)::int::text AS max_v, sum(is_used::int)::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'used_by' AS col, count(*) AS n, count(used_by) AS n_not_null, min(used_by)::numeric::text AS min_v, max(used_by)::numeric::text AS max_v, sum(used_by)::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'used_at' AS col, count(*) AS n, count(used_at) AS n_not_null, min(used_at)::timestamptz::text AS min_v, max(used_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'created_at' AS col, count(*) AS n, count(created_at) AS n_not_null, min(created_at)::timestamptz::text AS min_v, max(created_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.activation_codes UNION ALL
SELECT 'note' AS col, count(*) AS n, count(note) AS n_not_null, min(note)::text::text AS min_v, max(note)::text::text AS max_v, NULL::text AS sum_v FROM auth.activation_codes;
-- auth.registration_attempts
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM auth.registration_attempts UNION ALL
SELECT 'ip_address' AS col, count(*) AS n, count(ip_address) AS n_not_null, min(ip_address)::text::text AS min_v, max(ip_address)::text::text AS max_v, NULL::text AS sum_v FROM auth.registration_attempts UNION ALL
SELECT 'attempt_time' AS col, count(*) AS n, count(attempt_time) AS n_not_null, min(attempt_time)::timestamptz::text AS min_v, max(attempt_time)::timestamptz::text AS max_v, NULL::text AS sum_v FROM auth.registration_attempts;
-- qi_data.stock_history
SELECT 'code' AS col, count(*) AS n, count(code) AS n_not_null, min(code)::text::text AS min_v, max(code)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'open' AS col, count(*) AS n, count(open) AS n_not_null, min(open)::numeric::text AS min_v, max(open)::numeric::text AS max_v, sum(open)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'close' AS col, count(*) AS n, count(close) AS n_not_null, min(close)::numeric::text AS min_v, max(close)::numeric::text AS max_v, sum(close)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'high' AS col, count(*) AS n, count(high) AS n_not_null, min(high)::numeric::text AS min_v, max(high)::numeric::text AS max_v, sum(high)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'low' AS col, count(*) AS n, count(low) AS n_not_null, min(low)::numeric::text AS min_v, max(low)::numeric::text AS max_v, sum(low)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'volume' AS col, count(*) AS n, count(volume) AS n_not_null, min(volume)::numeric::text AS min_v, max(volume)::numeric::text AS max_v, sum(volume)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'amount' AS col, count(*) AS n, count(amount) AS n_not_null, min(amount)::numeric::text AS min_v, max(amount)::numeric::text AS max_v, sum(amount)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'pct_change' AS col, count(*) AS n, count(pct_change) AS n_not_null, min(pct_change)::numeric::text AS min_v, max(pct_change)::numeric::text AS max_v, sum(pct_change)::text AS sum_v FROM qi_data.stock_history UNION ALL
SELECT 'turnover' AS col, count(*) AS n, count(turnover) AS n_not_null, min(turnover)::numeric::text AS min_v, max(turnover)::numeric::text AS max_v, sum(turnover)::text AS sum_v FROM qi_data.stock_history;
-- qi_data.financials
SELECT 'code' AS col, count(*) AS n, count(code) AS n_not_null, min(code)::text::text AS min_v, max(code)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.financials UNION ALL
SELECT 'period' AS col, count(*) AS n, count(period) AS n_not_null, min(period)::date::text AS min_v, max(period)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.financials UNION ALL
SELECT 'metric_key' AS col, count(*) AS n, count(metric_key) AS n_not_null, min(metric_key)::text::text AS min_v, max(metric_key)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.financials UNION ALL
SELECT 'value' AS col, count(*) AS n, count(value) AS n_not_null, min(value)::numeric::text AS min_v, max(value)::numeric::text AS max_v, sum(value)::text AS sum_v FROM qi_data.financials UNION ALL
SELECT 'unit' AS col, count(*) AS n, count(unit) AS n_not_null, min(unit)::text::text AS min_v, max(unit)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.financials UNION ALL
SELECT 'source' AS col, count(*) AS n, count(source) AS n_not_null, min(source)::text::text AS min_v, max(source)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.financials UNION ALL
SELECT 'updated_at' AS col, count(*) AS n, count(updated_at) AS n_not_null, min(updated_at)::timestamptz::text AS min_v, max(updated_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.financials;
-- qi_data.predictions_log
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM qi_data.predictions_log UNION ALL
SELECT 'ts' AS col, count(*) AS n, count(ts) AS n_not_null, min(ts)::timestamptz::text AS min_v, max(ts)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.predictions_log UNION ALL
SELECT 'model_id' AS col, count(*) AS n, count(model_id) AS n_not_null, min(model_id)::text::text AS min_v, max(model_id)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.predictions_log UNION ALL
SELECT 'code' AS col, count(*) AS n, count(code) AS n_not_null, min(code)::text::text AS min_v, max(code)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.predictions_log UNION ALL
SELECT 'asof_date' AS col, count(*) AS n, count(asof_date) AS n_not_null, min(asof_date)::date::text AS min_v, max(asof_date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.predictions_log UNION ALL
SELECT 'pred_20d' AS col, count(*) AS n, count(pred_20d) AS n_not_null, min(pred_20d)::numeric::text AS min_v, max(pred_20d)::numeric::text AS max_v, sum(pred_20d)::text AS sum_v FROM qi_data.predictions_log;
-- qi_data.concept_board
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM qi_data.concept_board UNION ALL
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.concept_board UNION ALL
SELECT 'board_name' AS col, count(*) AS n, count(board_name) AS n_not_null, min(board_name)::text::text AS min_v, max(board_name)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.concept_board UNION ALL
SELECT 'change_pct' AS col, count(*) AS n, count(change_pct) AS n_not_null, min(change_pct)::numeric::text AS min_v, max(change_pct)::numeric::text AS max_v, sum(change_pct)::text AS sum_v FROM qi_data.concept_board UNION ALL
SELECT 'net_flow' AS col, count(*) AS n, count(net_flow) AS n_not_null, min(net_flow)::numeric::text AS min_v, max(net_flow)::numeric::text AS max_v, sum(net_flow)::text AS sum_v FROM qi_data.concept_board UNION ALL
SELECT 'lead_stock' AS col, count(*) AS n, count(lead_stock) AS n_not_null, min(lead_stock)::text::text AS min_v, max(lead_stock)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.concept_board;
-- qi_data.data_meta
SELECT 'table_name' AS col, count(*) AS n, count(table_name) AS n_not_null, min(table_name)::text::text AS min_v, max(table_name)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.data_meta UNION ALL
SELECT 'last_updated' AS col, count(*) AS n, count(last_updated) AS n_not_null, min(last_updated)::timestamptz::text AS min_v, max(last_updated)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.data_meta UNION ALL
SELECT 'row_count' AS col, count(*) AS n, count(row_count) AS n_not_null, min(row_count)::numeric::text AS min_v, max(row_count)::numeric::text AS max_v, sum(row_count)::text AS sum_v FROM qi_data.data_meta UNION ALL
SELECT 'source' AS col, count(*) AS n, count(source) AS n_not_null, min(source)::text::text AS min_v, max(source)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.data_meta;
-- qi_data.quality_log
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM qi_data.quality_log UNION ALL
SELECT 'ts' AS col, count(*) AS n, count(ts) AS n_not_null, min(ts)::timestamptz::text AS min_v, max(ts)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.quality_log UNION ALL
SELECT 'overall' AS col, count(*) AS n, count(overall) AS n_not_null, min(overall)::text::text AS min_v, max(overall)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.quality_log UNION ALL
SELECT 'details_json' AS col, count(*) AS n, count(details_json) AS n_not_null, NULL::text AS min_v, NULL::text AS max_v, NULL::text AS sum_v FROM qi_data.quality_log;
-- qi_data.stock_profile
SELECT 'code' AS col, count(*) AS n, count(code) AS n_not_null, min(code)::text::text AS min_v, max(code)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_profile UNION ALL
SELECT 'data_json' AS col, count(*) AS n, count(data_json) AS n_not_null, NULL::text AS min_v, NULL::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_profile UNION ALL
SELECT 'updated_at' AS col, count(*) AS n, count(updated_at) AS n_not_null, min(updated_at)::timestamptz::text AS min_v, max(updated_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_profile;
-- qi_data.stock_spot
SELECT 'code' AS col, count(*) AS n, count(code) AS n_not_null, min(code)::text::text AS min_v, max(code)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'name' AS col, count(*) AS n, count(name) AS n_not_null, min(name)::text::text AS min_v, max(name)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'latest_price' AS col, count(*) AS n, count(latest_price) AS n_not_null, min(latest_price)::numeric::text AS min_v, max(latest_price)::numeric::text AS max_v, sum(latest_price)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'change_pct' AS col, count(*) AS n, count(change_pct) AS n_not_null, min(change_pct)::numeric::text AS min_v, max(change_pct)::numeric::text AS max_v, sum(change_pct)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'pe_ttm' AS col, count(*) AS n, count(pe_ttm) AS n_not_null, min(pe_ttm)::numeric::text AS min_v, max(pe_ttm)::numeric::text AS max_v, sum(pe_ttm)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'pb' AS col, count(*) AS n, count(pb) AS n_not_null, min(pb)::numeric::text AS min_v, max(pb)::numeric::text AS max_v, sum(pb)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'total_mv' AS col, count(*) AS n, count(total_mv) AS n_not_null, min(total_mv)::numeric::text AS min_v, max(total_mv)::numeric::text AS max_v, sum(total_mv)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'turnover_rate' AS col, count(*) AS n, count(turnover_rate) AS n_not_null, min(turnover_rate)::numeric::text AS min_v, max(turnover_rate)::numeric::text AS max_v, sum(turnover_rate)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'amount' AS col, count(*) AS n, count(amount) AS n_not_null, min(amount)::numeric::text AS min_v, max(amount)::numeric::text AS max_v, sum(amount)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'change_pct_60d' AS col, count(*) AS n, count(change_pct_60d) AS n_not_null, min(change_pct_60d)::numeric::text AS min_v, max(change_pct_60d)::numeric::text AS max_v, sum(change_pct_60d)::text AS sum_v FROM qi_data.stock_spot UNION ALL
SELECT 'updated_at' AS col, count(*) AS n, count(updated_at) AS n_not_null, min(updated_at)::timestamptz::text AS min_v, max(updated_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.stock_spot;
-- qi_data.sector_flow
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM qi_data.sector_flow UNION ALL
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.sector_flow UNION ALL
SELECT 'sector_name' AS col, count(*) AS n, count(sector_name) AS n_not_null, min(sector_name)::text::text AS min_v, max(sector_name)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.sector_flow UNION ALL
SELECT 'change_pct' AS col, count(*) AS n, count(change_pct) AS n_not_null, min(change_pct)::numeric::text AS min_v, max(change_pct)::numeric::text AS max_v, sum(change_pct)::text AS sum_v FROM qi_data.sector_flow UNION ALL
SELECT 'net_flow' AS col, count(*) AS n, count(net_flow) AS n_not_null, min(net_flow)::numeric::text AS min_v, max(net_flow)::numeric::text AS max_v, sum(net_flow)::text AS sum_v FROM qi_data.sector_flow UNION ALL
SELECT 'lead_stock' AS col, count(*) AS n, count(lead_stock) AS n_not_null, min(lead_stock)::text::text AS min_v, max(lead_stock)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.sector_flow;
-- qi_data.macro_indices
SELECT 'id' AS col, count(*) AS n, count(id) AS n_not_null, min(id)::numeric::text AS min_v, max(id)::numeric::text AS max_v, sum(id)::text AS sum_v FROM qi_data.macro_indices UNION ALL
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.macro_indices UNION ALL
SELECT 'indicator_name' AS col, count(*) AS n, count(indicator_name) AS n_not_null, min(indicator_name)::text::text AS min_v, max(indicator_name)::text::text AS max_v, NULL::text AS sum_v FROM qi_data.macro_indices UNION ALL
SELECT 'value' AS col, count(*) AS n, count(value) AS n_not_null, min(value)::numeric::text AS min_v, max(value)::numeric::text AS max_v, sum(value)::text AS sum_v FROM qi_data.macro_indices;
-- qi_data.fund_flow
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.fund_flow UNION ALL
SELECT 'main_flow' AS col, count(*) AS n, count(main_flow) AS n_not_null, min(main_flow)::numeric::text AS min_v, max(main_flow)::numeric::text AS max_v, sum(main_flow)::text AS sum_v FROM qi_data.fund_flow UNION ALL
SELECT 'retail_flow' AS col, count(*) AS n, count(retail_flow) AS n_not_null, min(retail_flow)::numeric::text AS min_v, max(retail_flow)::numeric::text AS max_v, sum(retail_flow)::text AS sum_v FROM qi_data.fund_flow UNION ALL
SELECT 'north_flow' AS col, count(*) AS n, count(north_flow) AS n_not_null, min(north_flow)::numeric::text AS min_v, max(north_flow)::numeric::text AS max_v, sum(north_flow)::text AS sum_v FROM qi_data.fund_flow;
-- qi_data.margin_trading
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.margin_trading UNION ALL
SELECT 'buy_amount' AS col, count(*) AS n, count(buy_amount) AS n_not_null, min(buy_amount)::numeric::text AS min_v, max(buy_amount)::numeric::text AS max_v, sum(buy_amount)::text AS sum_v FROM qi_data.margin_trading UNION ALL
SELECT 'sell_amount' AS col, count(*) AS n, count(sell_amount) AS n_not_null, min(sell_amount)::numeric::text AS min_v, max(sell_amount)::numeric::text AS max_v, sum(sell_amount)::text AS sum_v FROM qi_data.margin_trading UNION ALL
SELECT 'balance' AS col, count(*) AS n, count(balance) AS n_not_null, min(balance)::numeric::text AS min_v, max(balance)::numeric::text AS max_v, sum(balance)::text AS sum_v FROM qi_data.margin_trading;
-- qi_data.northbound_flow
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.northbound_flow UNION ALL
SELECT 'net_flow' AS col, count(*) AS n, count(net_flow) AS n_not_null, min(net_flow)::numeric::text AS min_v, max(net_flow)::numeric::text AS max_v, sum(net_flow)::text AS sum_v FROM qi_data.northbound_flow UNION ALL
SELECT 'sh_flow' AS col, count(*) AS n, count(sh_flow) AS n_not_null, min(sh_flow)::numeric::text AS min_v, max(sh_flow)::numeric::text AS max_v, sum(sh_flow)::text AS sum_v FROM qi_data.northbound_flow UNION ALL
SELECT 'sz_flow' AS col, count(*) AS n, count(sz_flow) AS n_not_null, min(sz_flow)::numeric::text AS min_v, max(sz_flow)::numeric::text AS max_v, sum(sz_flow)::text AS sum_v FROM qi_data.northbound_flow;
-- qi_data.market_breadth
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.market_breadth UNION ALL
SELECT 'limit_up' AS col, count(*) AS n, count(limit_up) AS n_not_null, min(limit_up)::numeric::text AS min_v, max(limit_up)::numeric::text AS max_v, sum(limit_up)::text AS sum_v FROM qi_data.market_breadth UNION ALL
SELECT 'limit_down' AS col, count(*) AS n, count(limit_down) AS n_not_null, min(limit_down)::numeric::text AS min_v, max(limit_down)::numeric::text AS max_v, sum(limit_down)::text AS sum_v FROM qi_data.market_breadth UNION ALL
SELECT 'up_count' AS col, count(*) AS n, count(up_count) AS n_not_null, min(up_count)::numeric::text AS min_v, max(up_count)::numeric::text AS max_v, sum(up_count)::text AS sum_v FROM qi_data.market_breadth UNION ALL
SELECT 'down_count' AS col, count(*) AS n, count(down_count) AS n_not_null, min(down_count)::numeric::text AS min_v, max(down_count)::numeric::text AS max_v, sum(down_count)::text AS sum_v FROM qi_data.market_breadth UNION ALL
SELECT 'flat_count' AS col, count(*) AS n, count(flat_count) AS n_not_null, min(flat_count)::numeric::text AS min_v, max(flat_count)::numeric::text AS max_v, sum(flat_count)::text AS sum_v FROM qi_data.market_breadth UNION ALL
SELECT 'total' AS col, count(*) AS n, count(total) AS n_not_null, min(total)::numeric::text AS min_v, max(total)::numeric::text AS max_v, sum(total)::text AS sum_v FROM qi_data.market_breadth;
-- qi_data.macro_snapshot
SELECT 'date' AS col, count(*) AS n, count(date) AS n_not_null, min(date)::date::text AS min_v, max(date)::date::text AS max_v, NULL::text AS sum_v FROM qi_data.macro_snapshot UNION ALL
SELECT 'data_json' AS col, count(*) AS n, count(data_json) AS n_not_null, NULL::text AS min_v, NULL::text AS max_v, NULL::text AS sum_v FROM qi_data.macro_snapshot UNION ALL
SELECT 'updated_at' AS col, count(*) AS n, count(updated_at) AS n_not_null, min(updated_at)::timestamptz::text AS min_v, max(updated_at)::timestamptz::text AS max_v, NULL::text AS sum_v FROM qi_data.macro_snapshot;
-- §3 结构不变量 -----------------------------------------------------------------------
-- 3.1 predictions_log 幂等键唯一（应为 0）
SELECT count(*) - count(DISTINCT (model_id, asof_date, code)) AS predictions_dup_groups
FROM qi_data.predictions_log;

-- 3.2 FK 孤儿行（应为 0；SQLite 时代 FK 声明未启用，现在由数据库保证）
SELECT (SELECT count(*) FROM auth.login_history l LEFT JOIN auth.users u ON u.id = l.user_id WHERE u.id IS NULL) AS login_orphans,
       (SELECT count(*) FROM auth.usage_log   l LEFT JOIN auth.users u ON u.id = l.user_id WHERE u.id IS NULL) AS usage_orphans;

-- 3.3 IDENTITY 序列已越过历史最大 id（seq_last_value 应 >= max_id）
SELECT 'predictions_log' AS tbl, (SELECT last_value FROM qi_data.predictions_log_id_seq) AS seq_last_value,
       (SELECT max(id) FROM qi_data.predictions_log) AS max_id;

-- §4 data_meta.row_count ↔ 实际行数（row_count 与 actual 应相等） ---------------------------
SELECT m.table_name, m.row_count, CASE m.table_name
         WHEN 'stock_history' THEN (SELECT count(*) FROM qi_data.stock_history)
         WHEN 'concept_board' THEN (SELECT count(*) FROM qi_data.concept_board) END AS actual
FROM qi_data.data_meta m ORDER BY 1;
