# 目标验收表（Target Acceptance Matrix）

本项目面向 **#嘉立创EDA AI生态热身赛（AI Agent 赛道）**，建立以下可自动化复现的量化验收标准（已于本机 `lceda-pro` v4.1.140.8cc86230 及 GitHub Actions Python 3.10 / 3.12 / 3.13 CI 矩阵实测验证）：

| 编号 | 验收维度 | 量化验收目标 | 实测结果 | 验收复现命令 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :---: |
| **AC-01** | `.eprj3` / `.epro2` 解析与回写合法性 | 4 个测试工程及 `.epro2` 归档解析 100% 准确；回写后通过 `lceda-pro format validate`（0 ERROR, 0 WARNING） | 4/4 工程回写前后均为 `ok=true, error=0, warning=0`；`.epro2` 双向打包回读通过 | `jlc-bom-pilot verify examples/case1_esp32_iot_node` | **PASS** |
| **AC-02** | 器件身份与网表守恒 | 优化前后 `Unique ID`、位号、坐标、网络拓扑（`NET`）与导线数 100% 守恒（含多部件/多图页防碰撞） | 4/4 工程 `engineering_conservation` 全项通过 | `python -m unittest tests/test_eprj3_parser_patcher.py -v` | **PASS** |
| **AC-03** | 案例 1（ESP32 IoT 节点）SMT 降本 | 基础库覆盖率 `< 35%` → `>= 85%`；换料费降幅 `>= 70%` | 基础库 **10.0% → 90.0%**；换料费 **¥180 → ¥20 (-88.9%)**；综合省 **¥161.29** | `jlc-bom-pilot optimize examples/case1_esp32_iot_node` | **PASS** |
| **AC-04** | 案例 2（Type-C PD 20V 供电板）高压门禁 | 100% 拦截 20V 轨 0603 电容 C1 降级为 10V/25V 基础库；安全升级 C2/C3/R1-R3/U2 | C1 成功拦截 `C19702`(10V)/`C96446`(25V) 并保留；C2→`C440198`(50V)、C3→`C307331`(50V)；基础库 **0% → 75%** | `jlc-bom-pilot optimize examples/case2_typec_pd_power` | **PASS** |
| **AC-05** | 案例 3（传感器采集板）缺货/伪号/合并 | 100% 清除伪编号 `C9900003397` 与 2 颗缺货器件；3 种 10k 0402 合并为 1 种 | 伪编号 1→0，缺货 2→0，R3/R4/R5 合并为 `C25744`，基础库 **0% → 88.9%**，省 **¥160.28** | `jlc-bom-pilot optimize examples/case3_sensor_hub_shortage` | **PASS** |
| **AC-06** | 案例 4（24V 电机驱动板）半导体 SOA 与热门禁 | 拦截 3A `SS34` 降级 1A `SS14`、拦截 24V 轨 25V/10V 电容；安全升级 `SS34`/`AO3400A`/`C1`/`C2` | D1 拦截 `C2480`(1A) 并升级 `C8678`(3A)；Q1→`C20917`；C3 安全保留；基础库 **0% → 75%**，省 **¥122.06** | `jlc-bom-pilot optimize examples/case4_motor_24v_driver` | **PASS** |
| **AC-07** | 基线消融实验对比（A/B） | 量化对比无门禁基线 vs JLC-BOM-Pilot 烧板隐患率与降本收益 | 无门禁基线触发 **9 起致命电气隐患**；JLC-BOM-Pilot 拦截 27 项危险候选，**0 隐患**，4 板累计省 **¥544.50** | `python eval/ablation_benchmark.py` | **PASS** |
| **AC-08** | 失败自动回滚与工程策略锁 | 校验失败自动字节级回滚；支持 `--lock`/`--protect-net`/`--min-stock`/`--derating` 与 `.jlc-bom-pilot.json` | 损坏回滚、`rollback` CLI、策略锁与 ReAct 异常自恢复全项通过 | `python -m unittest tests/test_audit_regressions.py -v` | **PASS** |
| **AC-09** | 嘉立创 EDA 实时会话两段式替换 + DRC | 攻克 `REPLACE_REJECTED` (>5% 外框容差)，实机完成两段式替换、`Unique ID` 守恒与 `sch_Drc` 零错误 | 实机 `lceda-pro` v4.1.140 会话 1.62s 完成 R1/U1 替换，`Unique ID` 100% 守恒，DRC `errorCount=0` | `jlc-bom-pilot doctor` & `jlc-bom-pilot live-optimize --apply` | **PASS** |
| **AC-10** | 宿主生态（MCP / Skill / CI / 可视化交付） | 9 个 MCP 工具（支持 `.epro2`、`live_pricing`、`strategy`、`cross-check`、`export-cpl`）、Agent Skill、内联 SVG + 一键导出 HTML 仪表盘、SMT BOM/CPL CSV 及 GitHub Actions Python 3.10/3.12/3.13 CI 全绿 | 54/54 自动化测试通过；GitHub Actions 3 版本 CI 矩阵全绿 | `jlc-bom-pilot demo --no-eda-verify` | **PASS** |
| **AC-11** | 真实复杂外部 `.epro2`/`.eprj3` 工程 + 实时价库闭环 | 在真实公开复杂 `.epro2`（含 `.epru`）工程上拉取实时库存与阶梯价（24h 缓存 + 离线回退），完成优化、差分 `format validate` 零新增错误与 `.epro2` 重打包回读 | 实测 4 个真实公开工程（最大 227 器件 / 10 图页 `天猛星扩展板.epro2` 省 ¥900.56，136 器件 `KyberLinkPCB.epro2` 提升基础库 +26.4%），100% 守恒且新增 0 Error | `python -m unittest tests/test_real_epro2_and_pricing.py -v` | **PASS** |
| **AC-12** | 批量盈亏平衡防倒挂 + AVL/健康分 + 多板 SCH↔PCB 审计与 CPL 导出 | 按下单片数盈亏平衡点保护量产成本（缺货/伪号始终强制修复）；输出 0-100 健康分、Top-2 已验证 AVL、跨封装建议；多板 SCH↔PCB 审计零跨板碰撞并导出标准 `mm` CPL CSV | 实测 `KyberLinkPCB` 500 片自动避损 ¥471.92；实测 4 真实外部板 3 块 100% 同步并在 `Tianmengxing` 精准捕获真实 `E1`/`D6` 失配 | `python -m unittest tests/test_v03_volume_avl_pcb.py -v` | **PASS** |
| **AC-13** | 全球多模型厂商同任务兼容性矩阵 | 统一框架支持 10 家全球厂商（及 OpenRouter 单 Key 矩阵）一键跑 4 案并输出 `COMPATIBILITY_REPORT.md` | 评测框架与 4/4 本地基线已验证通过（待接入真实多厂商 API Key 归档最终实测记录） | `python eval/run_matrix.py --config eval/models.example.json --only-configured` | **READY** |
