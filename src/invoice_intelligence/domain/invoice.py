"""Authoritative invoice extraction schema provided by the user."""

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class InvoiceExtraction(BaseModel):
    """Fixed invoice fields; every key is required and its value may be null."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    invoice_unique_code: str | None = Field(
        title="发票唯一编号",
        description="用于唯一标识发票的编号；须有当前证据，不得默认复制发票号。",
    )
    company_name: str | None = Field(
        title="公司名称",
        description="发票相关的公司名称；仅凭公司名不能确定购方或销方角色，不得自动复制购方或销方名称。",
    )
    invoice_collection_type_desc: str | None = Field(
        title="采集方式",
        description="本系统获取或录入发票的方式；不是票面采购方式，原件未提供时不得推断。",
    )
    invoice_number: str | None = Field(
        title="发票号",
        description="发票票面标注的号码；按当前原件读取，不与批次号、凭证号或采购订单号混用。",
    )
    po_number: str | None = Field(
        title="PO号",
        description="与发票关联的采购订单编号；不是发票号，也不是采购方式。",
    )
    bookkeeping_datetime: datetime | None = Field(
        title="入账日期",
        description="发票进入账务记录的日期和时间；不是开票日期或上传日期，不得从开票日期推算。",
    )
    buyer_name: str | None = Field(
        title="购方名称",
        description="发票购买方或受票方的名称；结合购方区域判断，不得取销方名称。",
    )
    attribute_1: str | None = Field(
        title="供应商编号",
        description="供应商在业务系统或单据中的编号；不是供应商名称或发票号码。",
    )
    seller_name: str | None = Field(
        title="销货方名称",
        description="发票销售方或开票方的名称；结合销方区域判断，不得取购方名称。",
    )
    invoice_total_amount: Decimal | None = Field(
        title="金额",
        description="发票金额字段，通常与税额及价税合计分列；不得仅凭数值大小判定是否为未税金额。",
    )
    invoice_total_tax_amount: Decimal | None = Field(
        title="税额",
        description="发票列示的税额合计；不是税率或价税合计。",
    )
    invoice_total_tax_price: Decimal | None = Field(
        title="价税合计",
        description="发票列示的含税合计金额；优先读取当前原件明确标注的值，不得用其他金额代填。",
    )
    invoice_date: date | None = Field(
        title="开票日期",
        description="发票实际开具日期；不是入账日期或上传日期。",
    )
    currency: str | None = Field(
        title="币种",
        description="金额使用的货币名称或代码；排版空格不改变标签含义，单独的金额符号不足以确认币种。",
    )
    is_seal: str | None = Field(
        title="DN/CN",
        description="原始字段标签为 DN/CN，业务取值语义未定义；仅保留当前可见文本，不解释为是否盖章或布尔值。",
    )
    invoice_remark: str | None = Field(
        title="发票备注",
        description="发票中明确位于备注区域或备注标签后的文字；不收纳任意未匹配内容。",
    )
    batch_code: str | None = Field(
        title="批次号",
        description="与该发票关联的批次编号；须有当前证据，不与发票号、PO 号或凭证号混用。",
    )
    voucher_number: str | None = Field(
        title="凭证号",
        description="与发票关联的会计凭证编号；不是发票号，原件没有凭证信息时不得推断。",
    )
