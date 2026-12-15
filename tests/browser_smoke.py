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
    click('收藏')
    page.reload()
    click('我的收藏')
    expect(card).to_contain_text('团队文档')
    page.keyboard.press('/')
    search = page.get_by_label('搜索网站')
    expect(search).to_be_focused()
    search.fill('port:80')
    expect(card).to_have_count(0)
    search.fill('cat:研发 port:8443')
    expect(card).to_have_count(1)
    page.keyboard.press('Escape')
    page.set_viewport_size({'width': 390, 'height': 844})
    click('编辑')
    layout()
    page.get_by_label('网站名称').fill('项目文档')
    click('确认')
    expect(card).to_contain_text('项目文档')
    click('删除')
    click('确认移入回收站')
    expect(card).to_have_count(0)
    click('回收站')
    click('恢复')
    click('确认')
    expect(page.get_by_role('link', name='项目文档')).to_be_visible()
    layout()
    click('批量粘贴')
    page.get_by_label('每行一个网址', exact=False).fill('example.org\nhttps://example.com:8443/docs\nEXAMPLE.ORG:80\nbad url')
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
        subprocess.run(['uv', 'run', '--frozen', 'alembic', 'upgrade', 'head'], cwd=BACKEND, env=env, check=True)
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
            browser.close()
        print('Desktop, mobile, browser isolation and restart passed')
