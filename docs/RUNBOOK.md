# 保税仓拆拼箱规程对话问答运行与验收手册

## 1. 本地直接运行（零装包）

```bash
PYTHONPATH=src python3 -m customsfaq init-db --force
PYTHONPATH=src python3 -m customsfaq status
PYTHONPATH=src python3 -m customsfaq ask-customs --query "拼箱掏箱单 拆箱申报时限" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m customsfaq demo-dirty
```

## 2. 本地测试验证

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

### 2.1 公告修订期信任衰减/熔断/条款级回执验收

```bash
PYTHONPATH=src python3 -m customsfaq init-db --force
PYTHONPATH=src python3 -m customsfaq demo-revision
PYTHONPATH=src python3 -m unittest tests.test_trust_revision_scenario -v
```

人工分步核验（默认库或 `CUSTOMSFAQ_DB_PATH` 指定独立库）：

```bash
# 基线：10:00 查询，未来低信任读数被截断，CST-1301 居首且引文偏移可回溯
PYTHONPATH=src python3 -m customsfaq ask-customs \
  --query "拼箱掏箱单 拆箱申报时限" --at "2026-12-02T10:00:00Z" \
  --zone "洋山保税区" --user-id broker-01
# 修订期：20:05 查询，0.15 低信任读数已生效 -> breaker_tripped=true、experiment_arm=control，
# cited_passages 仅 CST-1302，CST-1301 出现在 pending_verification
PYTHONPATH=src python3 -m customsfaq ask-customs \
  --query "拼箱掏箱单 拆箱申报时限" --at "2026-12-02T20:05:00Z" \
  --zone "洋山保税区" --user-id broker-01
```

回执条款级失效通过 HTTP 或 `verify-receipt` 核验：补录 CST-1301 遥测后，引用 CST-1301 的回执 `GET /api/v1/receipts/<id>` 返回 409 且 `reason_code=CST_TELEMETRY_CLAUSE_REVISED`、`stale_clauses=["CST-1301"]`；只引用 CST-1305 的回执仍返回 200 `valid=true`。

## 3. 容器化启动与重启持久化检查

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18252/healthz
curl -s http://127.0.0.1:18252/routes
docker compose restart
curl -s http://127.0.0.1:18252/api/v1/editions
docker compose down -v --remove-orphans
```

## 4. 常见问题排查

- **409 冲突（目录发布或回滚失败）**：先请求 `GET /api/v1/editions` 获取最新 `catalog` 世代号，再填入 `expected_generation`。
- **409 陈旧回执（反馈被拒）**：词典、目录、禁售约束或遥测读数之一发生过更新，需重新调用 `/api/v1/answers` 获取新回执。
- **SQLite 路径覆盖**：通过环境变量 `CUSTOMSFAQ_DB_PATH` 或命令行 `--db` 指定独立数据文件路径。
