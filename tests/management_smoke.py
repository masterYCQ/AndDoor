"""R24、R26 双浏览器共享顺序、置顶和批量管理验证。"""

from uuid import uuid4

from playwright.sync_api import expect


def check_management(browser, url):
    admin = browser.new_page(viewport={"width": 1440, "height": 900})
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    peer = mobile.new_page()
    errors = []
    for page in (admin, peer):
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(4000)

    def create(path, data):
        result = admin.request.post(
            url + "/api/v1/" + path, data=data, headers={"Idempotency-Key": str(uuid4())}
        )
        assert result.status == 201
        return result.json()["data"]["id"]

    group = create("categories", {"name": "测试目录"})
    create("categories", {"name": "归档"})
    site_ids = {}
    for name in ("alpha", "beta", "gamma"):
        site_ids[name] = create(
            "websites", {"name": name, "url": name + ".example.com", "category_id": group}
        )

    def click(label, page=admin):
        page.get_by_role("button", name=label, exact=True).click()

    def load(page):
        page.goto(url)
        click("测试目录", page)
        expect(page.locator("article")).to_have_count(3)

    load(admin)
    cards = admin.locator("article")
    sort = admin.get_by_label("网站排序")
    sort.select_option(label="手动排序")
    with admin.expect_response("**/api/v1/websites/order") as response:
        cards.last.drag_to(cards.first)
    assert response.value.ok
    expect(cards.first).to_contain_text("alpha")
    load(peer)
    expect(peer.locator("article").first).to_contain_text("alpha")
    sort.select_option(label="添加时间")
    expect(cards.first).to_contain_text("gamma")
    sort.select_option(label="默认排序")
    expect(cards.first).to_contain_text("alpha")
    cards.filter(has_text="beta").get_by_role("button", name="置顶", exact=True).click()
    expect(cards.first).to_contain_text("beta")
    load(peer)
    peer.get_by_label("网站排序").select_option(label="添加时间")
    expect(peer.locator("article").first).to_contain_text("beta")
    click("取消置顶", peer)
    expect(peer.locator("article").first).to_contain_text("gamma")
    load(admin)
    click("批量管理")
    click("全选")
    click("反选")
    for name in ("alpha", "beta"):
        admin.get_by_role("checkbox", name="选择" + name, exact=True).check()
    click("批量收藏")
    favorite = 'article [aria-label="收藏"][aria-pressed="true"]'
    expect(admin.locator(favorite)).to_have_count(2)
    expect(peer.locator(favorite)).to_have_count(0)
    click("我的收藏")
    expect(cards).to_have_count(2)
    first = cards.first.locator("h2").inner_text().strip()
    sort.select_option(label="手动排序")
    cards.first.drag_to(cards.last)
    expect(cards.last.locator("h2")).to_contain_text(first)
    admin.reload()
    click("我的收藏")
    expect(cards.last.locator("h2")).to_contain_text(first)
    sort.select_option(label="手动排序")
    cards.last.get_by_label("上移").click()
    expect(cards.first.locator("h2")).to_contain_text(first)
    load(admin)
    expect(cards.first).to_contain_text("alpha")
    click("批量管理")
    for name in ("alpha", "beta"):
        admin.get_by_role("checkbox", name="选择" + name, exact=True).check()
    click("取消批量收藏")
    expect(admin.locator(favorite)).to_have_count(0)
    # 用浏览器拦截替身制造部分失败，真实网络请求仅指向测试服务。
    requests = []

    def refresh(route):
        requests.append(route.request.url)
        if len(requests) == 2:
            route.fulfill(status=409, json={"message": "测试冲突"})
        else:
            route.fulfill(status=200, json={"data": {}})

    admin.route("**/refresh", refresh)
    click("批量刷新")
    status = admin.get_by_role("dialog").get_by_role("status")
    expect(status).to_contain_text("成功 1 · 失败 1")
    click("重试失败项")
    expect(status).to_contain_text("成功 2 · 失败 0")
    assert len(requests) == 3 and requests[1] == requests[2] != requests[0]
    click("关闭")
    admin.unroute("**/refresh", refresh)
    if admin.get_by_role("button", name="批量管理", exact=True).is_visible():
        click("批量管理")
    for name in ("alpha", "beta"):
        admin.get_by_role("checkbox", name="选择" + name, exact=True).check()
    click("批量修改")
    admin.get_by_label("移动分类").select_option(label="归档")
    admin.get_by_label("批量维护人").fill("测试维护")
    admin.get_by_label("批量联系方式").fill("team@example.com")
    click("保存修改")
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("gamma")
    peer.reload()
    click("归档", peer)
    expect(peer.locator("article")).to_have_count(2)
    expect(peer.locator("article").first).to_contain_text("测试维护")
    peer.get_by_label("筛选维护人").select_option(label="测试维护")
    peer.get_by_label("搜索网站", exact=True).fill("alpha")
    expect(peer.locator("article")).to_have_count(1)
    expect(peer.locator("article").first).to_contain_text("alpha")
    click("清空搜索", peer)
    peer.get_by_label("筛选维护人").select_option(value="")
    click("批量管理", peer)
    click("全选", peer)
    click("批量删除", peer)
    peer.keyboard.press("Escape")
    expect(peer.locator("article")).to_have_count(2)
    click("批量删除", peer)
    click("确认移入回收站", peer)
    expect(peer.locator("article")).to_have_count(0)
    click("回收站", peer)
    expect(peer.locator("article")).to_have_count(2)
    assert peer.evaluate("document.documentElement.scrollWidth<=innerWidth")
    click("网站目录", peer)
    click("测试目录", peer)
    peer.context.route("**/*.example.com/**", lambda route: route.fulfill(body="offline"))
    with peer.expect_popup() as popup, peer.expect_response("**/visit") as visit:
        peer.locator("article h2 a").first.click()
    popup.value.close()
    assert visit.value.ok
    peer.reload()
    click("最近访问", peer)
    expect(peer.locator("article")).to_have_count(1)
    admin.reload()
    click("团队热门")
    period = admin.get_by_label("统计周期", exact=True)
    expect(period).to_have_value("7d")
    for value in ("today", "30d", "all", "7d"):
        with admin.expect_response("**/popular?period=" + value) as report:
            period.select_option(value)
        assert report.value.ok
        expect(cards.first).to_contain_text("gamma")
        expect(cards.first).to_contain_text("第 1 名 · 1 次")
    click("网站目录")
    expect(admin.get_by_role("region", name="团队热门")).to_contain_text("gamma")
    click("团队热门", peer)
    mobile_period = peer.get_by_label("统计周期", exact=True)
    expect(peer.locator("article").first).to_contain_text("gamma")
    deferred = []
    peer.route("**/popular?period=today", lambda route: deferred.append(route))
    with peer.expect_request("**/popular?period=today"):
        mobile_period.select_option("today")
    with peer.expect_response("**/popular?period=all"):
        mobile_period.select_option("all")
    expect(peer.locator("article").first).to_contain_text("gamma")
    deferred[0].fulfill(json={"data": {"period": "today", "items": []}})
    peer.unroute("**/popular?period=today")
    expect(peer.locator("article").first).to_contain_text("gamma")
    peer.route("**/popular?period=30d", lambda route: route.fulfill(status=503), times=1)
    mobile_period.select_option("30d")
    click("重试榜单", peer)
    expect(peer.locator("article").first).to_contain_text("最后访问")
    assert peer.evaluate("document.documentElement.scrollWidth<=innerWidth")
    click("最近访问", peer)
    sibling = peer.context.new_page()
    sibling.goto(url)
    click("最近访问", sibling)
    expect(sibling.locator("article")).to_have_count(1)
    click("移除访问记录", sibling)
    expect(peer.locator("article")).to_have_count(0)
    sibling.close()
    click("常用网站", peer)
    with peer.expect_popup() as reopened:
        peer.locator("article h2 a").first.click()
    reopened.value.close()
    click("最近访问", peer)
    expect(peer.locator("article")).to_have_count(1)
    click("最近访问")
    expect(cards).to_have_count(0)
    # 组合输入与方向键只操作搜索面板，模拟站点由本地路由拦截。
    peer.keyboard.press("Control+k")
    panel = peer.get_by_role("dialog", name="全局搜索")
    expect(panel.get_by_role("heading", name="最近访问")).to_be_visible()
    expect(panel.get_by_role("heading", name="常用网站")).to_be_visible()
    field = panel.get_by_role("searchbox")
    field.fill("http")
    expect(panel.get_by_role("link").nth(1)).to_be_visible()
    field.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
    expect(panel).to_be_visible()
    field.press("ArrowDown")
    expect(panel.get_by_role("link").nth(1)).to_have_attribute("aria-current", "true")
    field.press("ArrowUp")
    expect(panel.get_by_role("link").first).to_have_attribute("aria-current", "true")
    field.fill("gamma")
    expect(panel.get_by_role("link")).to_have_count(1)
    with peer.expect_popup() as opened:
        field.press("Enter")
    opened.value.close()
    expect(panel).not_to_be_visible()
    click("清空最近访问", peer)
    peer.keyboard.press("Escape")
    expect(peer.locator("article")).to_have_count(1)
    click("清空最近访问", peer)
    click("确认清空", peer)
    expect(peer.locator("article")).to_have_count(0)
    assert peer.evaluate("JSON.parse(localStorage.getItem('anydoor.recent.v1') || '{}')") == {}
    frequency_key = "anydoor.frequency.v1"
    assert list(peer.evaluate(f"Object.keys(JSON.parse(localStorage.getItem('{frequency_key}') || '{{}}'))")) == [
        site_ids["gamma"]
    ]
    assert peer.evaluate(
        f"JSON.parse(localStorage.getItem('{frequency_key}') || '{{}}')['{site_ids['gamma']}']?.length"
    ) >= 1
    click("常用网站", peer)
    expect(peer.locator("article")).to_have_count(1)
    assert peer.evaluate("document.documentElement.scrollWidth<=innerWidth")
    admin.add_init_script("Object.defineProperty(window,'Worker',{value:undefined})")
    admin.reload()
    admin.get_by_label("搜索网站", exact=True).fill("gmama")
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("gamma")
    admin.get_by_label("搜索网站", exact=True).fill("alpha")
    expect(cards).to_have_count(0)
    admin.get_by_label("搜索网站", exact=True).fill("gamma")
    expect(cards).to_have_count(1)
    assert not errors, errors
    admin.close()
    mobile.close()
