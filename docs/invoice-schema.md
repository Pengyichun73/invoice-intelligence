# InvoiceExtraction Schema

当前字段由用户明确固定为单一 `InvoiceExtraction`，不再区分 VAT/NonVAT 分支。

## Schema rules

- Excel 未定义必填性：每个字段采用 required-but-nullable，调用方必须提供字段键，未知或
  不适用的值使用 `null`。
- Excel 未定义枚举和数值范围：不增加枚举、金额范围、税率范围或币种约束。
- 编号、代码、账号、PO、供应商编号均使用字符串，避免丢失前导零或产生数值运算语义。
- 金额使用 `Decimal`；开票日期和入账日期均使用 `date`，忽略时分秒。
- `is_seal` 的描述为“DN/CN?”，工作簿未定义布尔或枚举语义，因此保留 nullable string。

2026-11-27 用户明确空值语义：视觉读到的完整 `NULL`（大小写及首尾空白不影响语义）
表示没有值；新提取在 Schema 外的应用／传输边界，将允许为空的字段规范为 JSON `null`，
视觉原文仍保留。CN、DN、0、NULL-05 和包含 NULL 的普通文字不据此转换。
这不修改本 Entity 的字段、类型、必填性或 extra 约束，也不重写历史 Gold／审核事实。
实现和审核边界见[空值语义处理](null-semantics-2026-11-27.md)。

## Model composition

```text
InvoiceExtraction
  = fixed 18-field object
```

模型设置 `extra="forbid"`，Structured Outputs 只能返回声明字段。Schema 版本为 `5.0.0`；
`attribute_2` 已移除。旧 Schema 的 pending Run 不跨版本恢复，必须创建新 Run。
每个字段的 Pydantic `title` 保留原显示名，`description` 存放经确认的字段含义及排除规则；
同一元数据进入视觉 Structured Outputs 和当前字段语义目录，供视觉提取与标签匹配使用。

## Field groups

### InvoiceExtraction

`invoice_unique_code`, `company_name`, `invoice_collection_type_desc`, `invoice_number`,
`po_number`, `bookkeeping_datetime`, `buyer_name`, `attribute_1`, `seller_name`,
`invoice_total_amount`, `invoice_total_tax_amount`, `invoice_total_tax_price`, `invoice_date`,
`currency`, `is_seal`, `invoice_remark`, `batch_code`, `voucher_number`。

历史 `3.0.0` / `4.0.0` 发票结果、审核事实、Gold 和索引保留原始版本；新运行只使用 `5.0.0`，
旧版 19 字段真值不能直接进入新版 18 字段配对评估，须在当前原件上重标。
结果和审核查询使用只读的历史响应类型读取旧 `attribute_2` 及入账时间；新提取和人工修正请求仍
仅接受 18 字段。旧版待审 Run 不能跨 Schema 版本继续提交。

`bookkeeping_datetime`字段名不变，类型改为`date | None`，与`invoice_date`同为日期精度。
新值存储为`YYYY-MM-DD`；明确年月日后可忽略原文时分秒，不补零时，不根据时区偏移换日。
日期标签的“入账／开票”前缀精确隔离，“日期／时间”后缀受控等价；其他变体仍须批准别名。
无法识别的年月日继续待审。旧结果JSON不回写，无数据库列迁移。
