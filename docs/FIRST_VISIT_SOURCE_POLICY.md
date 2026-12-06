# 首诊来源治理策略 · 集团共享热度的角色裁定（M8 `first_visit_sourcing`）

- 策略版本：`fv-source-policy-2026.12.r1`（配置落点：`configs/vet_recall_policy.json` → `first_visit`）
- 实现：`src/pet_rx_recall/first_visit_sourcing/`（contracts / policy / state_store / reporting / service / scenario）
- 配套交付物：`exports/first_visit/首诊合规推荐清单_来源说明.md` 与三张处方 JSON、`first_visit_scenario_report.json`
- 回归测试：`tests/test_first_visit_sourcing.py`（14 个用例，含 HTTP、SQLite 重开、CLI 产物、纯策略边界）

## 1. 业务问题与两种朴素做法的失败模式

连锁宠物医院新院区 `CLINIC-NEW-01` 接入处方粮召回入口时，**院区 × 物种**维度尚无本院复购记录。此时有两种直觉做法，各自产生不可接受的后果：

| 朴素做法 | 后果 | 本次数据中的实证 |
| --- | --- | --- |
| 直接用集团共享热度补候选并参与排序 | 别院高频粮凭借跨院区热度被推到首屏，临床契合度被量纲淹没 | 兔肾衰查询下，集团热度第 1 的 `RX-LAG-DENTAL-01`（1280 件/41 院区）与查询**零病症词命中、营养余弦 0.166**；热度第 2 的 `RX-LAG-GI-FIBER-01`（980 件）临床综合分仅 0.17 |
| 只按临床证据排序 | 小物种（兔等异宠/小哺乳动物）目录薄、证据稀疏，首诊可选款数过少 | 兔肾衰查询按临床分级只有 3 个锚点（2 个 STRONG、1 个 MODERATE）；严格病症命中口径下更少 |

本策略的目标不是在“热度优先”和“纯临床”之间二选一，而是**为共享热度划定一个可审计的、受限的角色**，同时保证临床安全门、合规门与交付不可变性。

## 2. 系统裁定：共享热度在首诊中只能担任“受限覆盖补充信号”

裁定结论（由 `FirstVisitSourcePolicyConfig` 与 `policy.select_first_visit` 强制执行，非文案约定）：

1. **共享热度不是临床证据。** 热度信号（`group_shared_popularity`）与临床通道（`symptom_bm25`、`nutrient_semantic`）严格分离；临床分级只使用 BM25 原始分、命中文词与营养余弦，热度不进入临床分。
2. **临床锚点块不可被热度改写。** 临床分级为 `STRONG_CLINICAL` / `MODERATE_CLINICAL` 且通过 M3 批文、M4 疫区、M5 仓批门的候选构成 `CLINICAL_BACKBONE`，块内仅按 `(临床分级序, 临床分, M2 融合分, sku_id)` 排序；任何热度值都不参与该排序。
3. **热度只用于为“临床把握不足”的候选开补充轨。** 定级 `WEAK_CLINICAL_UNCERTAIN`（有至少一项临床痕迹但未达锚点线）的候选，只有在同时满足以下条件时才能以 `GROUP_POPULARITY_SUPPLEMENT` 角色入单：
   - 存在带来源版本的集团热度信号；
   - 综合临床分 ≥ `supplement_min_clinical_score`（默认 0.15）；
   - 补充席位 ≤ `max_supplement_slots`（默认 **2**）；
   - 补充款数占最终清单比例 ≤ `max_share_of_list`（默认 **0.4**），席位配额同时受占比公式
     `floor(max_share/(1-max_share) × 锚点数)` 与 `list_size_target − 锚点数` 约束；
   - 全部补充位在名次上**排在全部临床锚点之后**（结构性后置，而非分数软混合）；
   - 每条补充项强制 `vet_review_required=true` 并在来源说明中标注“临床不确定，须执业兽医复核”。
4. **零临床痕迹硬排除。** `NO_CLINICAL_TRACE`（无病症词命中且营养余弦 < `weak_min_nutrient_cosine=0.30`）的候选无论热度多高，一律以 `FV_EXCLUDE_POPULARITY_ONLY_NO_CLINICAL_TRACE` 进入筛查明细，不进入清单、不进入放行集。
5. **成熟后切换信号源。** 院区在某物种的本院复购达到成熟阈值后，**后续新处方**改用 `OWN_CLINIC_REPURCHASE` 模式：排序行为信号替换为本院复购亲和度（公式与 M1 复购通道同构：`log1p(本院累计件数) × (1 + 0.35 × 命中病症数)`，体重档匹配再乘 `1+weight_tier_bonus`），集团热度退出排序；临床痕迹硬门与合规门在两种模式下都不关闭。
6. **清单即不可变快照，重试幂等，对账不重复。** 每张处方以 `prescription_id` 为幂等键落 `prescription_recommendation_snapshots`；重试直接返回冻结载荷（`IDEMPOTENT_REPLAY` / `PRESCRIPTION_SNAPSHOT_HIT`），不再运行管线、不再写 M7 对账台账；每张首次交付的处方恰好产生一条 `fv-ledger-<prescription_id>` 对账记录（run_id 确定性，配合 `INSERT OR REPLACE` 与快照 `INSERT OR IGNORE` 双重防重）。
7. **迟到补录只作用于之后的新单。** 复购记录同时携带业务时间 `event_time` 与入库时间 `ingested_at`；模式判定与信号聚合只可见 `ingested_at ≤ 处方 submitted_at` 的记录。已交付快照不随补录更新（快照哈希与清单条目冻结）；补录后提交的新处方读取最新可见记录并可能切换模式。

## 3. 临床证据分级（确定性、可复算）

对物种目录内每个 SKU 计算：

- `bm25_raw` 与命中词 `matched`（复用 M1 `MultiChannelRetriever._bm25_score`，含体重档加成）；
- `nutrient_cosine`（查询目标营养向量 vs 目录营养向量）；
- `bm25_norm = bm25_raw / max(同查询物种内 bm25_raw)`；
- `clinical_score = clip(bm25_weight × bm25_norm + nutrient_weight × cosine, 0, 1)`，权重默认 0.5/0.5。

分级规则（阈值全部在策略配置中，可审计）：

| 分级 | 条件 | 在首诊清单中的待遇 |
| --- | --- | --- |
| `STRONG_CLINICAL` | 命中词 ≥ 2 且余弦 ≥ 0.65 | 临床锚点，按临床序排名 |
| `MODERATE_CLINICAL` | 命中词 ≥ 1 且余弦 ≥ 0.50 | 临床锚点，按临床序排名 |
| `WEAK_CLINICAL_UNCERTAIN` | 命中词 ≥ 1 或余弦 ≥ 0.30，但不满足上两级 | 仅可经 capped 补充轨（GROUP 模式）或本院复购轨（OWN 模式）入单，强制兽医复核标注 |
| `NO_CLINICAL_TRACE` | 以上皆不满足 | 硬排除，热度/复购均不能救回 |

## 4. 院区 × 物种成熟度切换

对 `(clinic_id, species)` 在处方提交时刻可见的本院记录聚合三个维度：

- `repurchase_events = Σ order_count`，阈值 `maturity_min_repurchase_events = 6`；
- `total_repurchase_count = Σ repurchase_count`，阈值 `maturity_min_total_count = 20`；
- `distinct_skus = COUNT(DISTINCT sku_id)`，阈值 `maturity_min_distinct_skus = 2`。

**三个维度同时满足**才判定成熟（避免单 SKU 大单或少量事件误触发切换）。判定结果写入 `SourceModeDecision`（含指标、阈值、可见记录数与记录集 SHA-256 `own_snapshot_hash`），随清单持久化。

样例数据的时间线：

- 种子台账 `clinic_repurchase_records.json`：`CLINIC-NEW-01` 的犬类已有 3 条记录（14 事件 / 41 件 / 3 SKU）→ 犬类直接是 `OWN_CLINIC_REPURCHASE`；兔类 0 条 → 首诊冷启动 `GROUP_SHARED_FIRST_VISIT`。
- 迟到补录 `clinic_repurchase_backfill_lagomorph.json`：4 条兔记录（业务时间 2026-11-18~11-28，**入库时间 2026-12-06T09:30Z**，批次 `BF-LAG-20261206-01`）→ 10:00 的新单 `RX-FV-20261206-RAB-002` 可见（20 事件 / 66 件 / 4 SKU），切换本院复购。

## 5. 来源说明（Provenance）契约

清单中每个 `RecommendedOffer` 携带 `evidence_sources` 结构化来源数组与一句中文 `source_note_zh`，来源类型固定为：

| source_type | 内容 |
| --- | --- |
| `clinical_symptom_bm25` | raw BM25、命中病症词及数量、解释 |
| `clinical_nutrient_semantic` | 营养余弦 |
| `group_shared_popularity` | 热度 epoch_id、窗口天数、来源平台、免责声明、复购/订单/覆盖院区/热度排名、在决策中的角色 |
| `own_clinic_repurchase` | 院区、累计件数/单数/记录数、来源批次、业务事件窗口、亲和度 |
| `compliance_gate` | M3 批文裁决与获胜 permit_id、是否需兽医处方、M4 疫区版本、M5 跨仓分配明细与守恒量 |

清单顶层另有 `mode_decision`、`popularity_epoch`、`input_state_hash`（策略哈希+请求+模式指标+可见记录 ID+热度/批文/疫区/复合版本哈希）、`snapshot_hash`（清单业务内容指纹）、`funnel`、`audit` 与 `source_statement_zh`；Markdown 交付物 `首诊合规推荐清单_来源说明.md` 据此渲染“裁定规则 / 逐条来源 / 筛查明细 / 守恒对账 / 不变量实测”。

## 6. 与 M1–M7 的衔接与守恒

- M8 不替代既有管线：首次交付先调用 M6 `PetOfferAssemblerService.assemble` 取得合规放行集、拦截集、版本哈希与 M2 融合分；M8 在其上做**来源治理与块级重排**，并对热度/复购池中未进入 M1 并集的 SKU 补跑 M3/M5 闸门（复用同一 store 与服务）。
- M8 构造覆盖**全部闸门评估候选**的统一 `AssembledOfferResult`（`run_id=fv-ledger-<prescription_id>`），交 M7 校验 `recalled == compliant + blocked`、SKU 互斥与配额行守恒；本次三张处方 `conserved=True`（RAB-001：recalled=5 / compliant=5 / blocked=0）。
- M8 表（`campus_repurchase_records`、`group_popularity_epochs`、`prescription_recommendation_snapshots`、`prescription_delivery_events`）建在共享 SQLite WAL 库内，与 M3–M7 表同库事务；文件库按调用开连接，内存库共享连接已加线程锁并关闭线程亲和，可直接被 `ThreadingHTTPServer` 多线程使用。

## 7. 本次场景的实测裁定结果（2026-12-06 数据快照）

处方 `RX-FV-20261206-RAB-001`（兔·雪球，肾衰疑似，查询 `Q-LAG-RENAL-201`，08:30 提交，当时兔类本院记录为 0）：

| 名次 | SKU | 角色 | 临床分级 | 临床分 | 关键来源 |
| --- | --- | --- | --- | --- | --- |
| 1 | `RX-LAG-RENAL-01` | CLINICAL_ANCHOR | STRONG | 0.9664 | BM25 命中 7 词、余弦 0.933；批文 VET-2026-0011；配额 6 件（SH 4 + HZ 2） |
| 2 | `RX-LAG-RENAL-WET` | CLINICAL_ANCHOR | STRONG | 0.7968 | 命中 5 词；`CONDITIONAL_VET_RX`（VET-2026-0012，须电子处方）；SH 4 + SY 2 |
| 3 | `RX-LAG-URINARY-01` | CLINICAL_ANCHOR | MODERATE | 0.3652 | 仅命中 `polydipsia`、余弦 0.639；批文 VET-2026-0013；GZ 3 + SH 3 |
| 4 | `RX-LAG-GI-FIBER-01` | GROUP_POPULARITY_SUPPLEMENT | WEAK_UNCERTAIN | 0.1695 | 集团 980 件/38 院区（热度第 2）；仅命中 `weight_loss`、余弦 0.170；强制兽医复核；CD 3 + SH 3 |
| 筛查 | `RX-LAG-DENTAL-01` | — | NO_CLINICAL_TRACE | 0.05 档 | 集团 1280 件/41 院区（热度第 1）仍被硬排除：`FV_EXCLUDE_POPULARITY_ONLY_NO_CLINICAL_TRACE` |

快照指纹 `38675c78e4c4cbce864198bd7459e4074a2ddaca3ffc923af75615de2c236a45`；对账 `fv-ledger-RX-FV-20261206-RAB-001` / ledger_hash `85b8ca2b…ed0a09`。

不变量实测（CLI `first-visit` 与 `tests/test_first_visit_sourcing.py` 双重验证）：

- 同处方立即重试：`IDEMPOTENT_REPLAY`，快照哈希与逐条清单完全一致，M7 台账行数 1 → 1；
- 09:30 补录入库后回读 RAB-001：快照哈希与 SKU 序列不变；补录后再次重试仍命中旧快照、台账仍为 1 行；
- 10:00 新单 `RX-FV-20261206-RAB-002`：模式 `OWN_CLINIC_REPURCHASE`，4 款全部 `OWN_CLINIC_REPURCHASE` 角色，来源批次 `BF-LAG-20261206-01`，快照 `92516537…`；
- 10:20 泌尿新单 `RX-FV-20261206-RAB-003`：本院复购亲和度排序使 `RX-LAG-URINARY-01`（亲和度 8.24）居首；
- 三张处方对应台账共 3 行，两次重试零新增。

## 8. 入口

```sh
# 全流程叙事 + 导出清单/来源说明/场景报告（默认 :memory:，产物在 exports/first_visit/）
PYTHONPATH=src python3 -m pet_rx_recall.cli first-visit

# 单张处方幂等交付（请求体为 PrescriptionRequest JSON），可同时导出
PYTHONPATH=src python3 -m pet_rx_recall.cli first-visit --request req.json --export-path list.json

# HTTP
POST /api/first-visit/prescriptions            # 交付/重试（同 prescription_id 幂等）
GET  /api/first-visit/prescriptions/{id}       # 回读不可变快照
POST /api/first-visit/repurchase/ingest        # 导入本院复购（含迟到补录，record_id 幂等）
GET  /api/first-visit/policy?clinic_id=..&species=..&at=..  # 策略与模式判定预览
```

## 9. 非目标与边界

- 本策略不替代兽医临床诊断，补充轨与 `CONDITIONAL_VET_RX` 条目均要求执业兽医复核/电子处方；
- 集团热度数据来自离线聚合 epoch（`group_popularity.json` / `GRP-HEAT-2026-12-W48`），本版本不接入实时热度流；
- 快照保证“同一 `prescription_id` 同一清单”，若业务上需要因上游合规版本变化而重算，应使用**新的处方号**（新单），这与“迟到补录不改写已交付清单”的时间语义一致。
