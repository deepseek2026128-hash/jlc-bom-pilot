# 目标验收表（Target Acceptance Matrix）

本项目面向 **#嘉立创EDA AI生态热身赛（AI Agent 赛道）**，建立以下可自动化复现的量化验收标准（已于 2026-12-25 在本机 `lceda-pro` v4.1.140.8cc86230 实测验证）：

| 编号 | 验收维度 | 量化验收目标 | 实测结果 | 验收复现命令 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :---: |
| **AC-01** | `.eprj3` 解析与回写合法性 | 3 个测试工程解析 100% 准确；回写后通过 `lceda-pro format validate`（0 ERROR, 0 WARNING） | 3/3 工程回写前后均为 `ok=true, error=0, warning=0` | `python -m jlc_bom_pilot verify examples/case1_esp32_iot_node` | **PASS** |
| **AC-02** | 器件身份与网表守恒 | 优化前后 `Unique ID`、位号、坐标、网络拓扑（`NET`）与导线数 100% 守恒 | 3/3 工程 `engineering_conservation` 全项通过 | `python -m unittest tests/test_eprj3_parser_patcher.py -v` | **PASS** |
| **AC-03** | 案例 1（ESP32 IoT 节点）SMT 降本 | 基础库覆盖率 `< 35%` → `>= 85%`；换料费降幅 `>= 70%` | 基础库 **10.0% → 90.0%**；换料费 **¥180 → ¥20 (-88.9%)**；综合省 **¥161.29** | `python -m jlc_bom_pilot optimize examples/case1_esp32_iot_node` | **PASS** |
| **AC-04** | 案例 2（Type-C PD 20V 供电板）高压门禁 | 100% 拦截 20V 轨 0603 电容 C1 降级为 10V/25V 基础库；安全升级 C2/C3/R1-R3/U2 | C1 成功拦截 `C19702`(10V)/`C96446`(25V) 并保留；C2→`C440198`(50V)、C3→`C307331`(50V)；基础库 **0% → 75%** | `python -m jlc_bom_pilot optimize examples/case2_typec_pd_power` | **PASS** |
| **AC-05** | 案例 3（传感器采集板）缺货/伪号/合并 | 100% 清除伪编号 `C9900003397` 与 2 颗缺货器件；3 种 10k 0402 合并为 1 种 | 伪编号 1→0，缺货 2→0，R3/R4/R5 合并为 `C25744`，基础库 **0% → 88.9%**，省 **¥160.28** | `python -m jlc_bom_pilot optimize examples/case3_sensor_hub_shortage` | **PASS** |
| **AC-06** | 失败安全回滚机制 | 校验失败/文件损坏时 100% 字节级自动回滚至快照 | 模拟损坏后字节级无损恢复，复检 PASS | `python -m unittest tests/test_eprj3_parser_patcher.py -v` | **PASS** |
| **AC-07** | 嘉立创 EDA 实时联调能力 | 成功通过 `lceda-pro doctor` 与 `batchSearchDevices` 实时获取立创基础库 | `doctor` 4ms 连通；`--live` 实测拉取系统库器件成功 | `python -m jlc_bom_pilot catalog-search "10k 0402 基础" --live` | **PASS** |
| **AC-08** | 宿主生态与 MCP / Skill 兼容 | 标准 MCP Server（stdio）通过工具列表与调用测试；提供完整 `SKILL.md` | 5 个 MCP 工具初始化、列举、调用全通过 | `python -m unittest tests/test_mcp_server.py -v` | **PASS** |
| **AC-09** | 全球多模型厂商同任务兼容性矩阵 | 统一框架支持 10 家全球模型厂商一键同任务实测并生成 `COMPATIBILITY_REPORT.md` | 框架与本地基线 3/3 实测通过（待填入在线厂商 API Key 跑通并归档） | `python -m eval.run_matrix --config eval/models.example.json --only-configured` | **READY** |
