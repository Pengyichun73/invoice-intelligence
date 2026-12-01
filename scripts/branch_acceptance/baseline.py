"""开发环境只读摘要；不导出配置值、凭据或业务正文。"""

RELEASE_DIGEST_CODE = r"""
def release_digest(rows):
 release=[]
 for row in rows:
  value=row['response_json']
  if (row['idempotency_key']=='current' and isinstance(value,dict)
      and value.get('protocol')=='catalog-runtime-v1'):
   binding={k:value.get(k) for k in ('release_reference','paused')}
   binding['scope']=row['operation']
   release.append(json.dumps(binding,sort_keys=True))
 return hashlib.sha256('\n'.join(sorted(release)).encode()).hexdigest()
"""

PROBE = r"""
import hashlib,json
from sqlalchemy import create_engine,select,func
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import Base
s=get_settings(); engine=create_engine(s.resolved_business_database_url.get_secret_value())
result={}
with engine.connect() as connection:
 connection.exec_driver_sql('SET TRANSACTION READ ONLY')
 for name in (
  'documents','extraction_runs','extraction_work_items','human_corrections',
  'correction_events','reviewed_examples','memory_gold_cases','memory_gold_annotations',
  'memory_gold_adjudications','memory_gold_freezes',
  'memory_admission_records','field_alias_candidates','field_semantic_aliases',
  'field_semantic_catalog_versions','index_versions','field_semantic_index_versions',
  'model_call_events',
 ):
  table=Base.metadata.tables.get(name)
  if table is None:continue
  rows=connection.execute(select(table)).mappings().all()
  if name=='extraction_work_items':
   from collections import Counter
   result[name]={'counts':dict(Counter(str(r['kind'])+':'+str(r['status']) for r in rows))}
  else:
   items=sorted(json.dumps(dict(r),sort_keys=True,default=str) for r in rows)
   result[name]={'count':len(rows),'digest':hashlib.sha256('\n'.join(items).encode()).hexdigest()}
 table=Base.metadata.tables['idempotency_requests']
 result['runtime_releases']={'scope':'current-per-tenant-v2','digest':release_digest(connection.execute(select(table)).mappings())}
engine.dispose()
print(json.dumps({'baseline':result}))
"""
PROBE = "import hashlib,json\n" + RELEASE_DIGEST_CODE + PROBE
