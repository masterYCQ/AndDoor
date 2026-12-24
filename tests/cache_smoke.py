"""R28 在独立浏览器配置中实际读写 IndexedDB。"""
from playwright.sync_api import expect


def check_cache(source):
    context = source.context.browser.new_context()
    page = context.new_page()
    page.set_default_timeout(5000)
    errors = []
    page.on('pageerror',lambda exc:errors.append(str(exc)))
    requests=[]
    page.on('request',lambda request:requests.append(request.url))
    page.goto(source.url)
    card=page.locator('article')
    expect(card).to_have_count(1)
    page.get_by_role('button', name='收藏',exact=True).click()
    page.get_by_role('button',name='目录缓存',exact=True).click()
    panel=page.get_by_role('dialog',name='目录缓存')
    expect(panel).to_contain_text('已缓存 1 个网站')
    personal=page.evaluate('JSON.stringify(localStorage)')
    deletes = []
    page.on('request', lambda r: deletes.append(r.url) if r.method == 'DELETE' else None)
    server = panel.get_by_role('region', name='服务端业务缓存')
    expect(server).to_contain_text('条缓存')
    clear = server.get_by_role('button', name='清除服务端缓存', exact=True)
    clear.click()
    expect(server).to_contain_text('所有成员')
    server.get_by_role('button', name='取消').click()
    assert not deletes
    page.set_viewport_size({'width':390, 'height':844})
    page.route('**/api/v1/cache', lambda route: route.fulfill(status=503, body='{}'))
    server.get_by_role('button', name='刷新状态').click()
    expect(server).to_contain_text('未知')
    page.unroute('**/api/v1/cache')
    server.get_by_role('button', name='重试').click()
    clear.click()
    expect(panel).to_be_in_viewport()
    assert panel.evaluate('el=>el.scrollWidth <= el.clientWidth')
    server.get_by_role('button', name='确认清除').click()
    expect(server).to_contain_text('0 条缓存')
    assert len(deletes) == 1 and deletes[0].endswith('/api/v1/cache')
    expect(panel).to_contain_text('已缓存 1 个网站')
    assert page.evaluate('JSON.stringify(localStorage)') == personal
    page.set_viewport_size({'width':1280, 'height':720})
    requests.clear()
    page.reload()
    expect(card).to_contain_text('团队文档')
    expect(page.get_by_text('正在同步目录…')).to_have_count(0)
    assert any('/catalog/state' in url for url in requests)
    assert not any('/catalog?' in url for url in requests)
    page.route('**/api/v1/catalog**',lambda route:route.abort())
    page.reload()
    expect(page.get_by_role('alert')).to_contain_text('缓存')
    page.get_by_label('搜索网站',exact=True).fill('tdwd')
    expect(card).to_contain_text('团队文档')
    page.unroute('**/api/v1/catalog**')
    reload = page.get_by_role('button',name='重新加载')
    if reload.count():
        try:
            reload.click(timeout=1500)
        except Exception:
            # SSE 或焦点补偿可能已自动刷新目录并移除错误提示。
            pass
    expect(page.get_by_role('alert')).to_have_count(0)
    page.get_by_role('button',name='目录缓存',exact=True).click()
    panel.get_by_role('button',name='清除目录缓存').click()
    expect(panel).to_contain_text('尚未缓存')
    assert page.evaluate('JSON.stringify(localStorage)')==personal
    panel.get_by_role('button',name='重建缓存与索引').click()
    expect(panel).to_contain_text('已缓存 1 个网站')
    page.keyboard.press('Escape')
    expect(card).to_contain_text('团队文档')
    assert page.evaluate('JSON.stringify(localStorage)')==personal
    page.evaluate('''async()=>{await new Promise((resolve,reject)=>{
      const req=indexedDB.open('anydoor.catalog');req.onerror=reject;
      req.onsuccess=()=>{const db=req.result;const tx=db.transaction('snapshots','readwrite');
        tx.objectStore('snapshots').put({invalid:true},'current');tx.oncomplete=()=>{db.close();resolve()};tx.onabort=reject}
    })}''')
    with page.expect_response('**/catalog?*'):
        page.reload()
    expect(card).to_contain_text('团队文档')
    page.add_init_script("Object.defineProperty(window,'indexedDB',{get(){throw new Error('disabled')}})")
    page.reload()
    expect(card).to_contain_text('团队文档')
    with page.expect_response('**/catalog/search',timeout=3000) as search:
        page.get_by_label('搜索网站',exact=True).fill('tdwd fav:true')
    assert search.value.ok
    assert search.value.request.post_data_json == {'terms':[{'field':'','value':'tdwd'}]}
    expect(card.locator('mark')).to_have_text('团队文档')
    card.get_by_role('button',name='编辑',exact=True).click()
    page.get_by_label('网站名称').fill('团队文档更新')
    page.get_by_role('button',name='确认',exact=True).click()
    expect(card).to_contain_text('团队文档更新')
    source.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(source.locator('article')).to_contain_text('团队文档更新')
    card.get_by_role('button',name='编辑',exact=True).click()
    page.get_by_label('网站名称').fill('团队文档')
    page.get_by_role('button',name='确认',exact=True).click()
    expect(card.locator('h2')).to_have_text('团队文档')
    assert not errors,errors
    context.close()
