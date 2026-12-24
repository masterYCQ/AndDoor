"""使用临时数据库和本机 Edge 验证构建产物及服务重启。"""
import os
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / 'backend'


@contextmanager
def server(env, port):
    url = f'http://127.0.0.1:{port}'
    process = subprocess.Popen([str(BACKEND / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')),
        '-m', 'uvicorn', 'app.main:app', '--port', str(port), '--no-access-log'], cwd=BACKEND, env=env)
    try:
        for _ in range(150):
            if process.poll() is not None:
                raise RuntimeError('服务提前退出')
            try:
                with urlopen(url + '/api/v1/catalog', timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            raise TimeoutError('服务启动超时')
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)


def check(browser, url):
    page = browser.new_page(viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    page.on('console', lambda event: errors.append(event.text) if event.type == 'error' else None)
    page.set_default_timeout(4000)
    page.goto(url)

    def click(name):
        page.get_by_role('button', name=name, exact=True).click()

    def layout():
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

    click('新增分类')
    page.get_by_label('分类名称').fill('研发')
    click('确认')
    click('研发')
    click('添加网站')
    page.get_by_label('网址', exact=True).fill('https://example.com:8443/docs')
    page.get_by_label('网站名称').fill('团队文档')
    click('确认')
    card = page.locator('article')
    expect(card).to_contain_text('研发')
    layout()
    click('分类管理')
    modal = page.get_by_role('dialog')
    assert modal.get_by_role('button',name='删除分类未分类').count() == 0
    modal.locator('.group').last.drag_to(modal.locator('.group').first)
    click('保存排序')
    expect(page.locator('.filters button').nth(1)).to_have_text('研发')
    click('分类管理')
    click('重命名研发')
    page.get_by_label('新分类名称').fill('开发')
    click('保存名称')
    expect(card).to_contain_text('开发')
    click('收藏')
    from cache_smoke import check_cache
    check_cache(page)
    page.reload()
    click('我的收藏')
    expect(card).to_contain_text('团队文档')
    page.keyboard.press('/')
    search = page.get_by_label('搜索网站')
    expect(search).to_be_focused()
    with page.expect_worker() as active_worker:
        search.fill('tdwd')
    assert 'search-worker' in active_worker.value.url
    expect(card.locator('mark')).to_contain_text('团队文档')
    search.fill('tuanduiwendang')
    expect(card).to_have_count(1)
    search.fill('port:80')
    expect(card).to_have_count(0)
    search.fill('cat:开发 port:8443')
    expect(card).to_have_count(1)
    page.keyboard.press('Escape')
    page.set_viewport_size({'width': 390, 'height': 844})
    search.focus()
    page.keyboard.press('/')
    expect(search).to_have_value('/')
    page.keyboard.press('Escape')
    assert not page.evaluate("performance.getEntriesByType('resource').some(r=>r.name.includes('/gsap-'))")
    with page.expect_response('**/gsap-*.js') as motion:
        page.keyboard.press('Control+k')
    assert motion.value.ok
    panel = page.get_by_role('dialog', name='全局搜索')
    expect(panel).to_be_visible()
    field = panel.get_by_role('searchbox')
    expect(field).to_be_focused()
    field.fill('tdwd fav:true')
    expect(panel.get_by_role('link')).to_have_count(1)
    expect(panel.locator('mark').first).to_have_text('团队文档')
    layout()
    page.keyboard.press('Escape')
    expect(panel).not_to_be_visible()
    page.emulate_media(reduced_motion='reduce')
    click('全局搜索')
    expect(field).to_have_value('')
    field.fill('tdwd')
    expect(panel.get_by_role('link')).to_have_count(1)
    panel.get_by_role('button', name='编辑网站').click()
    expect(page.get_by_label('网站名称')).to_have_value('团队文档')
    page.keyboard.press('Escape')
    expect(page.get_by_role('dialog')).to_have_count(0)
    page.emulate_media(reduced_motion='no-preference')
    click('编辑')
    layout()
    page.get_by_label('网站名称').fill('项目文档')
    click('确认')
    expect(card).to_contain_text('项目文档')
    click('删除')
    click('确认移入回收站')
    expect(card).to_have_count(0)
    click('分类管理')
    click('删除分类开发')
    expect(modal).to_contain_text('1 个网站')
    click('取消')
    click('删除分类开发')
    click('确认删除分类')
    expect(modal).not_to_be_visible()
    expect(page.get_by_role('button', name='开发', exact=True)).to_have_count(0)
    click('回收站')
    click('恢复')
    click('确认')
    expect(page.locator('article').get_by_role('link', name='项目文档')).to_be_visible()
    expect(card).to_contain_text('未分类')
    layout()
    click('批量粘贴')
    page.get_by_role('dialog', name='批量粘贴').get_by_label('每行一个网址', exact=False).fill('example.org\nhttps://example.com:8443/docs\nEXAMPLE.ORG:80\nbad url')
    click('预览网址')
    expect(page.get_by_text('同批重复', exact=True)).to_be_visible()
    expect(page.get_by_text('已收录', exact=True)).to_be_visible()
    expect(page.get_by_text('格式错误，请返回修改')).to_be_visible()
    expect(card).to_have_count(1)
    click('确认导入 1 条')
    expect(page.get_by_role('dialog').get_by_role('status')).to_contain_text('成功 1 · 失败 0 · 跳过 3')
    click('关闭')
    expect(card).to_have_count(2)
    layout()
    page.close()
    assert not errors, errors


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        env = dict(os.environ, ANYDOOR_DATABASE_URL='sqlite+aiosqlite:///' + (Path(tmp)/'test.db').as_posix())
        subprocess.run(
            [
                str(BACKEND / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')),
                '-m',
                'alembic',
                'upgrade',
                'head',
            ],
            cwd=BACKEND,
            env=env,
            check=True,
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge')
            with server(env, port) as url:
                check(browser, url)
            with server(env, port) as url:
                page = browser.new_page()
                page.goto(url)
                expect(page.locator('article')).to_have_count(2)
                original = page.locator('article').filter(has_text='项目文档')
                expect(original.get_by_role('button', name='收藏', exact=True)).to_have_attribute('aria-pressed', 'false')
                from management_smoke import check_management
                check_management(browser, url)
            # 仅调整隔离测试库中的一条回收站记录，重启后验证自动清理与个人数据隔离。
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(Path(tmp)/'test.db')) as db, db:
                expired, kept = [row[0] for row in db.execute('SELECT id FROM websites WHERE deleted_at IS NOT NULL')]
                db.execute('UPDATE websites SET deleted_at=? WHERE id=?', ('2000-01-01T00:00:00+00:00', expired))
            page.evaluate("""([a,b])=>{
                localStorage.setItem('anydoor.favorites.v1',JSON.stringify([a,b]))
                for(const k of ['recent','counted','frequency']) {
                    const v=k==='frequency'?[Date.now()]:Date.now()
                    localStorage.setItem(`anydoor.${k}.v1`,JSON.stringify({[a]:v,[b]:v}))
                }
            }""",[expired,kept])
            with server(env, port) as url:
                page.reload()
                page.wait_for_function("""([a,b])=>['favorites','recent','frequency','counted'].every(k=>{
                    const raw=localStorage.getItem(`anydoor.${k}.v1`)
                    return raw && !raw.includes(a) && raw.includes(b)
                })""",arg=[expired,kept],timeout=4000)
                # 热启动只补取回收站；快照本身不能保留已删除的网站。
                assert page.evaluate('''async () => new Promise((resolve,reject)=>{
                    const request=indexedDB.open('anydoor.catalog'); request.onerror=reject;
                    request.onsuccess=()=>{const db=request.result;
                        const row=db.transaction('snapshots').objectStore('snapshots').get('current');
                        row.onerror=reject;row.onsuccess=()=>{db.close();
                            const {state,page}=JSON.parse(row.result.payload);
                            resolve(state.deleted===1 && page.items.length===state.total-1 &&
                                page.items.every(site=>site.deleted_at===null))}}
                })''')
                reads = []
                page.on('request', lambda req: reads.append(req.url) if '/catalog?' in req.url else None)
                with page.expect_response('**/catalog?*deleted_only=true*'):
                    page.reload()
                assert reads and all('deleted_only=true' in url for url in reads)
                page.get_by_role('button', name='回收站',exact=True).click()
                expect(page.locator('article')).to_have_count(1)
                page.keyboard.press('/')
                expect(page.get_by_label('搜索网站')).to_be_focused()
            browser.close()
        print('Desktop, mobile, browser isolation and restart passed')
