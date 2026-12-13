# 成本查价的唯一完整流水线索

- Slug — purchase-cost-title-serial-hint
- 评估 — assessment.md
- 状态 — applied

完整搜索进入最终未匹配结果时，只对唯一的合格候选改善提示。候选必须满足现有评分的完整标题流水一致标记，且只缺完整平行名，既有来源、占用和金额保护继续成立。提示明确说明证据来自标题，仍需核对同一实卡及版本。

生产修改位于 apps/api/src/card_platform/purchase_cost_service.py。认证 HTTP 回归在 apps/api/tests/test_purchase_cost_postgres.py，Web 和移动端通过已有结果消费路径的受控测试验证提示与回退后的最终响应。修改沿用现有响应字段，没有新增查询、模型调用或确认路径。

首次生成的补丁有上下文冲突，协调 Codex 校正后交回实施角色运行红绿与完整回归。真正自动补录以及另一笔漏录的生产根因仍是独立工作。
