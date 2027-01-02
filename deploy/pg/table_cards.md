# QuantInsight Pro · Data 域表卡（自动生成）

> 生成器 v1（QI-DL-063）· 生成时间 2027-01-02T12:41:40Z · PostgreSQL 17.12 on x86_64-pc-linux-musl, compiled by gcc (Alpine 15.2.0) 15.2.0, 64-bit
>
> **勿手改**：由 `deploy/pg/06_table_cards.py` 从活库 `information_schema` + `pg_description` 生成；COMMENT 的权威来源在 `deploy/pg/01_schema.sql`（§3.9）。行数/最近刷新为生成时快照。

## schema：qi_data（15 表）

### qi_data.concept_board — 概念板块资金流

| 属性 | 值 |
|---|---|
| 行数（生成时） | 103 |
| 主键 | `id` |
| 最近刷新 | 2027-01-02 19:28:55+08（row_count=103，source=em） |
| 上游 | 概念板块源（先删后写） |
| 更新通道 | repo.upsert_concept_board |
| 消费方 | 概念板块页 |
| 用途（表注释） | 概念板块资金流（先删后写） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  | 自增主键（IDENTITY） |
| `date` | date |  |  | 交易日 |
| `board_name` | text |  |  | 概念板块名称 |
| `change_pct` | double precision | ✓ |  | 板块涨跌幅（%） |
| `net_flow` | double precision | ✓ |  | 板块主力净流入（元） |
| `lead_stock` | text | ✓ |  | 领涨股 |

#### 索引（PK 除外）

- `idx_concept_board_date`：`CREATE INDEX idx_concept_board_date ON qi_data.concept_board USING btree (date)`

### qi_data.data_meta — 表级刷新指纹

| 属性 | 值 |
|---|---|
| 行数（生成时） | 10 |
| 主键 | `table_name` |
| 上游 | 各 upsert 通道刷新后写指纹（table_name 主键） |
| 更新通道 | repo.set_meta / set_meta_if_fresher |
| 消费方 | SQLite parquet 缓存命中判定; 03_verify 对账; 表卡行数快照 |
| 用途（表注释） | 表级刷新指纹（table_name 主键；last_updated+row_count 是 SQLite parquet 缓存命中判定与对账的依据） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `table_name` | text |  |  | 业务表名（不带 schema 前缀） |
| `last_updated` | timestamp with time zone | ✓ |  | 最近刷新时间 |
| `row_count` | integer | ✓ |  | 刷新时行数 |
| `source` | text | ✓ |  | 刷新通道标识 |

### qi_data.financials — 财务指标长表

| 属性 | 值 |
|---|---|
| 行数（生成时） | 4,682 |
| 主键 | `code, period, metric_key` |
| 上游 | akshare stock_financial_abstract（scripts/build_financials.py / qveris） |
| 更新通道 | repo.upsert_financials（UPSERT (code,period,metric_key)） |
| 消费方 | ml/features._financial_factors（披露 90 天滞后 merge_asof 防前视）; scan_financials → 特征内容哈希 financials_sha256; 资料页 |
| 用途（表注释） | 财务指标长表（PK(code,period,metric_key)；特征工程按披露时点 90 天滞后对齐防前视） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `code` | text |  |  | 6 位证券代码 |
| `period` | date |  |  | 报告期（date，如 2024-12-31） |
| `metric_key` | text |  |  | 指标键（revenue/net_profit_parent/gross_margin 等，与源 abstract 同名小写） |
| `value` | double precision | ✓ |  | 指标值（13 位有效数字(元)+6dp(%) 混合：float8 与源 REAL 逐位一致） |
| `unit` | text |  | `'元'::text` | 单位（默认 元） |
| `source` | text |  | `'akshare.stock_financial_abstract'::text` | 来源（默认 akshare.stock_financial_abstract） |
| `updated_at` | timestamp with time zone | ✓ |  | 更新时间 |

### qi_data.fund_flow — 大盘资金流

| 属性 | 值 |
|---|---|
| 行数（生成时） | 122 |
| 主键 | `date` |
| 最近刷新 | 2027-01-02 19:10:15+08（row_count=122，source=akshare） |
| 上游 | akshare stock_market_fund_flow（按列名取 主力/中单/小单，前 5 列是指数价格） |
| 更新通道 | repo.upsert_fund_flow（UPSERT；归一去重） |
| 消费方 | 大盘资金流页 |
| 用途（表注释） | 大盘资金流（主力/中单+小单/北向按日；列名构造见 refresh_frames.build_fund_flow_dict，源前 5 列是指数价格须按列名取） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `date` | date |  |  | 交易日 |
| `main_flow` | double precision | ✓ |  | 主力净流入（元） |
| `retail_flow` | double precision | ✓ |  | 中小单净流入合计（元） |
| `north_flow` | double precision | ✓ |  | 北向净流入（元；未合成时 NULL） |

### qi_data.macro_indices — 宏观指标时间序列

| 属性 | 值 |
|---|---|
| 行数（生成时） | 62 |
| 主键 | `id` |
| 唯一键 | `UNIQUE (date, indicator_name)` |
| 最近刷新 | 2027-01-02 19:10:15+08（row_count=62，source=akshare） |
| 上游 | akshare 宏观 bundle（PMI/CPI/… 长表化） |
| 更新通道 | repo.upsert_macro_indices（ON CONFLICT (date,indicator_name)；归一去重） |
| 消费方 | 宏观景气领先指标图; 另类数据仪表盘 |
| 用途（表注释） | 宏观指标时间序列（长表：一行=一个指标×一日；UNIQUE(date,indicator_name) 支撑 ON CONFLICT） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  | 自增主键（IDENTITY） |
| `date` | date |  |  | 指标日期 |
| `indicator_name` | text |  |  | 指标名（中文，与 akshare 宏观 bundle 同名） |
| `value` | double precision | ✓ |  | 指标值（未发布的今值落 NULL） |

#### 索引（PK 除外）

- `macro_indices_uniq`：`CREATE UNIQUE INDEX macro_indices_uniq ON qi_data.macro_indices USING btree (date, indicator_name)`

### qi_data.macro_snapshot — 宏观指标当日全量快照

| 属性 | 值 |
|---|---|
| 行数（生成时） | 4 |
| 主键 | `date` |
| 最近刷新 | 2027-01-02 19:28:55+08（row_count=4，source=akshare） |
| 上游 | akshare 宏观 bundle 当日快照（NaN 递归转 NULL 后 json 落库） |
| 更新通道 | repo.upsert_macro_snapshot（UPSERT） |
| 消费方 | 另类数据仪表盘 render_macro_snapshot_cards |
| 用途（表注释） | 宏观指标当日全量快照（json 保留键序；akshare 宏观未发布值为 NaN，写库前递归转 NULL） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `date` | date |  |  | 快照日期 |
| `data_json` | json | ✓ |  | 快照 JSON（展示型文档） |
| `updated_at` | timestamp with time zone | ✓ |  | 更新时间 |

### qi_data.margin_trading — 沪深两融余额

| 属性 | 值 |
|---|---|
| 行数（生成时） | 45 |
| 主键 | `date` |
| 最近刷新 | 2027-01-02 19:10:15+08（row_count=45，source=akshare） |
| 上游 | akshare stock_margin_sse（无偿还额列，由余额差反推 build_margin_frame） |
| 更新通道 | repo.upsert_margin_trading（UPSERT） |
| 消费方 | 两融页 |
| 用途（表注释） | 沪深两融余额（融资偿还额由余额差反推：昨余额+买入-今余额，源 SSE 无偿还额列） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `date` | date |  |  | 信用交易日期（源 YYYYMMDD 已归一） |
| `buy_amount` | double precision | ✓ |  | 融资买入额（元） |
| `sell_amount` | double precision | ✓ |  | 融资偿还额（元，反推） |
| `balance` | double precision | ✓ |  | 融资融券余额（元） |

### qi_data.market_breadth — 市场宽度

| 属性 | 值 |
|---|---|
| 行数（生成时） | 4 |
| 主键 | `date` |
| 最近刷新 | 2027-01-02 19:28:55+08（row_count=4，source=computed） |
| 上游 | stock_spot 真实计算（涨跌/平/涨跌停家数），非外部源 |
| 更新通道 | repo.upsert_market_breadth（UPSERT） |
| 消费方 | 市场情绪仪表盘 |
| 用途（表注释） | 市场宽度（涨跌家数/涨跌停，由 stock_spot 真实计算，非外部源） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `date` | date |  |  | 交易日 |
| `limit_up` | integer | ✓ |  | 涨停家数 |
| `limit_down` | integer | ✓ |  | 跌停家数 |
| `up_count` | integer | ✓ |  | 上涨家数 |
| `down_count` | integer | ✓ |  | 下跌家数 |
| `flat_count` | integer | ✓ |  | 平盘家数 |
| `total` | integer | ✓ |  | 合计家数 |

### qi_data.northbound_flow — 北向资金

| 属性 | 值 |
|---|---|
| 行数（生成时） | 2,268 |
| 主键 | `date` |
| 最近刷新 | 2027-01-02 19:10:15+08（row_count=2268，source=akshare） |
| 上游 | akshare stock_hsgt_hist_em（沪+深 当日成交净买额合成）; refresh_frames.build_northbound_frame |
| 更新通道 | repo.upsert_northbound_flow（ON CONFLICT DO NOTHING 追加；全空行不落库） |
| 消费方 | 资金流页; 另类数据仪表盘 |
| 用途（表注释） | 北向资金（沪/深股通成交净买额按日合成；ON CONFLICT DO NOTHING 追加语义，qi_app 无 DELETE 权限；2024-08-16 起披露口径变化，净买额止于该日） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `date` | date |  |  | 披露日期 |
| `net_flow` | double precision | ✓ |  | 北向净流入合计（元） |
| `sh_flow` | double precision | ✓ |  | 沪股通净流入（元） |
| `sz_flow` | double precision | ✓ |  | 深股通净流入（元） |

### qi_data.predictions_log — 模型预测流水

| 属性 | 值 |
|---|---|
| 行数（生成时） | 800 |
| 主键 | `id` |
| 唯一键 | `UNIQUE (model_id, asof_date, code)` |
| 上游 | ml/train 产物 + ml/monitor 渲染（UNIQUE(model_id,asof_date,code) 幂等） |
| 更新通道 | repo.insert_predictions（幂等键，重复渲染不翻倍） |
| 消费方 | 预测展示页; 回测/归因 |
| 用途（表注释） | 模型预测流水（UNIQUE(model_id,asof_date,code) 幂等键：重复渲染不翻倍；曾遭越权删除 ~16 万行，qi_app 无 DELETE 权限） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  | 自增主键（IDENTITY） |
| `ts` | timestamp with time zone |  |  | 写入时间 |
| `model_id` | text |  |  | 模型标识（models/ 下产物 id） |
| `code` | text |  |  | 6 位证券代码 |
| `asof_date` | date |  |  | 预测基准日 |
| `pred_20d` | double precision | ✓ |  | 20 日前瞻预测收益（完整 float64，禁止 real/numeric(p,s)） |

#### 索引（PK 除外）

- `idx_predictions_log_code`：`CREATE INDEX idx_predictions_log_code ON qi_data.predictions_log USING btree (code, asof_date)`
- `predictions_log_uniq`：`CREATE UNIQUE INDEX predictions_log_uniq ON qi_data.predictions_log USING btree (model_id, asof_date, code)`

### qi_data.quality_log — 数据质量门禁结论

| 属性 | 值 |
|---|---|
| 行数（生成时） | 7 |
| 主键 | `id` |
| 上游 | scripts/data_quality.py 门禁结论 |
| 更新通道 | repo.insert_quality_log（append） |
| 消费方 | 质检页; production_check |
| 用途（表注释） | 数据质量门禁结论（PASS/WARN/FAIL + 明细 jsonb；append 增量） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  | 自增主键（IDENTITY） |
| `ts` | timestamp with time zone |  |  | 质检时间 |
| `overall` | text |  |  | 总体结论（PASS/WARN/FAIL） |
| `details_json` | jsonb | ✓ |  | 逐项明细（jsonb） |

### qi_data.sector_flow — 行业板块资金流

| 属性 | 值 |
|---|---|
| 行数（生成时） | 95 |
| 主键 | `id` |
| 最近刷新 | 2027-01-02 19:28:55+08（row_count=95，source=akshare） |
| 上游 | 东财 stock_board_industry_name_em → 同花顺 stock_fund_flow_industry → stock_sector_spot（三级兜底链） |
| 更新通道 | repo.upsert_sector_flow（先删后写） |
| 消费方 | 板块资金流页 |
| 用途（表注释） | 行业板块资金流（东财→同花顺 stock_fund_flow_industry→stock_sector_spot 三级兜底链；先删后写） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  | 自增主键（IDENTITY） |
| `date` | date |  |  | 交易日 |
| `sector_name` | text |  |  | 板块名称（中文，来自源；列映射见 repo 层） |
| `change_pct` | double precision | ✓ |  | 板块涨跌幅（%） |
| `net_flow` | double precision | ✓ |  | 板块主力净流入（元） |
| `lead_stock` | text | ✓ |  | 领涨股 |

#### 索引（PK 除外）

- `idx_sector_flow_date`：`CREATE INDEX idx_sector_flow_date ON qi_data.sector_flow USING btree (date)`

### qi_data.stock_history — A股日线行情

| 属性 | 值 |
|---|---|
| 行数（生成时） | 194,146 |
| 主键 | `code, date` |
| 最近刷新 | 2027-01-02 19:28:55+08（row_count=194146，source=akshare） |
| 上游 | akshare/QVeris 兜底; refresh_data.step1(交易日线); qi_etl 全量替换 |
| 更新通道 | repo.upsert_stock_history（UPSERT，ON CONFLICT (code,date)） |
| 消费方 | ml/features.build_from_inputs（特征矩阵，经 parquet 缓存/scan_history）; app K线/行情页; refresh_data._ensure_stock_spot_from_history（spot 回填兜底）; market_breadth 计算 |
| 用途（表注释） | A股日线行情（列序严格镜像源表；PK(code,date)；特征工程全表扫走 parquet 缓存/PG scan_history，勿逐码查询） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `code` | text |  |  | 6 位证券代码（text 保留前导零，禁止 integer 化） |
| `date` | date |  |  | 交易日（date） |
| `open` | double precision | ✓ |  | 开盘价（元） |
| `close` | double precision | ✓ |  | 收盘价（元） |
| `high` | double precision | ✓ |  | 最高价（元） |
| `low` | double precision | ✓ |  | 最低价（元） |
| `volume` | bigint | ✓ |  | 成交量（手，整数值 bigint） |
| `amount` | double precision | ✓ |  | 成交额（元） |
| `pct_change` | double precision | ✓ |  | 涨跌幅（%，百分数单位与源一致） |
| `turnover` | double precision | ✓ |  | 换手率（%） |

#### 索引（PK 除外）

- `idx_stock_history_date`：`CREATE INDEX idx_stock_history_date ON qi_data.stock_history USING btree (date)`

### qi_data.stock_profile — 个股展示型资料文档

| 属性 | 值 |
|---|---|
| 行数（生成时） | 2 |
| 主键 | `code` |
| 上游 | 展示型资料文档（SQLite 时代产物，随迁移） |
| 更新通道 | repo.upsert_stock_profile |
| 消费方 | 个股资料页（json 键序逐字保留） |
| 用途（表注释） | 个股展示型资料文档（json 保留键序，jsonb 会打乱渲染顺序） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `code` | text |  |  | 6 位证券代码 |
| `data_json` | json | ✓ |  | 资料 JSON（展示型文档，逐字保留键序） |
| `updated_at` | timestamp with time zone | ✓ |  | 更新时间 |

### qi_data.stock_spot — A股实时快照

| 属性 | 值 |
|---|---|
| 行数（生成时） | 2 |
| 主键 | `code` |
| 最近刷新 | 2027-01-02 19:28:55+08（row_count=2，source=eastmoney） |
| 上游 | 东财 push2 直连 / akshare spot（代理断连时 QVeris 兜底）; stock_history 尾行回填 |
| 更新通道 | repo.upsert_stock_spot（UPSERT） |
| 消费方 | app 行情看板; market_breadth 真实计算; qveris_source 排序取 top_n |
| 用途（表注释） | A股实时快照（每交易日收盘刷新；spot 缺失时由 stock_history 尾行回填兜底） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `code` | text |  |  | 6 位证券代码 |
| `name` | text | ✓ |  | 证券简称 |
| `latest_price` | double precision | ✓ |  | 最新价（元） |
| `change_pct` | double precision | ✓ |  | 当日涨跌幅（%） |
| `pe_ttm` | double precision | ✓ |  | 市盈率 TTM |
| `pb` | double precision | ✓ |  | 市净率 |
| `total_mv` | double precision | ✓ |  | 总市值（元） |
| `turnover_rate` | double precision | ✓ |  | 换手率（%） |
| `amount` | double precision | ✓ |  | 成交额（元） |
| `change_pct_60d` | double precision | ✓ |  | 60 日涨跌幅（%） |
| `updated_at` | timestamp with time zone | ✓ |  | 快照时间 |

## schema：auth（5 表）

### auth.activation_codes — 试用/激活码

| 属性 | 值 |
|---|---|
| 行数（生成时） | 0 |
| 主键 | `id` |
| 唯一键 | `UNIQUE (code)` |
| 外键 | `FOREIGN KEY (used_by) REFERENCES auth.users(id) ON DELETE SET NULL`; `FOREIGN KEY (created_by) REFERENCES auth.users(id) ON DELETE SET NULL` |
| 上游 | 管理员生成 |
| 更新通道 | INSERT/UPDATE 核销 |
| 消费方 | 试用开通 |
| 用途（表注释） | 试用/激活码（唯一 code；核销记录 used_by/used_at） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  |  |
| `code` | text |  |  |  |
| `created_by` | bigint | ✓ |  |  |
| `is_used` | boolean |  | `false` |  |
| `used_by` | bigint | ✓ |  |  |
| `used_at` | timestamp with time zone | ✓ |  |  |
| `created_at` | timestamp with time zone |  |  |  |
| `note` | text | ✓ |  |  |

#### 索引（PK 除外）

- `activation_codes_code_uniq`：`CREATE UNIQUE INDEX activation_codes_code_uniq ON auth.activation_codes USING btree (code)`

### auth.login_history — 登录历史

| 属性 | 值 |
|---|---|
| 行数（生成时） | 144 |
| 主键 | `id` |
| 外键 | `FOREIGN KEY (user_id) REFERENCES auth.users(id) ON DELETE RESTRICT` |
| 上游 | 每次登录 |
| 更新通道 | INSERT only |
| 消费方 | 安全审计 |
| 用途（表注释） | 登录历史（append-only 语义，qi_app 只 INSERT） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  |  |
| `user_id` | bigint |  |  |  |
| `login_time` | timestamp with time zone |  |  |  |
| `ip_address` | text | ✓ |  |  |
| `user_agent` | text | ✓ |  |  |

#### 索引（PK 除外）

- `idx_login_history_user_time`：`CREATE INDEX idx_login_history_user_time ON auth.login_history USING btree (user_id, login_time)`

### auth.registration_attempts — 注册尝试风控流水

| 属性 | 值 |
|---|---|
| 行数（生成时） | 2 |
| 主键 | `id` |
| 上游 | 注册尝试 |
| 更新通道 | INSERT |
| 消费方 | IP 限流风控 |
| 用途（表注释） | 注册尝试风控流水（按 IP 限流依据） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  |  |
| `ip_address` | text |  |  |  |
| `attempt_time` | timestamp with time zone |  |  |  |

#### 索引（PK 除外）

- `idx_registration_attempts_ip_time`：`CREATE INDEX idx_registration_attempts_ip_time ON auth.registration_attempts USING btree (ip_address, attempt_time)`

### auth.usage_log — 功能使用流水

| 属性 | 值 |
|---|---|
| 行数（生成时） | 287 |
| 主键 | `id` |
| 外键 | `FOREIGN KEY (user_id) REFERENCES auth.users(id) ON DELETE RESTRICT` |
| 上游 | 功能调用埋点 |
| 更新通道 | INSERT only |
| 消费方 | 用量统计 |
| 用途（表注释） | 功能使用流水（append-only 语义，qi_app 只 INSERT） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  |  |
| `user_id` | bigint |  |  |  |
| `action` | text |  |  |  |
| `page` | text | ✓ |  |  |
| `timestamp` | timestamp with time zone |  |  |  |
| `details_json` | jsonb | ✓ |  |  |

#### 索引（PK 除外）

- `idx_usage_log_user_time`：`CREATE INDEX idx_usage_log_user_time ON auth.usage_log USING btree (user_id, "timestamp")`

### auth.users — 注册用户

| 属性 | 值 |
|---|---|
| 行数（生成时） | 10 |
| 主键 | `id` |
| 唯一键 | `UNIQUE (username)` |
| 上游 | 注册/试用激活流程 |
| 更新通道 | repo（软删 is_active=false） |
| 消费方 | 登录/权限/试用额度 |
| 用途（表注释） | 注册用户（只软删 is_active=false；硬删被 login_history/usage_log/audit FK RESTRICT 拦截） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  |  |
| `username` | text |  |  |  |
| `email` | text | ✓ |  |  |
| `password_hash` | text |  |  |  |
| `created_at` | timestamp with time zone |  |  |  |
| `is_admin` | boolean |  | `false` |  |
| `trial_used` | boolean |  | `false` |  |
| `trial_started_at` | timestamp with time zone | ✓ |  |  |
| `is_active` | boolean |  | `true` |  |

#### 索引（PK 除外）

- `users_username_uniq`：`CREATE UNIQUE INDEX users_username_uniq ON auth.users USING btree (username)`

## schema：audit（2 表）

### audit.audit_log — DataAgent 问答审计

| 属性 | 值 |
|---|---|
| 行数（生成时） | 1 |
| 主键 | `id` |
| 外键 | `FOREIGN KEY (user_id) REFERENCES auth.users(id) ON DELETE RESTRICT` |
| 上游 | DataAgent 问答 |
| 更新通道 | qi_audit_writer 列级 INSERT（append-only 触发器） |
| 消费方 | 回答页脚审计编号; 合规审计 |
| 用途（表注释） | DataAgent 问答审计（append-only：UPDATE/DELETE/TRUNCATE 被触发器拒绝；qi_audit_writer 列级 INSERT 无读权限） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `id` | bigint |  |  |  |
| `ts` | timestamp with time zone |  | `now()` |  |
| `user_id` | bigint | ✓ |  |  |
| `username` | text | ✓ |  |  |
| `session_id` | text | ✓ |  |  |
| `question` | text |  |  |  |
| `sql_text` | text | ✓ |  |  |
| `status` | text |  |  |  |
| `row_count` | integer |  | `0` |  |
| `truncated` | boolean |  | `false` |  |
| `result_sha256` | text | ✓ |  |  |
| `result_sample` | jsonb | ✓ |  |  |
| `latency_ms` | integer | ✓ |  |  |
| `error_msg` | text | ✓ |  |  |
| `app_version` | text | ✓ |  |  |

#### 索引（PK 除外）

- `idx_audit_log_ts`：`CREATE INDEX idx_audit_log_ts ON audit.audit_log USING btree (ts)`
- `idx_audit_log_user_time`：`CREATE INDEX idx_audit_log_user_time ON audit.audit_log USING btree (user_id, ts)`

### audit.event_log — 通用 AuditEvent 审计

| 属性 | 值 |
|---|---|
| 行数（生成时） | 22 |
| 主键 | `event_id` |
| 上游 | db/audit.py AuditEvent |
| 更新通道 | qi_audit_writer 列级 INSERT（append-only 触发器） |
| 消费方 | 通用事件审计 |
| 用途（表注释） | 通用 AuditEvent 审计（QI-DL-037，与 db/audit.py AuditEvent 列一一对应；append-only） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `event_id` | text |  |  |  |
| `ts` | timestamp with time zone |  | `now()` |  |
| `actor` | text | ✓ |  |  |
| `action` | text |  |  |  |
| `resource` | text | ✓ |  |  |
| `outcome` | text |  |  |  |
| `detail_json` | text |  | `'{}'::text` |  |
| `schema_v` | integer |  | `1` |  |

#### 索引（PK 除外）

- `event_log_pkey`：`CREATE UNIQUE INDEX event_log_pkey ON audit.event_log USING btree (event_id)`
- `idx_event_log_action_ts`：`CREATE INDEX idx_event_log_action_ts ON audit.event_log USING btree (action, ts)`
- `idx_event_log_ts`：`CREATE INDEX idx_event_log_ts ON audit.event_log USING btree (ts)`

## schema：app_state（1 表）

### app_state.documents — 运行期 JSON 文档

| 属性 | 值 |
|---|---|
| 行数（生成时） | 0 |
| 主键 | `namespace, doc_id` |
| 上游 | orders/tasks/alerts 运行期 JSON |
| 更新通道 | UPSERT (namespace,doc_id) |
| 消费方 | 运行期文档状态 |
| 用途（表注释） | 运行期 JSON 文档（namespace+doc_id 主键；orders/tasks/alerts 等；version 乐观并发） |

#### 列

| 列 | 类型 | 可空 | 默认 | 注释 |
|---|---|---|---|---|
| `namespace` | text |  |  |  |
| `doc_id` | text |  |  |  |
| `payload` | jsonb |  |  |  |
| `version` | bigint |  | `1` |  |
| `updated_at` | timestamp with time zone |  | `now()` |  |

#### 索引（PK 除外）

- `documents_pkey`：`CREATE UNIQUE INDEX documents_pkey ON app_state.documents USING btree (namespace, doc_id)`

