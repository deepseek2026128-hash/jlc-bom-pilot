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

## 2026-12-25 · Phase 3 — 物理感知安全门禁、实时 GUI/PCB 闭环、可视化仪表盘、消融实验与 CI
- **安全门禁物理引擎升级（`R06/R07/R09`）**：
  - 新增电阻高压轨最坏功耗 $V^2/R$ 热裕量预警（`R06_THERMAL`）、II 类 MLCC 陶瓷电容 DC-Bias 容值衰减预警（`R07_DC_BIAS`）、二极管/MOSFET 反向耐压与额定电流 SOA 硬拦截（`R09_SEMICONDUCTOR_SOA`，实测精准拦截 3A `SS34` 降级为 1A `SS14`）。
  - 新增第 4 个真实 `.eprj3` 验收工程 `examples/case4_motor_24v_driver`（24V 工业电机驱动板），经 `lceda-pro format validate` 实测 `0 ERROR, 0 WARNING`。
- **实时编辑器与 PCB 闭环（`live-optimize`）**：
  - 扩展 `EasyEdaCliClient` 支持 `read_active_schematic_components`（直读当前打开的原理图器件与引脚网络）与 `sync_pcb_and_drc`（`eda.pcb_Document.importChanges(uuid, true)` + `eda.pcb_Drc.checkDetailed`）。
- **工程交付与可视化升级**：
  - 新增 `src/jlc_bom_pilot/reporting.py`：单文件深色交互式 HTML 仪表盘（含 5/20/100/500 片多批量成本曲线、安全门禁拦截警报区、可筛选搜索明细表）、嘉立创 SMT 标准分组 BOM CSV 导出（UTF-8-SIG Excel 兼容），以及一等公民 `rollback` CLI 与 2 个新 MCP 工具（总计 7 个 MCP 工具）。
- **基线消融实验 & GitHub Actions CI**：
  - 新增 `eval/ablation_benchmark.py` 产出 `ABLATION_REPORT.md`：4 工程 35 颗器件实测证明无门禁基线会触发 9 起致命电气隐患，JLC-BOM-Pilot 拦截 27 项危险候选、实现 0 隐患且 5 片打样累计省 ¥544.50。
  - 新增 `.github/workflows/ci.yml`（Python 3.10 / 3.12 / 3.13 矩阵测试）、`LICENSE` 与 `docs/demo-video-script.md`，全量 20 项自动化测试（含 ReAct 驳回自纠测试）全部通过。

## 2026-12-25 · Phase 4 — 全量代码库深度 Bug 审计（12 项缺陷修复）与工程策略引擎
- **全库逐行审计并修复 12 项真实潜在 Bug**：
  1. **ReAct `while...else` 陷阱修复**（`optimizer.py`）：原循环在重试耗尽或重试异常触发 `break` 时跳过 `else` 分支导致漏出提案；改为显式 `accepted` 标志 + `tried_lcsc` 历史去重集合 + 重试异常安全回退 `keep`。
  2. **多部件器件 / 多图页碰撞修复**（`parser.py` & `patcher.py`）：`snapshot_signature` 与补丁索引由单键改为 `(doc_uuid, primitive_id)` 复合键，杜绝双运放多部件共用 `Unique ID` 或多图页重复局部 ID 覆盖。
  3. **跨文档 Device UUID 一致性保护**（`patcher.py`）：更新 `DeviceName.name` 时保留本地 `DeviceName.uuid`，避免破坏 `DeviceName <-> Devices <-> ATTR(Device)` 引用一致。
  4. **物理参数解析抗干扰加固**（`electrical_rules.py`）：`parse_resistance_ohms` 优先匹配带单位/标签阻值，修复 `"0402 10kΩ"` / `"1% 4.7kΩ"` 误匹配封装或精度数字的隐患；新增中英文标签提取避免 LDO 输入/输出电压混淆。
  5. **跨写法冗余料号规范化合并**（`cost_model.py`）：`find_consolidation_groups` 按物理量纲与规范封装聚类，使 `10k` / `10kΩ` + `R0402` / `0402` 以及 `100nF` / `0.1uF` 无缝合并。
  6. **推理模型 `<think>` 标签与 429/5xx 重试加固**（`providers.py`）：`extract_json_object` 先剥离 `<think>...</think>` 再倒序匹配代码块并支持平衡 JSON 解码；HTTP 层增加 429/5xx 指数退避重试。
  7. **MCP 协议生命周期补全**（`mcp/server.py`）：补齐 `ping`、`resources/list`、`prompts/list`，兼容全部主流宿主客户端。
  8. **其余细节清理**：移除 `parser.py` 死代码 `_RAIL_PATTERNS`、扩充分立半导体识别前缀（`catalog.py`）、校验 `--qty >= 1`（`cli.py`）、修复 `COMPATIBILITY_REPORT.md` 案例数动态渲染（`run_matrix.py`）。
- **新增生产级工程策略引擎（`OptimizationPolicy`）**：
  - 支持项目级 `.jlc-bom-pilot.json` 与 CLI 参数 `--lock`（位号锁）、`--protect-net`（精密/射频网络锁）、`--min-stock`（最低库存门槛）、`--derating`（自定义高压降额倍数）。
- **验证**：新增 `tests/test_audit_regressions.py`（10 项回归测试），全量 **30 项自动化测试** 100% 通过。

## 2026-12-26 · Phase 5 — 易用性升级与 `.epro2` 归档直连
- 新增 `src/jlc_bom_pilot/eprj3/archive.py`（含 zip-slip 路径穿越防护）、`jlc-bom-pilot demo` 一键全场景演示、`jlc-bom-pilot init-policy` 策略模板生成，以及 Windows 终端 UTF-8 自动重配与 OpenRouter 9 厂商评测模板。
- 新增 `tests/test_ux_and_epro2.py`，全量 **34 项测试** 通过并推送至 GitHub Actions CI 全绿。

## 2026-12-26 · Phase 6 — 实时立创库存/阶梯价引擎（24h 缓存）& 真实复杂 `.epro2`/`.eprj3` 工程深度实测加固（v0.2.0）
- **实时立创/JLCPCB 库存与阶梯价引擎（`src/jlc_bom_pilot/supply_chain/live_pricing.py`）**：
  - 零第三方依赖双后端并发客户端：优先查询 `jlcsearch.tscircuit.com`（返回 JLCPCB 实时库存、阶梯 USD 单价表、`is_basic`/`is_preferred` 标识），未命中时自动降级查询立创官方 `wmsc.lcsc.com` 产品详情接口；
  - 内置 **24 小时原子落盘 JSON 本地缓存**（`~/.cache/jlc-bom-pilot/pricing_cache.json`，损坏自动恢复）与断网静默回退机制，保证离线与 CI 100% 确定性；
  - `cost_model.py` 与多批量成本曲线升级为按 `board_qty × 单板用量` 命中真实阶梯价档位；全 CLI 命令及 MCP Server 同步支持 `--live-price` / `live_pricing`。
- **4 个真实公开复杂硬件工程端到端实战与 10 项高危格式/安全缺陷修复**：
  - 拉取并实测官方 `easyeda/easyeda-eprj3-format` 样例及 3 个真实社区复杂 `.epro2`（`StSandwich/NUEDC` 227 器件 / 10 图页、`MC-XiaoHei/KyberLink` 136 器件 / 6 图页、`gotthardp/entrylens` 74 器件 / 3 图页）；
  - 一次性攻克真实 `.epro2` 的 `*.epru` + `project2.json` 布局、`|||` / `||` 空删除记录、`DELETE_DOC` 整页删除、`ATTR value: null` 继承、`DeviceName: null` 崩溃、末行缺失 `|`、无标签导线 + `Global Net Name` 电源符号并查集轨压传播，以及老版本存量错误的 `lceda-pro format validate` 差分基线校验；
  - 逐条人工核查真实替换清单并加固安全门禁：`R08` 强制验证已知 LDO 引脚族（成功拦截精密电压基准 `C36658` 误替 `XC6206`），`R09` 增补二极管子类型（Zener/TVS/Schottky）与 MOSFET N/P 沟道硬拦截，`classify_component` 隔离电位器/热敏/电解/开关/连接器，并修复 `_simulate_post_components` 多图页复合键碰撞与 `live-optimize` 策略锁遗漏。
- **验证**：新增 `tests/test_real_epro2_and_pricing.py`（10 项专项测试），全量 **44/44 项自动化测试** 100% 通过；4 个真实外部工程均以 **新增 0 Error** 通过官方 `lceda-pro format validate` 与重打包回读验证（详见 [`docs/real-world-case-study.md`](real-world-case-study.md)）。

## 2026-12-26 · Phase 7 — 全仓库流程复盘与第 3 轮深度 Bug 审计（10 项隐蔽缺陷清零）
- **内置目录与分类器排雷**：修正 `builtin_catalog.json` 中 3 颗误标为电阻/贴片电容的铝电解电容（`C46867109`/`C48970727`/`C5263900`，因 `"等效串联电阻(ESR)"` 含 `"电阻"` 触发误判）与 1 颗误标为 MOSFET 的 NPN 三极管（`C8512`），同步加固 `parser.py` / `catalog.py` 电解电容与 BJT 三极管隔离规则。
- **物理单位与半导体门禁补漏**：`parse_voltage_v` / `parse_labeled_voltage_v` 补齐 `kV` 支持与 `"直流反向耐压"` 标签（防止 `1kV` 整流二极管回退错读 `Vf=1.65V`）；`parse_labeled_current_a` 补齐 `"整流电流"`；`parse_capacitance_farads` 支持原理图常见简写 `100n`/`0.1u`/`22p` 与 `100mR`；`R09` 新增 **LED 发光颜色/波长硬校验**（带词边界防止 `"soldered"` 误命中 `"red"`）并给 `m7`/`n-ch`/`p-ch` 补齐词边界。
- **工程流与跨平台鲁棒性**：`patcher.py` 在 0 改动时跳过无效快照并清理旧厂商残留；`reporting.py` 修复量产负节省显示（`增 ¥...`）与同 C 编号跨写法 CSV 分行合并；`mcp/server.py` 补齐 `.jlc-bom-pilot.json` 策略加载；`eda/client.py` 为超长 `--args` 内联防 Windows 32KB 命令行溢出；`cli.py` 增加 `demo` 跨目录回退与损坏 `.epro2`/缺失路径友好报错。
- **验证**：新增 `test_forensic_audit_pass3_bug_regressions`，全量 **45/45 项自动化测试** 通过，`builtin_catalog.json` 63 颗器件元数据一致性审计 0 异常。

## 2026-12-26 · Phase 8 — 对抗性模糊测试（Fuzzing）安全加固与仓库瘦身
- **对抗性模糊测试（Fuzzing）查漏补缺**：
  - 修复 `rollback` 在 CLI 与 MCP 中 `backup_id` 路径穿越安全隐患，抽取共享 `resolve_backup_snapshot` 强制校验快照为 `.jlc_bom_pilot_backup` 直接子目录；
  - 修复 `pack_epro2` 输出文件落在源目录内部时的递归自打包风险；
  - 补全 MCP `board_qty <= 0` / `limit <= 0` / 负库存与非法降额参数校验、`OptimizationPolicy.__post_init__` 与损坏 JSON 防护、`compute_cost_breakdown` 数量校验；
  - 修复 `parse_jlcsearch_price_tiers` / `parse_lcsc_price_tiers` 在 `NaN`/`inf` 价格时绕过 `< 0` 检查的问题；
  - 修复 `parse_v3_line` 非对象外层 JSON 触发 `AttributeError` 与 `COMPONENT`/`LINE` 坐标 `null` 触发 `TypeError` 的崩溃；
  - 修复 `extract_json_object` 未闭合 `<think>` 块泄露中间推理 JSON；扩展 IEC 中缀阻容记法（`R47`/`4u7`/`2n2`/`4p7`）；转义 Markdown 表格单元格中的 `|` 与换行；禁止空封装器件触发误合并。
- **代码去重与仓库瘦身**：
  - 抽取 `optimizer.py` 共享 `_partition_components_by_policy` 消除离线/在线双路径重复代码（净减 41 行）；清理 `reporting.py` 与 `tests/test_phase3_advanced.py` 全部未用导入（AST 静态检查 0 未用导入 / 0 死符号）；
  - 删除历史冗余 `eval/runs/20261225T123644Z/`、`eval/runs/20261225T142204Z/`（9 个过时 Trace 文件，约 235 KB）与已完成使命的 `docs/registration-copy.md`。
- **验证**：对抗性模糊测试 0 Findings，全量 **46/46 项自动化测试** 100% 通过。

## 2026-12-26 · Phase 9 — 批量盈亏平衡优化、多板 SCH↔PCB 审计与 CPL 导出、AVL 冗余与健康评分（v0.3.0）
- **批量成本拐点优化器（`--strategy auto|min_cost|max_basic`）**：
  - 在 `supply_chain/cost_model.py` 实现按阶梯价区间精确求解的 `evaluate_group_economics`，在 `agent/optimizer.py` 实现按唯一原料号组核算的 `_apply_volume_economics_and_strategy`（同步判断同料号是否存在被锁/被拦兄弟位号导致换料费槽位未释放）；
  - 真实工程 `KyberLinkPCB.epro2` 实测：5 片打样自动切换基础库净省 ¥10.82，500 片量产自动触发 `VOLUME_BREAKEVEN_GUARD`（`breakeven_qty=11`）避免净亏 ¥471.92，同时缺货/停产与 `C99` 伪编号无条件强制修复。
- **确定性多板 SCH↔PCB 交叉审计 & 嘉立创 SMT 坐标（CPL）导出（`eprj3/pcb.py`）**：
  - 原生解析 V3 `PCB` 文档（`*.epcb2` & `*.epru`），支持 `BOARD → SCH → SCH_PAGE` 多板作用域解耦、`CANVAS` 原点偏移与 `mil → mm` 换算、`LAYER` 顶底层识别、角度 `[0,360)` 归一化、多部件合并及机械孔过滤；
  - 实测 4 个真实外部工程：`easyeda-eprj3-format` (12/12)、`Entrylens` (74/74)、`KyberLinkPCB` 双板 (136/136) 100% 同步通过，并在 4 子板 `Tianmengxing.epro2` (227 器件) 中精准捕获原理图 `E1` vs PCB `D6` 真实未同步缺陷。
- **BOM 供应链健康评分（0–100 / A–F）、已验证 AVL 第二供源、跨封装建议与交互仪表盘升级**：
  - 新增 5 维度 `compute_health_score`、Top-2 已验证安全备选 `alternate_parts`、下一档 SMD 封装改板降本建议 `cross_package_hints`（Case 2 `C1` 自动提示 `0603 → 0805` 基础库 `C440198`）；
  - `reporting.py` 升级内联零 CDN SVG 成本曲线、健康分 KPI、跨封装建议卡、AVL 列及防 XSS 转义的浏览器一键导出 BOM CSV / 复制 LCSC 清单；
  - CLI 新增 `cross-check` / `export-cpl` / `--strategy` / `--export-cpl`，MCP Server 扩展至 **9 个标准工具**。
- **验证**：新增 `tests/test_v03_volume_avl_pcb.py`（7 项专项测试），全量 **53/53 项自动化测试** 100% 通过，AST 静态审计 0 未用导入 / 0 裸异常，边缘 Fuzz 0 异常。

## 2026-12-26 · Phase 10 — 第 5 轮全库逐行审查 + 对抗性深度 Fuzzing（13 项高危/边界缺陷清零）
- **单位解析与安全隐患修复**：
  - 修复 `parse_current_a` 在 Python Unicode `IGNORECASE` 下匹配希腊字母 `μ`（U+03BC）却未乘 `1e-6`、导致 `"100μA"` 被误算为 `100A`（100 万倍偏差！）的高危 Bug；
  - 修复 `parse_power_w("1/0W")` 除零异常、`parse_resistance_ohms("阻值:...")` 浮点转换崩溃，以及所有单位解析器/轨压推断器在超大数值输入下的 `inf` 溢出；
  - 修复 `catalog.py` 中 `"稳压二极管"` / `"精密电压基准"` 因包含 `"稳压"` 被误归类为 `ldo` 的分类漏洞；
  - **API Key 安全加固**：`llm/providers.py` 将 Google Gemini API Key 由 URL 查询参数 `?key=...` 迁移至 `x-goog-api-key` 请求头，彻底杜绝异常日志与 Trace 泄露密钥；同时兼容 OpenAI/Anthropic/Google 返回 `usage: null` 或空 token 字段。
- **多板 LLM 决策、容错缓存、CLI & MCP 鲁棒性**：
  - `optimizer.py` 多板 LLM 决策改为优先按 `primitive_id` 匹配，避免双板同位号（如两块板均有 `R1`）互覆盖，并支持混合目标料号组精准核算净收益；
  - `models.py` / `live_pricing.py` 全面加固损坏 `price_tiers` 与损坏 24h 磁盘缓存（`NaN`/`inf`/负价/非整数库存自动降级为缓存未命中）；
  - `mcp/server.py` 严格校验非对象 JSON-RPC 请求（`-32600`）/非对象参数（`-32602`）与缺失必填字段；
  - `cli.py` 自动创建 `--output-html` / `--output-report` 父目录，并支持 `init-policy` 与 `optimize` 读取 `.epro2` 同级目录 `.jlc-bom-pilot.json`；`parser.py`/`patcher.py`/`pcb.py` 全面防护非 dict `attrs`；`reporting.py` 浏览器一键导出补齐保留 IC 的原厂与型号信息。
- **验证**：新增 `test_pass5_comprehensive_audit_regressions`，对抗性 Fuzzing 30 项异常全部清零，全量 **54/54 项自动化测试** 100% 通过，AST 静态检查 0 问题。
