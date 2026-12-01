"""只读统计本轮发送和资格对象，不输出业务值或连接信息。"""

import json
import sys
from datetime import datetime

from sqlalchemy import create_engine, func, select

from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


if __name__ == "__main__":
    started_at = datetime.fromisoformat(sys.argv[1])
    engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            rows = connection.execute(select(
                ModelCallEventRow.operation, ModelCallEventRow.provider, func.count(),
            ).where(ModelCallEventRow.tenant_id == "demo-tenant",
                    ModelCallEventRow.occurred_at >= started_at).group_by(
                        ModelCallEventRow.operation, ModelCallEventRow.provider)).all()
        print(json.dumps({"started_at": started_at.isoformat(), "model_sends": [
            {"operation": operation, "provider": provider, "count": count}
            for operation, provider, count in rows]}, ensure_ascii=True))
    finally:
        engine.dispose()
