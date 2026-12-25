# JLC-BOM-Pilot 开发日志（DevLog）

## 2026-12-25 · Day 1 — 立项调研、核心引擎与三大真实案例闭环验证
- **环境与官方 API 实测**：
  - 实测本机 `lceda-pro` v4.1.140.8cc86230，`doctor` 桥接连通耗时 4~7ms。
  - 验证官方 AI 批量搜器件接口 `eda.lib_Device.batchSearchDevices` 与 `getByLcscIds`，无需登录即可实时拉取立创系统库器件（含 `Supplier Part`、`JLCPCB Part Class`、`Manufacturer`、封装与完整电气参数）。
  - 通过 `lceda-pro doc format` 完整对齐 EasyEDA Pro V3 日志文档规范（`DOCHEAD` / `CANVAS` / `META` / `WIRE` / `LINE` / `COMPONENT` / `ATTR`、`|\n` LF 结尾、`ticket` 最终一致性、`Unique ID` 绑定语义）。
- **核心模块实现**：
  - `.eprj3` V3 日志解析器（含基于连接网络名的电源轨电压推断）、安全增量回写器（保留 `Unique ID`、自动备份快照与失败回滚）、双重校验器（内置 V3 + 工程守恒 + 官方 `lceda-pro format validate`）。
  - 确定性电气安全门禁（`R01~R10`：拦截 `C99xxxxxxx` 伪编号与缺货料、严格封装匹配、高压轨 1.5x 耐压降额、介质/精度/功率不降级、LDO 引脚族/电流/耐压校验）与嘉立创 SMT 成本核算引擎。
  - 零依赖 10 家全球模型厂商统一适配器 + ReAct 门禁驳回自纠循环 + CLI + 标准 MCP Server (stdio) + Agent Skill (`SKILL.md`)。
- **端到端验证**：
  - 生成 3 个符合 V3 规范的 `.eprj3` 工程并全部以 **0 ERROR, 0 WARNING** 通过 `lceda-pro format validate`。
  - 全部 14 项自动化测试（单元 + 端到端 + 回滚 + MCP）通过；`--live --apply` 实测三案基础库覆盖率分别提升至 90.0%、75.0%、88.9%，单次 5 片打样综合节省 ¥100~¥161。
  - 搭建 `eval/run_matrix.py` 全球多模型同任务兼容性自动化评测框架。

## 2026-12-25 · Phase 2 — 已登录客户端实时会话两段式替换与 DRC 闭环
- **实机发现并攻克 `REPLACE_REJECTED` 工程痛点**：
  - 在已登录 `lceda-pro` v4.1.140 会话实测 `eda.sch_SourcePrimitiveComponent.replace` 时发现：即使同为 `0402` 电阻（`C6961669` → `C25744`）或同为 `SOT-223` `AMS1117-3.3`（`C2891839` → `C6186`），不同厂家库符号外框宽/高相差超过 5% 也会被引擎以 `REPLACE_REJECTED` 拒收。
  - 在 `EasyEdaCliClient.apply_replacements_in_session` 中落地**两段式安全替换策略**：优先调用原生 `replace`；若因符号外框 >5% 容差触发 `REPLACE_REJECTED` 且已通过电气与封装安全门禁，自动降级为剥离 9 个官方结构保留键后的 `SCH_SourcePrimitiveComponent.update` 精准更新供应链属性，随后执行 `waitForPersistReady` + `waitForAllDocsConsistent` + `eda.sch_Drc.check(true, false, true)`。
- **实机验证通过**：
  - 实测 `R1` (`C6961669`→`C25744`, `Basic Part`)、`U1` (`C2891839`→`C6186`, `Basic Part`) 全部成功，耗时 `1622 ms`，`Unique ID`（`gge1`/`gge2`）100% 守恒，原理图 DRC `errorCount = 0`。
  - 同步新增 `jlc-bom-pilot sessions` CLI 命令与 `tests/test_eda_session_bridge.py`，全量 16 项自动化测试全部通过。
