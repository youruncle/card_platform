# 全局成本任务

- [x] T001 [US1] 在 apps/api/tests/test_purchase_cost_allocation.py 固定全局分配与同款边界。
- [x] T002 [US1] 在 apps/api/src/card_platform/purchase_cost_allocation.py 实现最大匹配和分级。
- [x] T003 [P] [US2] 在 apps/api/tests/test_purchase_cost_review_postgres.py 验证权限、回滚、证据和并发。
- [x] T004 [US2] 在 apps/api/src/card_platform/purchase_cost_service.py 和 purchase_cost_review.py 复用订单、库存和入账。
- [x] T005 [US3] 在 apps/api/src/card_platform/purchase_cost_api.py 对接批次版本和提交。
- [x] T006 [P] [US3] 在 apps/web 实现批量选择、快照和反馈并验证。
- [x] T007 [US1] 离线评估冻结样本，记录分母、限制及实际增益。
- [x] T008 [US1] 为同款多购随机分配真实订单件，覆盖同单多件、异价、同图异版、库存缺折色和受限实物。
- [x] T009 [US2] 接入自动查单与已同步任务，验证空成本、证据范围、过期查单、费用与快照。
- [x] T010 [US3] 回放 108 张历史样本，在浏览器核对批选、单选和刷新一致性。
- [x] T011 [US3] 按原件摘要补图，独立核对订单正背面，验证缺图、广告、文件损坏、卡号冲突、只读排除与旧快照兼容性。回放记录见 `.specify/bugs/purchase-review-image-evidence/assessment.md`。
