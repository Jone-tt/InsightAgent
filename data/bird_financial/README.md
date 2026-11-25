# BIRD financial 权威评测数据

本目录用于保存 BIRD `financial` 子集的原始 SQLite 数据库和导入记录。数据不进入在线 API 的依赖图。

1. 从 BIRD 官方数据发布页取得 `financial` 子集的 `financial.sqlite`。
2. 将文件保存为 `data/bird_financial/raw/financial.sqlite`。
3. 运行：

   ```bash
   bash scripts/load_bird_financial.sh data/bird_financial/raw/financial.sqlite
   ```

加载器会在 PostgreSQL 的独立 `bird_financial` Schema 中重建表、主键、外键与真实数据，并仅向 `agent_readonly` 授予 `USAGE`/`SELECT`。重复导入时使用 `--replace` 显式替换该评测 Schema 中的表。
