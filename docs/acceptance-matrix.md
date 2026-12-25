# 目标验收表（Target Acceptance Matrix）

本项目面向 **#嘉立创EDA AI生态热身赛（AI Agent 赛道）**，建立以下可自动化复现的量化验收标准：

| 编号 | 验收维度 | 量化验收目标 | 验收方法与复现命令 | 目标状态 |
| :--- | :--- | :--- | :--- | :--- |
| **AC-01** | `.eprj3` 解析与回写合法性 | 3 个测试工程解析准确率 100%；优化回写后 100% 通过 `lceda-pro format validate`（0 ERROR）及内置 V3 一致性校验 | `pytest tests/test_eprj3_parser_patcher.py` & `jlc-bom-pilot verify` | 待验证 |
| **AC-02** | 器件身份与网表守恒 | 优化前后所有器件的 `Unique ID`、位号 `Designator`、坐标、网络拓扑（`NET`）100% 守恒，不破坏 PCB 关联 | `pytest tests/test_agent_e2e.py` | 待验证 |
| **AC-03** | 案例 1（ESP32 IoT 节点）SMT 降本与基础库率 | 基础库覆盖率由 **< 35%** 提升至 **>= 85%**；单次 5 片打样 SMT 换料费降低 **>= 70%** | `jlc-bom-pilot optimize examples/case1_esp32_iot_node --apply` | 待验证 |
| **AC-04** | 案例 2（Type-C PD 20V 供电板）高压电气安全门禁 | 100% 拦截将 20V 总线 50V/25V 电容错降级为 10V/16V 基础库电容的危险建议；安全替换项全部达标 | `jlc-bom-pilot optimize examples/case2_typec_pd_power --apply` | 待验证 |
| **AC-05** | 案例 3（传感器采集板）缺货平替、伪号拦截与料号合并 | 100% 检出并替换零库存/停产器件与 `C99xxxxxxx` 社区伪编号；合并同值不同封装/不同料号的冗余扩展库阻容 | `jlc-bom-pilot optimize examples/case3_sensor_hub_shortage --apply` | 待验证 |
| **AC-06** | 失败安全回滚机制 | 模拟校验失败/写入异常时，100% 自动回滚至备份快照，原工程字节级无损 | `pytest tests/test_eprj3_parser_patcher.py::test_rollback_on_validation_failure` | 待验证 |
| **AC-07** | 嘉立创 EDA 实时联调能力 | 成功通过 `lceda-pro doctor` 与 `batchSearchDevices` 实时获取立创基础库候选器件 | `jlc-bom-pilot catalog-search "10k 0402 基础" --live` | 待验证 |
| **AC-08** | 宿主生态与 MCP / Skill 兼容 | 标准 MCP Server（stdio）通过工具发现与调用自动化测试；提供完整 `skills/jlc-bom-pilot/SKILL.md` | `pytest tests/test_mcp_server.py` | 待验证 |
| **AC-09** | 全球多模型厂商同任务兼容性矩阵 | 统一评测框架支持 10 家全球模型厂商一键跑同任务实测并产出 `COMPATIBILITY_REPORT.md`（提交前由真实 API Key 跑通并归档实测记录） | `python -m eval.run_matrix --config eval/models.json` | 框架就绪 |
