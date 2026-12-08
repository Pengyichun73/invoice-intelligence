import json
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DIST = Path(os.environ.get('FRONTEND_TEST_DIST', ROOT / '.taste-skill' / 'preview'))
OUTPUT = Path(os.environ.get('FRONTEND_TEST_OUTPUT', ROOT / 'artifacts' / 'workspace-experience'))
PAGES = ['dashboard', 'extraction', 'admissions', 'examples', 'semantics', 'alias-annotations',
         'alias-list', 'conflicts', 'indexes', 'evaluations', 'effectiveness', 'model-effectiveness',
         'gold', 'frozen-gold', 'operations', 'audits']


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    errors, writes, scenarios, overflow = [], [], [], []
    candidate_reads = []
    candidate_state = {'revision': 3, 'status': 200}
    permissions = {'gold': True}
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=r'C:\Program Files\Google\Chrome\Application\chrome.exe')
        context = browser.new_context(viewport={'width': 1440, 'height': 1000}, reduced_motion='reduce')

        def intercept(route):
            path = urlparse(route.request.url).path
            if urlparse(route.request.url).hostname != 'workspace.test':
                return route.abort()
            if path.startswith('/api/'):
                if route.request.method != 'GET':
                    writes.append(path)
                    return route.fulfill(status=409, json={'code': 'revision_conflict', 'message': 'Isolated action blocked'})
                if path == '/api/v1/health':
                    return route.fulfill(json={'status': 'ok'})
                if path in ['/api/v1/model-promotion/promotion-fixture', '/api/v1/transactions/candidates/transaction-fixture']:
                    candidate_reads.append(path)
                    if candidate_state['status'] != 200:
                        return route.fulfill(status=candidate_state['status'], json={'code': 'not_found' if candidate_state['status'] == 404 else 'forbidden', 'message': 'Candidate unavailable'})
                    if path.startswith('/api/v1/model-promotion/'):
                        return route.fulfill(json={'candidate_id': 'promotion-fixture', 'revision': candidate_state['revision'], 'status': 'canary',
                                                  'artifact_id': 'artifact-fixture', 'evaluation_run_id': 'evaluation-fixture', 'compatibility_errors': []})
                    return route.fulfill(json={'candidate_transaction_id': 'transaction-fixture', 'revision': candidate_state['revision'], 'status': 'confirmed',
                                              'assessment_id': 'assessment-fixture', 'tenant_id': 'tenant-fixture', 'evidence': [], 'created_at': '2026-11-26T00:00:00Z'})
                if path == '/api/v1/memory/gold/sources' and not permissions['gold']:
                    return route.fulfill(status=403, json={'code': 'forbidden', 'message': 'Access denied'})
                if path in ['/api/v1/runs', '/api/v1/invoice-batches', '/api/v1/evaluations/jobs']:
                    return route.fulfill(json=[])
                if path in ['/api/v1/memory/admissions', '/api/v1/memory/examples', '/api/v1/memory/conflicts',
                            '/api/v1/memory/audits', '/api/v1/memory/gold/sources']:
                    return route.fulfill(json={'items': [], 'next_cursor': None, 'next_offset': None})
                if path == '/api/v1/runs/run-fixture':
                    return route.fulfill(json={'run_id': 'run-fixture', 'document_id': 'doc-fixture', 'status': 'completed', 'validation_route': 'accepted'})
                if path == '/api/v1/runs/run-fixture/result':
                    fields = ['invoice_unique_code', 'company_name', 'invoice_collection_type_desc', 'invoice_number',
                              'po_number', 'bookkeeping_datetime', 'buyer_name', 'attribute_1', 'seller_name',
                              'invoice_total_amount', 'invoice_total_tax_amount', 'invoice_total_tax_price', 'invoice_date',
                              'currency', 'is_seal', 'invoice_remark', 'batch_code', 'voucher_number']
                    return route.fulfill(json={'result': {'invoice': dict.fromkeys(fields), 'field_evidence': [], 'anomalies': []}})
                if path.startswith('/api/v1/training/jobs/training-'):
                    return route.fulfill(json={'job_id': path.rsplit('/', 1)[-1], 'status': 'running', 'revision': 7,
                                              'dataset_version': 'fixture', 'model_version': 'fixture', 'training_run_id': 'fixture'})
                return route.fulfill(status=503, json={'code': 'service_unavailable', 'message': 'Isolated dependency unavailable'})
            file = DIST / path.lstrip('/') if path.startswith('/assets/') else DIST / 'index.html'
            if not file.is_file() or not file.resolve().is_relative_to(DIST.resolve()):
                return route.fulfill(status=404)
            kind = 'text/javascript' if file.suffix == '.js' else 'text/css' if file.suffix == '.css' else 'text/html'
            route.fulfill(body=file.read_bytes(), content_type=kind)

        context.route('**/*', intercept)
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto('https://workspace.test/#dashboard', wait_until='networkidle')
        page.locator('.task-launcher a').first.wait_for()
        assert page.locator('.task-launcher a').count() == 6
        sizes = [(1440, 1000, 100), (1024, 900, 100), (768, 1024, 100), (390, 844, 100), (320, 844, 100), (812, 375, 100), (390, 844, 200)]
        for width, height, scale in (sizes[:1] if '--quick' in sys.argv else sizes):
            page.set_viewport_size({'width': width, 'height': height})
            page.evaluate('(scale) => document.documentElement.style.fontSize = `${scale}%`', scale)
            for theme in ['light', 'dark']:
                if page.locator('html').get_attribute('data-theme') != theme:
                    page.get_by_role('button', name='切换深色主题' if theme == 'dark' else '切换浅色主题', exact=True).click()
                for key in PAGES:
                    page.evaluate('(key) => { location.hash = key }', key)
                    page.wait_for_load_state('networkidle')
                    page.locator(f'[data-workspace-page="{key}"] h1').wait_for()
                    if page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'):
                        elements = page.evaluate('''() => [...document.querySelectorAll('main *')].filter(el => {
                            const rect = el.getBoundingClientRect(); return rect.width && rect.right > innerWidth + 1
                        }).slice(0, 6).map(el => `${el.tagName}.${el.className}`)''')
                        overflow.append({'page': key, 'width': width, 'theme': theme, 'scale': scale, 'elements': elements})
                    scenarios.append({'page': key, 'width': width, 'height': height, 'theme': theme, 'scale': scale})
                    if width in [1440, 390] and scale == 100:
                        page.screenshot(path=str(OUTPUT / f'{key}-{theme}-{width}.png'), full_page=True)
        (OUTPUT / 'browser-checkpoint.json').write_text(json.dumps({'scenarios': len(scenarios), 'overflow': overflow, 'errors': errors, 'writes': writes}, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'scenarios': len(scenarios), 'overflow': overflow, 'errors': errors}, ensure_ascii=False), flush=True)
        page.evaluate('document.documentElement.style.fontSize = "100%"')
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.evaluate('location.hash = "extraction?flow=invoice&step=upload"')
        page.wait_for_load_state('networkidle')
        assert page.locator('.task-step-blocked').count() >= 2
        page.get_by_role('link', name='切换专业视图', exact=True).click()
        assert 'mode=expert' in page.url and '#extraction' in page.url
        page.get_by_role('link', name='继续任务向导', exact=True).click()
        assert 'mode=expert' not in page.url and '#extraction' in page.url
        page.keyboard.press('Control+k')
        page.get_by_role('searchbox', name='检索功能', exact=True).fill('索引')
        page.keyboard.press('Enter')
        page.wait_for_load_state('networkidle')
        assert '#indexes' in page.url
        page.go_back(wait_until='networkidle')
        assert '#extraction' in page.url
        page.goto('https://workspace.test/#extraction?flow=invoice&step=result&runId=run-fixture', wait_until='networkidle')
        page.locator('.all-fields-overview summary').click()
        page.get_by_role('heading', name='完整字段结果', exact=True).wait_for()
        page.reload(wait_until='networkidle')
        page.locator('.all-fields-overview summary').click()
        page.get_by_role('heading', name='完整字段结果', exact=True).wait_for()
        assert 'runId=run-fixture' in page.url
        for kind, reference, identifier, title, query in [
            ('promotion', 'candidateId', 'promotion-fixture', '查询晋升候选', '查询晋升候选 ID'),
            ('transaction', 'transactionId', 'transaction-fixture', '查询交易候选', '查询交易候选 ID'),
        ]:
            candidate_state['revision'] = 3
            candidate_state['status'] = 200
            page.goto(f'https://workspace.test/#operations?flow=operation&step=inspect&jobType={kind}&{reference}={identifier}', wait_until='networkidle')
            page.locator('.record-list').filter(has=page.get_by_text(identifier, exact=True)).wait_for()
            before_reload = len(candidate_reads)
            candidate_state['revision'] = 4
            page.reload(wait_until='networkidle')
            page.locator('.record-list').filter(has=page.get_by_text(identifier, exact=True)).wait_for()
            assert len(candidate_reads) == before_reload + 1
            assert 'revision 4' in page.locator('main').inner_text()
            assert page.get_by_label(query, exact=True).input_value() == identifier
            candidate_state['status'] = 404
            page.get_by_role('button', name=title, exact=True).click()
            page.wait_for_load_state('networkidle')
            assert page.locator('article.record-list').count() == 0
            assert page.get_by_label(query, exact=True).input_value() == identifier
            candidate_state['status'] = 200
            page.get_by_role('button', name=title, exact=True).click()
            page.wait_for_load_state('networkidle')
            page.locator('.record-list').filter(has=page.get_by_text(identifier, exact=True)).wait_for()
            candidate_state['status'] = 403
            page.get_by_role('button', name=title, exact=True).click()
            page.wait_for_load_state('networkidle')
            assert page.locator('article.record-list').count() == 0
            assert not writes
        page.goto('https://workspace.test/#operations?flow=operation&step=inspect&jobType=training&jobId=training-fixture', wait_until='networkidle')
        page.get_by_text('training-fixture', exact=True).last.wait_for()
        assert not writes
        page.get_by_placeholder('填写取消原因').fill('隔离草稿保留检查')
        page.get_by_role('link', name='切换专业视图', exact=True).click()
        assert page.get_by_placeholder('填写取消原因').input_value() == '隔离草稿保留检查'
        page.locator('.workspace-sidebar').get_by_role('link', name='审计记录', exact=True).click()
        page.locator('[data-workspace-page="audits"] h1').wait_for()
        page.locator('.workspace-sidebar').get_by_role('link', name='后台操作', exact=True).click()
        page.get_by_placeholder('填写取消原因').wait_for()
        assert page.get_by_placeholder('填写取消原因').input_value() == '隔离草稿保留检查'
        page.evaluate('location.hash = "operations?flow=operation&step=inspect&jobType=training&jobId=training-second"')
        draft_dialog = page.get_by_role('dialog', name='切换对象前，确认未保存内容', exact=True)
        draft_dialog.wait_for()
        draft_dialog.get_by_role('button', name='继续编辑', exact=True).click()
        assert page.get_by_placeholder('填写取消原因').input_value() == '隔离草稿保留检查'
        page.get_by_role('button', name='收起侧栏', exact=True).click()
        assert page.locator('.sidebar-collapsed').count() == 1
        page.on('dialog', lambda dialog: dialog.accept())
        page.reload(wait_until='networkidle')
        assert page.locator('.sidebar-collapsed').count() == 1
        permissions['gold'] = False
        page.goto('https://workspace.test/#gold', wait_until='networkidle')
        page.reload(wait_until='networkidle')
        try:
            page.locator('[data-workspace-page="dashboard"] h1').wait_for(timeout=5000)
        except Exception:
            print(json.dumps({'url': page.url, 'errors': errors, 'headings': page.locator('h1').all_text_contents(), 'text': page.locator('body').inner_text()[:800]}, ensure_ascii=False), flush=True)
            page.screenshot(path=str(OUTPUT / 'permission-failure.png'), full_page=True)
            raise
        assert page.locator('.workspace-sidebar a[href="#gold"]').count() == 0
        assert page.locator('.task-launcher a').count() == 5
        report = {'scenarios': len(scenarios), 'overflow': overflow, 'errors': errors, 'unexpected_writes': writes,
                  'checks': ['six-task-entrypoints', 'mode-switch', 'blocked-steps', 'feature-search', 'browser-back', 'run-reload', 'training-reload', 'sidebar-preference', 'draft-retained-between-pages', 'object-change-cancel', 'gold-permission-filter', 'promotion-get-reload', 'transaction-get-reload', 'latest-candidate-revision', 'candidate-read-404-retry', 'candidate-read-403-no-stale-actions']}
        (OUTPUT / 'browser-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        browser.close()
        print(json.dumps(report, ensure_ascii=False))
        assert not errors, errors
        assert not overflow, overflow


if __name__ == '__main__':
    main()
