# 架构与核心设计 · 电子元器件型号简写查询改写与替代料词典换版 (`elec_bom_query`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 料号切分与偏移映射 | 料号切分与偏移映射；多字节 CJK、全角字符、电学连字与零宽字符切分，保留原文字符级及 UTF-8 字节级 Offset 映射 | `src/elec_bom_query/part_tokenizer/contracts.py` `src/elec_bom_query/part_tokenizer/tokenizer.py` `src/elec_bom_query/part_tokenizer/service.py` | `tests/test_part_tokenizer.py` |
| 封装单位与温区归一 | 封装单位与温区归一；SMD 公英制封装换算、IC 封装别名归一、容阻感 SI 单位与 EIA 三位码解析、工作温区与 AEC 车规等级归一 | `src/elec_bom_query/package_normalizer/contracts.py` `src/elec_bom_query/package_normalizer/normalizer.py` `src/elec_bom_query/package_normalizer/service.py` | `tests/test_package_normalizer.py` |
| 替代料同义图与束搜索 | 替代料同义图与束搜索；双向替代料同义图编译、Tarjan 强连通分量环检测消环、受控束搜索改写树与耐压/介质防漂移护栏 | `src/elec_bom_query/bom_synonym_graph/contracts.py` `src/elec_bom_query/bom_synonym_graph/graph_engine.py` `src/elec_bom_query/bom_synonym_graph/service.py` | `tests/test_bom_synonym_graph.py` |
| 停产禁用合规拦截门 | 停产禁用合规拦截门；停产、禁用、RoHS 与 NRND 规则版本化校验、UTC 半开生效窗判定、严重度优先级裁决与拦截单签发 | `src/elec_bom_query/eol_compliance_gate/contracts.py` `src/elec_bom_query/eol_compliance_gate/compliance_gate.py` `src/elec_bom_query/eol_compliance_gate/service.py` | `tests/test_eol_compliance_gate.py` |
| 温区排序与校准拒识 | 温区排序与校准拒识；温区匹配打分、最大偏移稳定 Softmax、验证集 NLL 温度校准（ECE/Brier）及基于自由能的 OOD 拒识 | `src/elec_bom_query/temp_grade_ranker/contracts.py` `src/elec_bom_query/temp_grade_ranker/calibration.py` `src/elec_bom_query/temp_grade_ranker/service.py` | `tests/test_temp_grade_ranker.py` |
| 词典世代与灰度发布 | 词典世代与灰度发布；SQLite WAL 词典世代管理、乐观锁并发防覆盖、确定性哈希灰度切流、版本回滚与 `config_hash` 计算 | `src/elec_bom_query/lexicon_release_ctrl/contracts.py` `src/elec_bom_query/lexicon_release_ctrl/release_engine.py` `src/elec_bom_query/lexicon_release_ctrl/service.py` | `tests/test_lexicon_release_ctrl.py` |
| 改写审计台账与回放 | 改写审计台账与回放；改写执行台账 WAL 落盘、同目录临时文件 `fsync + os.replace` 原子 JSON 导出及跨世代确定性回放核验 | `src/elec_bom_query/rewrite_audit_log/contracts.py` `src/elec_bom_query/rewrite_audit_log/audit_store.py` `src/elec_bom_query/rewrite_audit_log/service.py` | `tests/test_rewrite_audit_log.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | M3：编译期执行迭代式 Tarjan SCC 检测输出 `CycleReport`，扩展期检查路径祖先集合拦截回边并累计 `cycle_breaks` | `src/elec_bom_query/bom_synonym_graph/graph_engine.py:83`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py:221` | `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_tarjan_scc_cycle_detection_and_loop_termination` |
| INV-02 | M4：统一解析 ISO-8601 偏移量至 UTC aware `datetime`，按半开区间 `[effective_from, effective_until)` 判定并按严重度排序裁决 | `src/elec_bom_query/eol_compliance_gate/compliance_gate.py:20`, `src/elec_bom_query/eol_compliance_gate/compliance_gate.py:65` | `tests/test_eol_compliance_gate.py::TestEolComplianceGate::test_utc_timezone_offset_and_half_open_boundary`, `tests/test_eol_compliance_gate.py::TestEolComplianceGate::test_overlapping_rule_severity_precedence` |
| INV-03 | M6：强制 SQLite WAL + `BEGIN IMMEDIATE` 事务，校验 `expected_version` 与当前头版本一致，失配时抛出 `VersionConflictError`（HTTP 409） | `src/elec_bom_query/lexicon_release_ctrl/release_engine.py:66` | `tests/test_lexicon_release_ctrl.py::TestLexiconReleaseCtrl::test_optimistic_lock_rejects_stale_concurrent_write` |
| INV-04 | M5：实现最大偏移 `stable_logsumexp` 与 `stable_softmax`，约束温度正有限域，并提供验证集网格+黄金分割 NLL 温度校准与 ECE 评估 | `src/elec_bom_query/temp_grade_ranker/calibration.py:27`, `src/elec_bom_query/temp_grade_ranker/calibration.py:115` | `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_extreme_logits_softmax_numerical_stability`, `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_temperature_calibration_reduces_overconfident_nll` |
| INV-05 | M5：将 OOD 判定与归一化概率解耦，联合自由能 `free_energy`、最高原始 Logit 与词元覆盖率执行拒识，输出 `REJECT_OOD` | `src/elec_bom_query/temp_grade_ranker/calibration.py:222` | `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_single_weak_candidate_rejected_as_ood_despite_softmax_one`, `tests/test_temp_grade_ranker.py::TestTempGradeRanker::test_empty_candidates_rejected_as_ood` |
| INV-06 | M1：逐码点构建 `CharAlignment` 映射表，同时追踪原文 Unicode 码点与 UTF-8 字节区间，提供不变量校验确保切片精确还原 `raw_surface` | `src/elec_bom_query/part_tokenizer/tokenizer.py:91`, `src/elec_bom_query/part_tokenizer/service.py:30` | `tests/test_part_tokenizer.py::TestPartTokenizer::test_multibyte_cjk_fullwidth_offset_mapping`, `tests/test_part_tokenizer.py::TestPartTokenizer::test_micro_and_ohm_unicode_variants` |
| INV-07 | M3：施加每跳 `beam_width` 截断、`max_total_candidates` 上限、跳数衰减与电学耐压/介质/封装护栏，记录裁剪统计 | `src/elec_bom_query/bom_synonym_graph/graph_engine.py:150`, `src/elec_bom_query/bom_synonym_graph/graph_engine.py:166` | `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_beam_width_and_max_candidates_prevent_fanout_explosion`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_electrical_guard_blocks_voltage_and_dielectric_downgrade` |
| INV-08 | M6 / M3 / M4：M6 基于规范化排序载荷生成 SHA-256 `config_hash`；M3 与 M4 缓存键绑定 `(edition_id, config_hash)`，换版即自动清空并累加失效计数 | `src/elec_bom_query/lexicon_release_ctrl/release_engine.py:26`, `src/elec_bom_query/bom_synonym_graph/service.py:31`, `src/elec_bom_query/eol_compliance_gate/service.py:36` | `tests/test_lexicon_release_ctrl.py::TestLexiconReleaseCtrl::test_config_hash_deterministic_and_sensitive_to_policy_changes`, `tests/test_bom_synonym_graph.py::TestBomSynonymGraph::test_cache_invalidation_on_config_hash_change`, `tests/test_eol_compliance_gate.py::TestEolComplianceGate::test_compliance_cache_flushed_on_edition_hash_update` |
