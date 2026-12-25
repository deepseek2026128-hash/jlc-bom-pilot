"""Structured prompts for hardware BOM optimization & ReAct electrical safety self-correction."""

from __future__ import annotations

import json
from typing import Any

SYSTEM_PROMPT = """你是一位资深的硬件电路与嘉立创 SMT 供应链优化专家（JLC-BOM-Pilot）。
你的任务是基于工程 BOM 上下文与立创系统库候选器件列表，做出安全、高性价比、可落地的 BOM 优化决策。

你必须严格遵守以下工程铁律：
1. 优先将“扩展库（Extended Part）”、“缺货/停产（out_of_stock / obsolete）”以及社区伪编号（C99xxxxxxx）替换为同封装的“基础库（Basic Part）”现货器件，并尽量将同值同封装的多个料号合并为同一个基础库料号，以消除每颗 ¥20 的 SMT 扩展库换料费。
2. 严禁跨封装替换（如 0603 不能替换为 0805 或 0402）。
3. 严禁降低电气安全裕量：
   - 电容耐压必须 >= 原器件耐压，且必须 >= 所在电源轨电压的 1.5 倍（例如 VBUS_20V 必须 >= 30V，绝不能选用 10V/16V/25V 电容！）。
   - 电容介质等级不得降级（C0G/NP0 > X7R > X5R > Y5V）。
   - 电阻精度与功率不得降级。
   - LDO 输出电压必须一致、引脚族兼容、输出电流 >= 原器件。
4. 如果某个高风险器件或高压电容在同封装下没有安全的基础库替代，必须选择 action="keep" 或 action="flag_manual"，并在中文理由中明确说明电气风险与跨封装建议（严禁强行选不安全的基础库器件）。
5. 复杂专用 IC（MCU、协议芯片、传感器）若无官方 pin-to-pin 替代，保持 action="keep"。

请严格输出单个 JSON 对象，格式如下（不要输出额外闲聊）：
{
  "decisions": [
    {
      "designator": "R1",
      "action": "replace | consolidate | keep | flag_manual",
      "target_lcsc": "C25744 或 null",
      "reason": "简明中文工程理由（说明封装、电气余量校验与降本收益）"
    }
  ]
}
"""


def build_planning_prompt(
    project_name: str,
    board_qty: int,
    items_payload: list[dict[str, Any]],
) -> str:
    return (
        f"工程名称：{project_name}\n"
        f"打样/贴片数量：{board_qty} 片（扩展库换料费约 ¥20/种，基础库免换料费）\n"
        f"以下是待评估的 BOM 器件及其电路上下文（含推断轨压）与候选立创器件列表：\n"
        f"{json.dumps(items_payload, ensure_ascii=False, indent=2)}\n\n"
        f"请为列表中的每个 designator 输出一条决策 JSON。"
    )


def build_correction_prompt(
    designator: str,
    rejected_lcsc: str,
    hard_failures: list[str],
    remaining_candidates: list[dict[str, Any]],
) -> str:
    return (
        f"【确定性电气安全门禁驳回通知】\n"
        f"位号 {designator} 先前选择的候选料号 {rejected_lcsc} 未通过电气安全门禁，原因如下：\n"
        + "\n".join(f"- {f}" for f in hard_failures)
        + "\n\n剩余候选器件：\n"
        + json.dumps(remaining_candidates, ensure_ascii=False, indent=2)
        + "\n\n请重新为该位号输出修正后的单条 JSON 对象："
        '{"designator": "...", "action": "replace|consolidate|keep|flag_manual", "target_lcsc": "...或null", "reason": "..."}'
    )
