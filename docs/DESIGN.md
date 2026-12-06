# 系统设计文档 · 电子元器件型号简写查询改写与替代料词典换版（`elec_bom_query`）

## 1. 系统定位与架构概览

- 领域方向：`AI/ML - 搜索与推荐`
- 项目主题：电子元器件型号简写查询改写与替代料词典换版（`elec_bom_query`）
- 工程形态：纯 Python 3.11 标准库后端（CLI + `ThreadingHTTPServer` 诊断与业务 API，SQLite WAL 持久化）
- 主业务对象与交付产物：硬件工程师电子元器件简写检索词 + 版本化封装温区替代料词典 → 规范化料号改写树、温度校准候选排序与停产禁用料号拦截单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 料号切分与偏移映射 | 多字节 CJK、全角字符、电学连字与零宽字符切分，保留原文字符级及 UTF-8 字节级 Offset 映射 | 模块门面 `service.py` | `src/elec_bom_query/part_tokenizer/contracts.py`, `src/elec_bom_query/part_tokenizer/tokenizer.py`, `src/elec_bom_query/part_tokenizer/service.py` | `tests/test_part_tokenizer.py` |
| 封装单位与温区归一 | SMD 公英制封装换算、IC 封装别名归一、容阻感 SI 单位与 EIA 三位码解析、工作温区与 AEC 车规等级归一 | 模块门面 `service.py` | `src/elec_bom_query/package_normalizer/contracts.py`, `src/elec_bom_query/package_normalizer/normalizer.py`, `src/elec_bom_query/package_normalizer/service.py` | `tests/test_package_normalizer.py` |
| 替代料同义图与束搜索 | 双向替代料同义图编译、Tarjan 强连通分量环检测消环、受控束搜索改写树与耐压/介质防漂移护栏、按到达料号自身标注还原与贴片优先排序 | 模块门面 `service.py` | `src/elec_bom_query/bom_synonym_graph/contracts.py`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py`, `src/elec_bom_query/bom_synonym_graph/service.py` | `tests/test_bom_synonym_graph.py` |
| 停产禁用合规拦截门 | 停产、禁用、RoHS 与 NRND 规则版本化校验、UTC 半开生效窗判定、严重度优先级裁决与拦截单签发 | 模块门面 `service.py` | `src/elec_bom_query/eol_compliance_gate/contracts.py`, `src/elec_bom_query/eol_compliance_gate/compliance_gate.py`, `src/elec_bom_query/eol_compliance_gate/service.py` | `tests/test_eol_compliance_gate.py` |
| 温区排序与校准拒识 | 温区匹配打分、最大偏移稳定 Softmax、验证集 NLL 温度校准（ECE/Brier）及基于自由能的 OOD 拒识 | 模块门面 `service.py` | `src/elec_bom_query/temp_grade_ranker/contracts.py`, `src/elec_bom_query/temp_grade_ranker/calibration.py`, `src/elec_bom_query/temp_grade_ranker/service.py` | `tests/test_temp_grade_ranker.py` |
| 词典世代与灰度发布 | SQLite WAL 词典世代管理、乐观锁并发防覆盖、确定性哈希灰度切流、版本回滚与 `config_hash` 计算 | 模块门面 `service.py` | `src/elec_bom_query/lexicon_release_ctrl/contracts.py`, `src/elec_bom_query/lexicon_release_ctrl/release_engine.py`, `src/elec_bom_query/lexicon_release_ctrl/service.py` | `tests/test_lexicon_release_ctrl.py` |
| 改写审计台账与回放 | 改写执行台账 WAL 落盘、同目录临时文件 `fsync + os.replace` 原子 JSON 导出及跨世代确定性回放核验 | 模块门面 `service.py` | `src/elec_bom_query/rewrite_audit_log/contracts.py`, `src/elec_bom_query/rewrite_audit_log/audit_store.py`, `src/elec_bom_query/rewrite_audit_log/service.py` | `tests/test_rewrite_audit_log.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 同义图与依赖环路检测 (M3) | 双向替代料同义边（如 `STM32F103C8T6 <-> GD32F103C8T6 <-> APM32F103C8T6`）在朴素图遍历中触发死循环或重复振荡扩展 | 编译期执行迭代式 Tarjan SCC 检测输出 `CycleReport`，扩展期检查路径祖先集合拦截回边并累计 `cycle_breaks` | `src/elec_bom_query/bom_synonym_graph/graph_engine.py:117`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py:273` | `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_tarjan_scc_cycle_detection_and_loop_termination` |
| 版本生效时间窗重叠控制 (M4) | EOL/RoHS 生效窗按本地时间字符串直接比较或采用闭区间，导致跨时区切换瞬间误放行或边界错判 | 统一解析 ISO-8601 偏移量至 UTC aware `datetime`，按半开区间 `[effective_from, effective_until)` 判定并按严重度排序裁决 | `src/elec_bom_query/eol_compliance_gate/compliance_gate.py:20`, `src/elec_bom_query/eol_compliance_gate/compliance_gate.py:65` | `tests/test_eol_compliance_gate.py::TestEolComplianceGate::test_utc_timezone_offset_and_half_open_boundary`, `tests/test_eol_compliance_gate.py::TestEolComplianceGate::test_overlapping_rule_severity_precedence` |
| 并发更新乐观锁冲突拦截 (M6) | 词典换版并发写入缺少事务隔离与版本校验，导致后写静默覆盖先写或中间态可读 | 强制 SQLite WAL + `BEGIN IMMEDIATE` 事务，校验 `expected_version` 与当前头版本一致，失配时抛出 `VersionConflictError`（HTTP 409） | `src/elec_bom_query/lexicon_release_ctrl/release_engine.py:66` | `tests/test_lexicon_release_ctrl.py::TestLexiconReleaseCtrl::test_optimistic_lock_rejects_stale_concurrent_write` |
| 极端得分数值溢出稳定性 (M5) | 极端幅值 Logit（如 `±1500`）直接计算 `exp(x)` 引发 `OverflowError` 或 `0/0` NaN，且未校准温度导致置信度虚高 | 实现最大偏移 `stable_logsumexp` 与 `stable_softmax`，约束温度正有限域，并提供验证集网格+黄金分割 NLL 温度校准与 ECE 评估 | `src/elec_bom_query/temp_grade_ranker/calibration.py:27`, `src/elec_bom_query/temp_grade_ranker/calibration.py:115` | `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_extreme_logits_softmax_numerical_stability`, `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_temperature_calibration_reduces_overconfident_nll` |
| 置信度校准与分布外拒识 (M5) | 朴素 Softmax 在仅剩 1 条弱匹配候选时必然输出概率 `1.0`，导致非元器件 OOD 文本被高置信度误接受 | 将 OOD 判定与归一化概率解耦，联合自由能 `free_energy`、最高原始 Logit 与词元覆盖率执行拒识，输出 `REJECT_OOD` | `src/elec_bom_query/temp_grade_ranker/calibration.py:222` | `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_single_weak_candidate_rejected_as_ood_despite_softmax_one`, `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_empty_candidates_rejected_as_ood` |
| 多字节混排与偏移映射保真 (M1) | 先做 NFKC/全角替换或按字节长度切片导致多字节 CJK、连字（`㎌`/`℃`）与零宽字符的原文位置错位 | 逐码点构建 `CharAlignment` 映射表，同时追踪原文 Unicode 码点与 UTF-8 字节区间，提供不变量校验确保切片精确还原 `raw_surface` | `src/elec_bom_query/part_tokenizer/tokenizer.py:91`, `src/elec_bom_query/part_tokenizer/service.py:30` | `tests/test_part_tokenizer.py::TestPartTokenizer::test_multibyte_cjk_fullwidth_offset_mapping`, `tests/test_part_tokenizer.py::TestPartTokenizer::test_micro_and_ohm_unicode_variants` |
| 束搜索预算与合法序列约束 (M3) | 多跳改写无束宽限制与电学属性约束时出现笛卡尔扇出爆炸，且高规格料号（`50V X7R`）漂移至低耐压劣质介质（`25V Y5V`） | 施加每跳 `beam_width` 截断、`max_total_candidates` 上限、跳数衰减与电学耐压/介质/封装护栏，记录裁剪统计 | `src/elec_bom_query/bom_synonym_graph/graph_engine.py:184`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py:217` | `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_beam_width_and_max_candidates_prevent_fanout_explosion`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_electrical_guard_blocks_voltage_and_dielectric_downgrade` |
| 反向跳转标注漂移与跨封装排序 (M3) | 双向展开时反向合成边套用出发边封装/温区/耐压，插件料被误标为贴片并挤到贴片候选前；多路命中若按路径权重挑标注则换版后结果不可收敛 | 编译期按声明边目标料号收敛每料自身标注（最高声明边权重决胜、纯词典函数）；扩展时反向/前向跳转一律按到达料号自身标注还原，缺标注留未知；`allow_cross_package_recall` 放宽跨封装召回保紧缺料，贴片诉求下插件料与未知封装料排序恒在贴片候选之后；换版重编译即失效旧标注 | `src/elec_bom_query/bom_synonym_graph/graph_engine.py:39`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py:210`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py:337` | `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_reverse_jump_restores_arrival_part_own_annotation`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_reverse_jump_without_own_annotation_stays_unknown`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_multi_path_hit_converges_by_part_not_path_weight`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_cross_package_recall_keeps_scarce_parts_but_smd_ranks_first`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_annotation_refresh_on_edition_update_reorders_tree` |
| 版本与参数变更缓存自动失效 (M6 / M3 / M4) | 词典权重、EOL 规则或排序温标变更后，下游内存缓存仍按旧查询键命中，导致换版后返回陈旧改写或错漏拦截 | M6 基于规范化排序载荷生成 SHA-256 `config_hash`；M3 与 M4 缓存键绑定 `(edition_id, config_hash)`，换版即自动清空并累加失效计数 | `src/elec_bom_query/lexicon_release_ctrl/release_engine.py:26`, `src/elec_bom_query/bom_synonym_graph/service.py:31`, `src/elec_bom_query/eol_compliance_gate/service.py:36` | `tests/test_lexicon_release_ctrl.py::TestLexiconReleaseCtrl::test_config_hash_deterministic_and_sensitive_to_policy_changes`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_cache_invalidation_on_config_hash_change`, `tests/test_eol_compliance_gate.py::TestEolComplianceGate::test_compliance_cache_flushed_on_edition_hash_update` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
