# 系统设计文档 · 宠物处方粮多路召回与疫区检疫禁售联动（`pet_rx_recall`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：以宠主病症/体重/物种检索需求为输入，结合兽药处方粮批文台账与疫区检疫限运清单，完成三路异构召回（病症 BM25 倒排 + 营养配方余弦语义 + 诊疗复购协同）、分位数/RRF 校准融合与 IPS 曝光纠偏、温度缩放与能量 OOD 拒识、批文优先级与生效窗重叠拦截、疫区版本变更驱动的缓存失效、最大余额法跨仓配额守恒分配以及 SQLite WAL 台账对账。
- 使用者与场景：宠物医疗电商检索与合规履约工程师验证多路召回在极端 Logits、通道量纲畸变、异宠 OOD 检索、批文规则冲突、疫区清单切换及跨仓尾差分配下的数值稳健性与候选取向守恒。
- **业务对象与输出**：对象：宠主病症检索需求与兽药批文/疫区限运清单；结果：合规处方粮多路召回清单与无批文停售拦截单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 病症多路召回与安全评测 | 按宠主病症、体重分档与物种执行三路召回并输出空态安全指标 | `POST /api/recall/channels` | `src/pet_rx_recall/symptom_channel_recall/multi_channel_retriever.py` `src/pet_rx_recall/symptom_channel_recall/contracts.py` `src/pet_rx_recall/symptom_channel_recall/service.py` | `tests/test_symptom_channel_recall.py` |
| 异构分数校准融合与 OOD 拒识 | 执行分位数/RRF 融合、IPS 纠偏、温度缩放校准与极端 Logits 稳定聚合 | `POST /api/calibrator/fuse` | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py` `src/pet_rx_recall/diet_score_calibrator/contracts.py` `src/pet_rx_recall/diet_score_calibrator/service.py` | `tests/test_diet_score_calibrator.py` |
| 兽药批文核验与冲突裁决 | 校验批文半开生效窗重叠并按显式优先级规则裁决放行或停售 | `POST /api/permits/adjudicate` | `src/pet_rx_recall/vet_permit_checker/permit_adjudicator.py` `src/pet_rx_recall/vet_permit_checker/contracts.py` `src/pet_rx_recall/vet_permit_checker/service.py` | `tests/test_vet_permit_checker.py` |
| 疫区检疫限运门禁与版本管理 | 校验区域层级无环 DAG、发布疫区限运版本并生成上游缓存失效指纹 | `POST /api/quarantine/publish` | `src/pet_rx_recall/quarantine_region_gate/quarantine_registry.py` `src/pet_rx_recall/quarantine_region_gate/contracts.py` `src/pet_rx_recall/quarantine_region_gate/service.py` | `tests/test_quarantine_region_gate.py` |
| 仓批效期拦截与配额守恒分配 | 联动活跃疫区版本拦截近效期/疫区仓批，按最大余额法守恒分摊库存 | `POST /api/warehouse/allocate` | `src/pet_rx_recall/warehouse_lot_guard/lot_quota_engine.py` `src/pet_rx_recall/warehouse_lot_guard/contracts.py` `src/pet_rx_recall/warehouse_lot_guard/service.py` | `tests/test_warehouse_lot_guard.py` |
| 可履约处方粮清单组装与缓存联动 | 汇总批文/疫区/仓批结果，在上游版本哈希变化时自动失效旧缓存并重算 | `POST /api/offers/assemble` | `src/pet_rx_recall/pet_offer_assembler/offer_synthesizer.py` `src/pet_rx_recall/pet_offer_assembler/contracts.py` `src/pet_rx_recall/pet_offer_assembler/service.py` | `tests/test_pet_offer_assembler.py` |
| 召回与停售拦截对账台账 | 校验候选守恒与仓批配额一致，写入 SQLite WAL 并执行原子 JSON 导出 | `POST /api/audit/reconcile` | `src/pet_rx_recall/vet_recall_audit/reconcile_ledger.py` `src/pet_rx_recall/vet_recall_audit/contracts.py` `src/pet_rx_recall/vet_recall_audit/service.py` | `tests/test_vet_recall_audit.py` |
| 新院区首诊来源治理（M8） | 裁定集团共享热度在首诊中的受限补充角色（临床锚点不可越过、WEAK 补充席位/占比上限、零临床痕迹硬排除），按院区×物种复购成熟度切换本院复购，冻结不可变处方清单，保证迟到补录不改写已交付清单、同处方重试返回同一清单且不新增对账记录 | `POST /api/first-visit/prescriptions` `POST /api/first-visit/repurchase/ingest` `GET /api/first-visit/policy`；CLI `first-visit` | `src/pet_rx_recall/first_visit_sourcing/policy.py` `src/pet_rx_recall/first_visit_sourcing/service.py` `src/pet_rx_recall/first_visit_sourcing/state_store.py` `src/pet_rx_recall/first_visit_sourcing/reporting.py` `src/pet_rx_recall/first_visit_sourcing/scenario.py` | `tests/test_first_visit_sourcing.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 同一 SKU 同时命中全国撤销批文与旧省厅有效批文；直觉处理易导致：按列表先后顺序覆盖，调整输入顺序会翻转放行结论 | 显式规则优先级格表 + 确定性 `permit_id` 决胜 + 完整冲突记录 | `src/pet_rx_recall/vet_permit_checker/permit_adjudicator.py:88` | `tests/test_vet_permit_checker.py::TestVetPermitChecker::test_rule_priority_order_invariance_revocation_beats_active` |
| 离散配额舍入守恒分配 | 10 件处方粮均分到 3 个等权重仓库或高权重仓触发库存上限；直觉处理易导致：各仓独立四舍五入后总量少 1 或超额，破坏库存守恒 | 逐仓容量封顶注水 + 最大余额法整数分摊并断言总和精确守恒 | `src/pet_rx_recall/warehouse_lot_guard/lot_quota_engine.py:24` | `tests/test_warehouse_lot_guard.py::TestWarehouseLotGuard::test_largest_remainder_exact_conservation_on_equal_thirds` |
| 版本生效时间窗重叠控制 | 换证过渡期同一 SKU 两条批文生效区间存在交叉重叠；直觉处理易导致：随机取第一条或最后一条生效，产生隐蔽合规漏洞 | 严格半开区间 `[valid_from, valid_until)` 重叠扫描并输出 `WINDOW_OVERLAP_CONFLICT` 拦截 | `src/pet_rx_recall/vet_permit_checker/permit_adjudicator.py:29` | `tests/test_vet_permit_checker.py::TestVetPermitChecker::test_overlapping_effective_window_detected_and_blocked` |
| 极端得分数值溢出稳定性 | 极端通道聚合 Logits 达到 `±350` 或 `±500`；直觉处理易导致：直接调用 `math.exp(x)` 溢出抛出 `OverflowError` 或得到 `NaN` | `stable_logsumexp` 与 `stable_softmax` 平移扣除局部最大值，与高精度 Decimal 参考误差 `<1e-6` | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py:20` | `tests/test_diet_score_calibrator.py::TestDietScoreCalibrator::test_extreme_logits_logsumexp_and_softmax_decimal_parity` |
| 空集与零正样本安全评测 | 零命中查询、空标注正例集或全负样本桶评测；直觉处理易导致：计算 Recall/NDCG/PR-AUC 时触发 `ZeroDivisionError` 或虚假 1.0 高分 | 显式区分 `EMPTY_GROUND_TRUTH_AND_ZERO_HITS`、`ALL_NEGATIVE_BUCKET`、`ZERO_HITS` 三态并计数 | `src/pet_rx_recall/symptom_channel_recall/multi_channel_retriever.py:175` | `tests/test_symptom_channel_recall.py::TestSymptomChannelRecall::test_empty_ground_truth_and_zero_hits_no_zero_division` |
| 置信度校准与分布外拒识 | 未校准过自信 Logits 直接放行，异宠（如蝾螈）或生僻病症给出高置信推荐；直觉处理易导致：盲目放行分布外查询且预测置信度严重高估（ECE 偏高） | 验证集 NLL 最小化温度缩放降低 ECE，并结合物种支持、词表覆盖率与能量阈值触发 `OOD_REJECTED` | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py:93` | `tests/test_diet_score_calibrator.py::TestDietScoreCalibrator::test_temperature_scaling_reduces_calibration_ece` |
| 多路异构分数融合与位置纠偏 | 某路召回原始分被放大 500 倍且忽略历史首屏曝光位置偏置；直觉处理易导致：线性相加导致单一高量纲通道垄断排序，长尾优质处方粮无法浮出 | 经验分位数与 RRF 秩融合保证正向单调缩放完全不变，并引入 IPS 逆倾向加权纠偏尾部项 | `src/pet_rx_recall/diet_score_calibrator/calibration_fusion.py:170` | `tests/test_diet_score_calibrator.py::TestDietScoreCalibrator::test_channel_scale_distortion_500x_preserves_order` |
| 版本与参数变更缓存自动失效 | 上游疫区限运清单或兽药批文版本更新后，旧召回缓存仍被静默复用，或行政区层级存在环；直觉处理易导致：停售疫区仓批继续从缓存透出，或区域祖先回溯死循环 | 发布前做区域 DAG 环检测；组装层以代码版本+策略哈希+批文版本哈希+疫区版本哈希联合键自动失效重算 | `src/pet_rx_recall/quarantine_region_gate/quarantine_registry.py:68` | `tests/test_pet_offer_assembler.py::TestPetOfferAssembler::test_quarantine_epoch_update_invalidates_stale_recall_cache` |
| 集团热度越权前置（M8） | 新院区无本院复购时直接用集团共享热度补候选并排序，会把别院高频粮（如兔牙科高热度 SKU）推到首屏；只按临床排又使小物种首诊仅剩寥寥几款 | 共享热度仅作 capped 覆盖补充：临床 STRONG/MODERATE 锚点只按临床证据排序且热度不参与；WEAK 候选须有临床痕迹+热度 epoch 背书，补充≤2 席、占比≤40% 且全部后置并强制兽医复核；零临床痕迹高热度 SKU 硬排除 | `src/pet_rx_recall/first_visit_sourcing/policy.py::select_first_visit` | `tests/test_first_visit_sourcing.py::TestFirstVisitScenarioIntegration::test_first_visit_group_policy_anchors_first_capped_supplement_and_hard_excludes_heat_only`；`TestFirstVisitPolicyPureRules::test_group_caps_supplement_slots_and_keeps_anchors_first` |
| 迟到补录改写已交付清单（M8） | 历史本院复购补录延迟入库（业务时间早、入库时间晚），若实时重算会改动已发给处方医生的清单，破坏处方信任与对账一致性 | 处方交付即写 `prescription_recommendation_snapshots` 不可变快照（含 snapshot_hash）；复购记录按 `ingested_at ≤ submitted_at` 可见；补录只进入之后的新处方，旧快照哈希与条目冻结不变 | `src/pet_rx_recall/first_visit_sourcing/service.py::FirstVisitRecommendationService.deliver`；`state_store.py` | `tests/test_first_visit_sourcing.py::TestFirstVisitScenarioIntegration::test_late_backfill_only_affects_future_new_orders` |
| 同处方重试产生重复对账（M8） | 处方入口超时重试或 HTTP 重放若每次全链路重算并写台账，会产生重复清单与重复对账行 | 以 `prescription_id` 为幂等键：命中快照直接返回 `IDEMPOTENT_REPLAY`（同哈希同条目），不跑管线、不调 M7；首交付台账 run_id 确定性为 `fv-ledger-<prescription_id>`，快照 `INSERT OR IGNORE` 防并发竞争 | `src/pet_rx_recall/first_visit_sourcing/service.py`；`vet_recall_audit` 主键 run_id | `tests/test_first_visit_sourcing.py::test_retry_same_prescription_returns_identical_snapshot_without_new_ledger`；`test_snapshot_and_ledger_survive_runtime_reopen` |

## 4. 核心不变式与一致性约束

- 候选守恒不变量：任意组装运行均须满足 `recalled_count == len(compliant_offers) + len(blocked_items)`，且放行集与拦截集 SKU 严格互斥无重复。
- 配额守恒不变量：任意可履约 SKU 的跨仓分配满足 `sum(line.allocated_units) == target_allocatable_units == min(requested_units, sum(eligible_available))`。
- 跨模块版本传播不变量：M3/M4 每次持久化新版本到 SQLite WAL 后，M5 仓批评估即绑定最新疫区版本，M6 复合缓存键同步变更并触发 `INVALIDATED_RECOMPUTED`，M7 落盘台账携带双版本哈希供审计追溯。
- 首诊来源治理不变量（M8）：集团共享热度在 GROUP 模式下只能作为后置、有席位/占比上限且带临床痕迹硬门的补充轨，任何 `NO_CLINICAL_TRACE` 候选不得入单；每张处方的已交付清单哈希不可变，迟到补录只影响 `ingested_at` 之后的新处方；同一 `prescription_id` 重试返回同一快照且 `vet_audit_ledger` 行数不增（每处方至多一条 `fv-ledger-<prescription_id>`）。

## 5. 运行边界与非目标范围

- 当前版本为纯 Python 3.11 标准库后端（CLI + `ThreadingHTTPServer` HTTP API + SQLite WAL），不包含分布式向量检索集群或第三方 ORM/Web 框架。
