# InvoiceExtraction Schema

当前字段由用户明确固定为单一 `InvoiceExtraction`，不再区分 VAT/NonVAT 分支。

## Schema rules

- Excel 未定义必填性：每个字段采用 required-but-nullable，调用方必须提供字段键，未知或
  不适用的值使用 `null`。
- Excel 未定义枚举和数值范围：不增加枚举、金额范围、税率范围或币种约束。
- 编号、代码、账号、PO、供应商编号均使用字符串，避免丢失前导零或产生数值运算语义。
- 金额使用 `Decimal`；开票日期使用 `date`；入账日期使用 `datetime`。
- `is_seal` 的描述为“DN/CN?”，工作簿未定义布尔或枚举语义，因此保留 nullable string。

## Model composition

```text
InvoiceExtraction
  = fixed 18-field object
```

模型设置 `extra="forbid"`，Structured Outputs 只能返回声明字段。Schema 版本为 `4.0.0`；
`attribute_2` 已移除。旧 Schema 的 pending Run 不跨版本恢复，必须创建新 Run。
每个字段的 Pydantic `title` 保留原显示名，`description` 存放经确认的字段含义及排除规则；
同一元数据进入视觉 Structured Outputs 和当前字段语义目录，供视觉提取与标签匹配使用。

## Field groups

### InvoiceExtraction

`invoice_unique_code`, `company_name`, `invoice_collection_type_desc`, `invoice_number`,
`po_number`, `bookkeeping_datetime`, `buyer_name`, `attribute_1`, `seller_name`,
`invoice_total_amount`, `invoice_total_tax_amount`, `invoice_total_tax_price`, `invoice_date`,
`currency`, `is_seal`, `invoice_remark`, `batch_code`, `voucher_number`。

历史 `3.0.0` 发票结果、审核事实、Gold 和索引保留原始版本；新运行只使用 `4.0.0`，
旧版 19 字段真值不能直接进入新版 18 字段配对评估，须在当前原件上重标。
结果和审核查询使用只读的历史响应类型读取旧 `attribute_2`；新提取和人工修正请求仍
仅接受 18 字段。旧版待审 Run 不能跨 Schema 版本继续提交。
