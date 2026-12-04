# 保税仓拆拼箱规程对话问答接口与数据契约规范

## 1. 服务定位

- **包名**：`customsfaq`
- **使用角色**：保税区关务审单专员
- **主业务对象**：保税仓拆拼箱操作规范与海关公告片段
- **主业务结果**：经租户角色权限校验并附逐字引文的规程答复
- **核心指标字段**：`clause_trust_score`（标准单位 `score`，兼容辅助单位 `pct`，换算倍率 `0.01`）
- **业务分区字段**：`bonded_zone`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `cst_edition_ledger` | 四维世代台账（lexicon/catalog/restriction/telemetry） | `PRIMARY KEY (cst_domain_slot)` |
| `cst_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (cst_rule_id)` |
| `cst_active_clauses` | 在线主目录记录 | `PRIMARY KEY (clause_id)` |
| `cst_staged_clauses` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (cst_batch_id, clause_id)` |
| `cst_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (cst_generation)` |
| `cst_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (clause_id, cst_win_start)` |
| `cst_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水 | 索引 `(clause_id, cst_sampled_at)` |
| `cst_issued_receipts` | 已签发回执与四维世代摘要台账 | `PRIMARY KEY (cst_receipt_id)` |
| `cst_runtime_state` | 授权凭据、Schema 版本与熔断开关状态 | `PRIMARY KEY (cst_state_key)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/answers` → `200 OK`：执行主查询，返回 `cited_passages`、词典解析、可见性决策、召回轨迹、遥测摘要、信任衰减/适用条件标注、熔断策略、`pending_verification` 待核实事项及绑定世代的 `receipt`。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：校验 `expected_generation` 乐观锁后签发新世代。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代；遥测补录同时登记条款级水位 `cst_tel_clause_watermark`。
- `POST /api/v1/breaker/trip` / `POST /api/v1/breaker/reset` → `200 OK`：持久化人工熔断开关。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `409 Conflict`（世代已漂移或所引条文补录低信任读数） / `404 Not Found`。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `409 Conflict`（陈旧/条款级失效回执拦截）。

## 3.1 公告修订期信任衰减与熔断契约（trust-revision）

- **双时点截断**：遥测读数仅当 `sampled_at <= evaluated_at` 且 `ingested_at <= evaluated_at` 时参与信号包；晚于查询时刻采样或入库的读数一律不进入排序与熔断判定（`cst_resolve_point_in_time_signals` / `cst_point_in_time_readings`）。
- **时间衰减排序**：每条信号按采样年龄以 24h 半衰期计算 `decay_factor = 2^(-age_h/24)`，有效信任 `effective_trust = canonical_value * decay_factor`；重排综合分融合 BM25 归一化（0.45）、RRF 归一化（0.20）、目录基线分（0.15）与衰减信任（0.20），输出 `final_score`、`calibrated_prob` 与 `trust` 块。
- **适用条件核对**：每个引文条目输出 `applicability.{applicable,zone_match,window_valid,condition_gaps}`，缺口码为 `CST_COND_ZONE_MISMATCH` / `CST_COND_WINDOW_OUTSIDE` / `CST_COND_NOT_AUTHORIZED`；`disposition_class` 取 `direct` / `conditional_supplement` / `held_pending`。
- **逐字引文可核验**：`citation.quote` 必须等于条文正文 `passage[start:end]`，并以 `citation.verifiable=true` 回传；种子装载时保留顶层 `passage` / `tenant` / `roles` 等元数据。
- **熔断判定**：人工开关（`cst_experiment_breaker`）、SRM/失败率护栏 `guardrail.breached`、候选首选条文实测信任 ≤ `CST_LOW_TRUST_FLOOR=0.30`（`CST_TRUST_COLLAPSE:<clause>`）三者任一成立即 `breaker_tripped=true`，`breaker_trigger` 分别为 `persisted_breaker_switch` / `srm_guardrail` / `clause_trust_collapse`，实验臂强制回落 `control`。
- **熔断答复策略**：`answer_policy=BREAKER_CITATION_ONLY`、`outcome_code=CST_BREAKER_CITATION_ONLY`（无安全引文时为 `CST_BREAKER_NO_CITABLE_DISPOSITION`）；`cited_passages` 只保留引文可核验且适用条件接得上的 `direct` 处置；信任骤降与条件不接的条文进入 `pending_verification`（含原因码与可核验引文），答复正文不再断言其处置。常规策略为 `FULL_GROUNDED`，返回全部可核验引文。
- **条款级回执失效**：核验时词典/目录/限制世代漂移仍整单 `CST_STALE_EDITION_MISMATCH`；遥测世代漂移仅在回执 `item_ids` 中存在条款水位 `watermark[clause] > bound.telemetry` 的条文时判失效，原因码 `CST_TELEMETRY_CLAUSE_REVISED`，`mismatched_slots=["telemetry"]` 且 `stale_clauses` 列出受影响条文；未引用变更条文的回执返回 `CST_RECEIPT_VALID`（HTTP 200，反馈照常受理）。水位持久化于 `cst_runtime_state`，重启可回读。

## 4. CLI 子命令约定

- `python3 -m customsfaq init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m customsfaq status`：打印当前数据库状态与四维世代。
- `python3 -m customsfaq ask-customs --query "..." [--at ...] [--zone ...]`：执行单次查询并输出结构化 JSON。
- `python3 -m customsfaq demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m customsfaq demo-revision`：一键演练公告修订期全链路（10:00 基线可核验答复 → 20:05 低信任读数生效触发熔断引文-only → 跨区备选适用条件缺口 → 补录低信任读数后引用 CST-1301 的回执 409、引用 CST-1305 的回执仍 200）。
- `python3 -m customsfaq stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移。
