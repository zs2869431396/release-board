"""Real local and cloud HTTP services in an isolated Edge profile. Run as python -m tests.edge_sync."""
import argparse
import json
import os
import secrets
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import scanner
import server
import sync_server
from state_store import ROOT, Board, load_config, write_json
from sync_engine import login, sync_project
from tests.edge import edge
from tests.test_cloud_sync import Portal
from tests.test_release_board import facts


@contextmanager
def serving(service):
    with service:
        thread = threading.Thread(target=service.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield "http://%s:%d/" % service.server_address
        finally:
            service.shutdown()
            thread.join()


def sample(root, remote, credentials):
    main = dict(id="docs", name="文档协作", repoPath=str(root / "docs"), qaBranch="qa", mainBranch="main")
    second = dict(main, id="reports", name="报表中心", repoPath=str(root / "reports"))
    private = dict(main, id="private", name="个人笔记", repoPath=str(root / "private"))
    desktop, other = root / "desktop", root / "other"
    desktop.mkdir()
    other.mkdir()
    write_json(desktop / "config.json", dict(defaultProjectId="docs", projects=[main, private],
                                             sync=dict(deviceName="主开发机")))
    write_json(other / "config.json", dict(defaultProjectId="docs", projects=[dict(p, syncEnabled=True)
                                                                             for p in (main, second)],
                                            sync=dict(deviceId="home", deviceName="家里电脑")))
    assert login(other, dict(credentials, serverUrl=remote), setup=True)["ok"]

    def scan(board, items):
        data = facts()
        data.update(syncedAt=scanner.now(), qa=dict(sha="a"*40), main=dict(sha="b"*40))
        branch = data["myUnmergedBranches"][0]
        data["myUnmergedBranches"] = [
            dict(branch, key=key, refs=[key], isLocal=True, isRemote=False, latestSubject=title,
                 date=scanner.now(), aheadCount=count) for key, title, count in items]
        with patch("scanner.scan", return_value=data):
            board.sync(fetch=False, include_azure=False)
        for key, title, _ in items:
            board.annotate("branches", key, dict(status="active", summary=title))

    local, home = Board(desktop), Board(other)
    scan(local, [("search", "按标签搜索文档", 2), ("access", "共享链接设置有效期", 1)])
    local.sync_sessions([dict(sessionId="draft", sessionTitle="搜索体验验收", agent="开发助手")])
    scan(home, [("outline", "在长文档中快速定位章节", 3), ("export", "导出时保留目录层级", 2)])
    home.sync_sessions([dict(sessionId="draft", sessionTitle="目录导航设计", agent="设计助手")])
    home.create_requirement(dict(title="快速定位文档章节", requester="同事", status="doing", agent="设计助手",
                                 sessionTitle="目录导航设计", sessionId="draft", note="确认窄屏下的目录交互"))
    home.create_requirement(dict(title="导出时保留目录层级", requester="客户", note="支持多级标题"))
    reports = Board(other, project="reports")
    reports.create_requirement(dict(title="按月汇总进度"))
    for board in (home, reports):
        result = sync_project(board)
        assert result["ok"], result.get("error")
    return desktop


def controls(page, screenshots):
    errors, requests = [], []

    def observe(method, params):
        if method == "Network.responseReceived":
            response = params["response"]
            path = urlsplit(response["url"]).path
            status = response["status"]
            requests.append((path, status))
            if status >= 400:
                errors.append((path, status))
        elif method == "Network.loadingFailed":
            errors.append(params["errorText"])
        elif method == "Runtime.exceptionThrown" or (method == "Runtime.consoleAPICalled" and params["type"] == "error"):
            errors.append(method)
        elif method == "Log.entryAdded":
            entry = params["entry"]
            if entry["level"] == "error":
                errors.append(entry["text"])

    page.on_event = observe
    for domain in ("Page", "Log", "Runtime", "Network"):
        page.call(domain + ".enable")
    page.call("Page.addScriptToEvaluateOnNewDocument", source="""
        window.one = selector => document.querySelector(selector);
        window.visible = selector => Boolean(one(selector)?.getClientRects().length);
        window.copied = "";
        navigator.clipboard.writeText = async text => { window.copied = text };
        window.confirm = () => true;
    """)
    js = page.evaluate

    def until(expr):
        ok = js("""(async()=>{
          const end=performance.now()+9000;
          while(performance.now()<end) {
            if (""" + expr + """) return true;
            await new Promise(resolve=>setTimeout(resolve,35));
          }
          return false;
        })()""")
        assert ok, (expr, errors, js("one('#syncMessage')?.textContent || one('#toast')?.textContent"))

    def click(selector):
        until(f"visible('{selector}') && !one('{selector}').disabled && !one('{selector}').closest('[inert]')")
        js(f"one('{selector}').click()")

    def fill(selector, text):
        js("""(el=>{el.focus(); el.value=""" + json.dumps(text) + """;
          el.dispatchEvent(new Event('input',{bubbles:true}));
          el.dispatchEvent(new Event('change',{bubbles:true})); el.blur();
        })(one('""" + selector + """'))""")

    def layout(name=None):
        js("""(async()=>{await document.fonts.ready;await Promise.all(document.getAnimations()
           .filter(a=>a.effect.getTiming().iterations!==Infinity).map(a=>a.finished.catch(()=>{})))})()""")
        overflow = js("""['html','body','.sidebar','main','header','#tools','#content','#drawer','#onboarding','#welcomeLocal',
          '#detail','#syncDialog','#newReq','#login','#loginForm','#authorization','.waiting','.browserWait'].filter(s=>
            visible(s) && one(s).scrollWidth>one(s).clientWidth)""")
        vertical = js("""['#login','#loginForm','#welcomeCloud','#syncDialog','#passwordDialog','#authorization',
          '.waiting','.onboarding main','.browserWait'].filter(s=>
            visible(s) && one(s).scrollHeight>one(s).clientHeight)""")
        assert not overflow and not vertical and not errors, (name, overflow, vertical, errors)
        clipped = js("""[...document.querySelectorAll(
            '#devices time,#syncActions button,#accountHeader button,#loginForm .label,#loginForm button,#portalLogin,'+
            '#authorization button,.browserWait button,.matchingCode,.browserLogin,#approveDevice,#approveAccount'
        )].filter(el=>el.getClientRects().length && (el.scrollWidth>el.clientWidth+1 ||
            el.getBoundingClientRect().left<0 || el.getBoundingClientRect().right>innerWidth ||
            el.getBoundingClientRect().bottom>innerHeight || el.getBoundingClientRect().top<0)).map(el=>el.outerHTML)""")
        assert not clipped, clipped
        if name and screenshots:
            page.screenshot(screenshots / (name + ".png"))

    def mobile(width):
        page.call("Emulation.setDeviceMetricsOverride", width=width, height=844, deviceScaleFactor=1, mobile=True)
        until(f"innerWidth==={width} && visible('#menu')")

    def desktop(width=1160, height=760):
        page.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)

    return SimpleNamespace(js=js, until=until, click=click, fill=fill, layout=layout, desktop=desktop, mobile=mobile,
                           requests=requests, errors=errors)


def exercise(page, local, remote, credentials, screenshots, fresh, blank, desktop_setup, new_server):
    ui = controls(page, screenshots)
    js, until, click, fill = ui.js, ui.until, ui.click, ui.fill
    layout, desktop, mobile, requests = ui.layout, ui.desktop, ui.mobile, ui.requests
    desktop()
    page.open(blank)
    until("visible('#loginConfirm') && one('#loginHeading').textContent==='创建你的云端账号'")
    layout("cloud-setup")
    page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    layout("cloud-setup-390")
    fill("#loginUsername", credentials["username"])
    fill("#loginPassword", credentials["password"])
    fill("#loginConfirm", credentials["password"] + "x")
    click("#loginButton")
    until("visible('#loginError')")
    fill("#loginConfirm", credentials["password"])
    click("#loginButton")
    until("visible('#firstCloudProject')")
    desktop()
    layout("cloud-empty")
    click("#firstCloudProject")
    assert not js("visible('#repoPath') || visible('#projectForm [name=qaBranch]')")
    fill("#projectForm [name=name]", "新项目")
    click("#saveProject")
    until("visible('#logout') && one('#projectSelect').value==='project'")
    assert js("one('#cloudUsername').innerText") == credentials["username"]
    click("#logout")
    until("visible('#loginUsername') && !visible('#loginConfirm')")
    layout("cloud-login")

    page.open(local + "?desktopPreview=1")
    click("#addProject")
    assert not js("one('[name=syncEnabled]').checked")
    click("#cancelProject")
    click("#titleSync")
    until("visible('#syncFields .browserLogin') && visible('#copyMcp')")
    desktop(860, 560)
    layout("desktop-login-modal")
    click("#syncFields .passwordToggle")
    layout("desktop-password-modal")
    click("#syncMode")
    layout("desktop-setup-modal")
    desktop()
    assert js("visible('#syncFields [name=confirmation]')")
    click("#syncMode")
    fill("#syncFields [name=serverUrl]", remote)
    fill("#syncFields [name=username]", credentials["username"])
    fill("#syncFields [name=password]", credentials["password"])
    click("#syncLogin")
    until("visible('#syncProjects input') && !one('#syncForm').inert")
    click("#syncProjects input")
    click("#saveSync")
    until("one('#syncMessage').textContent.includes('已保存')")
    click("#syncNow")
    until("one('#syncStatus').textContent.includes('已同步') && !one('#syncForm').inert")
    assert js("one('#titleSyncLabel').innerText.includes('已登录') && visible('#titleSync .dot.ok')")
    click("#devicesPanel summary")
    until("visible('[data-revoke]') && one('#devices').innerText.includes('当前设备')")
    assert js("one('#syncProjects').innerText.includes('仅本地，不上传') && one('#syncProjects').innerText.includes('已开启云同步')")
    layout("desktop-sync-modal")
    desktop(860, 560)
    layout("desktop-sync-modal-860")
    desktop()
    click("#copyMcp")
    until("copied.includes('release-board') && copied.includes('mcp_server.py') && visible('#toast')")
    assert credentials["password"] not in js("copied")
    click("#importPanel summary")
    until("visible('[data-import=reports]')")
    click("#closeSync")
    assert js("visible('#snapshots .devicePill') && visible('#recent .devicePill')")
    click("#theme")
    layout("desktop-cross-device")
    click("[data-view=requirements]")
    click(".reqLine .textRow")
    assert js("visible('.sessionHistory .devicePill') && one('#recentSession').innerText.includes('家里电脑')")
    assert js("new Set([...one('#recentSession').options].map(o=>o.value)).size===3")
    click("#close")
    click("#syncSettings")
    click("#importPanel summary")
    click("[data-import=reports]")
    until("one('#syncMessage').textContent.includes('已导入')")
    click("#closeSync")
    assert js("visible('#unbound') && !visible('#refresh') && visible('#addReq')")
    click("#weekly")
    until("copied.includes('按月汇总进度')")

    desktop(860, 560)
    page.open(fresh + "?desktopPreview=1")
    until("visible('#connectFields .browserLogin') && !visible('.sidebar')")
    click("#connectFields .passwordToggle")
    fill("#connectFields [name=serverUrl]", remote)
    fill("#connectFields [name=username]", credentials["username"])
    fill("#connectFields [name=password]", credentials["password"])
    click("#connectSubmit")
    until("visible('#syncSettings') && one('#toast').innerText.includes('导入 2 个项目')")
    assert js("!one('#connectFields [name=password]').value && one('#projectSelect').options.length===2")
    click("#syncSettings")
    until("visible('#copyMcp') && visible('#signOut')")
    click("#signOut")
    until("visible('#syncFields .browserLogin') && visible('#copyMcp')")
    assert js("one('#projectSelect').options.length===2")
    click("#closeSync")

    page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    page.open(remote + "?desktopPreview=1")
    until("visible('#loginPassword')")
    assert js("one('#loginPassword').type==='password' && !visible('.sidebar') && !visible('.app-titlebar')")
    layout("cloud-login-390")
    desktop()
    fill("#loginUsername", credentials["username"].lower())
    fill("#loginPassword", credentials["password"])
    click("#loginButton")
    until("visible('.cloudBadge') && visible('#logout')")
    assert js("!visible('#syncSettings') && !visible('#refresh') && visible('#addProject') && !visible('.app-titlebar')")
    assert js("!visible('#connectSubmit') && !visible('#copyMcp')")
    click("#accountSettings")
    until("document.querySelectorAll('[data-revoke]').length===2")
    layout("cloud-account")
    mobile(390)
    layout("cloud-account-390")
    desktop()
    click("[data-revoke]")
    until("document.querySelectorAll('[data-revoke]').length===1")
    click("#changePassword")
    fill("#currentPassword", credentials["password"])
    changed = secrets.token_hex()
    fill("#newPassword", changed)
    fill("#newConfirm", changed)
    click("#savePassword")
    until("!visible('#passwordDialog') && one('#syncMessage').innerText.includes('密码已修改')")
    assert not js("visible('[data-revoke]')")
    click("#closeSync")
    click("#theme")
    for width in (320, 768):
        mobile(width)
        layout()
    mobile(390)
    layout("cloud-mobile")
    print("Cloud overview (scroll/client width)", js("[document.documentElement.scrollWidth, innerWidth]"))
    click("#menu")
    layout()
    click("[data-view=requirements]")
    click(".reqLine .textRow")
    for width in (320, 768, 390):
        mobile(width)
        assert js("one('#drawer').clientWidth===innerWidth && visible('.sessionHistory .devicePill')")
        layout()
    click("#close")
    fill("#projectSelect", "reports")
    until("one('#content').textContent.includes('按月汇总进度')")
    click("#addReq")
    fill("#reqForm [name=title]", "手机端新增需求")
    layout()
    click("#saveReq")
    until("document.querySelectorAll('.reqLine').length===2")
    click('[data-key="REQ-002"] .textRow')
    fill("[data-field=note]", "手机上修改")
    until("one('#content').textContent.includes('手机上修改')")
    click("#close")
    click("#weekly")
    until("copied.includes('手机端新增需求')")
    click('[data-key="REQ-002"] .textRow')
    click("[data-delete=req]")
    until("document.querySelectorAll('.reqLine').length===1")
    click("#menu")
    click("#logout")
    until("visible('#loginUsername') && !visible('main')")
    layout()
    desktop(860, 560)
    page.open(desktop_setup + "?desktopPreview=1")
    click("#connectFields .passwordToggle")
    click("#connectMode")
    fill("#connectFields [name=serverUrl]", new_server)
    fill("#connectFields [name=username]", credentials["username"])
    fill("#connectFields [name=password]", credentials["password"])
    fill("#connectFields [name=confirmation]", credentials["password"])
    click("#connectSubmit")
    until("visible('#connectedWelcome') && !visible('#connectForm')")
    assert js("one('#connectedName').innerText") == credentials["username"]
    click("#openAccount")
    until("visible('#accountName') && visible('#importPanel')")
    click("#signOut")
    until("visible('#syncFields .browserLogin')")
    click("#closeSync")
    until("visible('#connectFields .browserLogin') && !visible('#connectedWelcome')")
    layout()
    assert not any(path == "/api/refresh" for path, _ in requests), "Unexpected Git refresh"
    print(f"{len(requests)} responses, no browser errors or unexpected failures.")


def browser_login(desktop_page, web_page, local, cloud, portal, screenshots):
    # Only the Electron shell bridge is simulated. The second Edge profile receives exactly the URL it opened.
    app, web = controls(desktop_page, screenshots), controls(web_page, screenshots)
    desktop_page.call("Page.addScriptToEvaluateOnNewDocument", source="""
        window.opened = [];
        window.releaseBoardDesktop = {isElectron:true, openExternal:url=>{opened.push(url);return true}};
    """)
    app.desktop(860, 560)
    desktop_page.open(local)
    app.until("visible('#connectFields .serverHint') && visible('#connectFields .browserLogin')")
    assert not app.js("visible('#connectFields [name=serverUrl]') || visible('#connectSubmit')")
    app.click("#connectFields .browserLogin")
    app.until("visible('#connectFields .browserWait') && opened.length===1")
    app.click("#connectFields .reopenBrowser")
    assert app.js("opened.length===2 && opened[0]===opened[1]")
    app.click("#connectFields .cancelBrowser")
    app.until("visible('#connectFields .browserLogin')")
    app.click("#titleSync")
    app.click("#syncFields .browserLogin")
    app.until("visible('#syncFields .browserWait') && opened.length===3")
    app.layout("desktop-dialog-waiting-860x560")
    app.click("#closeSync")
    app.until("!visible('#syncDialog') && !one('#titleSync').disabled")

    web.desktop()
    web_page.open(cloud)
    web.until("visible('#portalLogin') && visible('#loginSubtitle')")
    assert web.js("one('#portalLogin').href") == portal.env["EXTERNAL_AUTH_LOGIN_URL"]
    web.layout("cloud-external-login")
    web_page.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    web.layout("cloud-external-login-390")

    # Login with a pending request must preserve its URL and lead to a decision, including denial.
    app.click("#connectFields .browserLogin")
    app.until("visible('#connectFields .browserWait') && opened.length===4")
    url = app.js("opened.at(-1)")
    assert url.startswith(cloud + "?authorize=") and "pollSecret" not in url
    web_page.open(url)
    web.until("visible('#loginContext') && visible('#portalLogin')")
    web.layout("cloud-external-context-390")
    web.fill("#loginUsername", "Demo")
    web.fill("#loginPassword", portal.password)
    web.click("#loginButton")
    web.until("visible('#denyDeviceLogin')")
    assert web.js("location.href") == url
    web.click("#denyDeviceLogin")
    web.until("one('#authHeading').innerText.includes('已拒绝')")
    app.until("visible('#connectError') && one('#connectError').textContent.includes('拒绝')")
    assert not app.js("visible('.browserWait')")

    # Reuse the portal cookie without entering a password on either device.
    portal.calls.clear()
    app.click("#connectFields .browserLogin")
    app.until("visible('#connectFields .browserWait') && opened.length===5")
    app.layout("desktop-waiting-860x560")
    code = app.js("one('#connectFields .matchingCode strong').textContent")
    web_page.open(app.js("opened.at(-1)"))
    web.until("visible('#approveDeviceLogin')")
    assert web.js("one('#approveCode').textContent") == code
    assert web.js("one('#approveDevice').textContent==='开发笔记本' && one('#approveAccount').textContent==='账号：Demo'")
    assert not web.js("visible('#loginForm')")
    web.layout("cloud-approval-390")
    web.desktop()
    web.layout("cloud-approval")
    web.click("#approveDeviceLogin")
    web.until("visible('#enterBoard') && one('#authHeading').textContent==='已授权「开发笔记本」登录'")
    web.layout("cloud-approved")
    app.until("visible('#syncSettings') && one('#toast').innerText.includes('已通过网页登录为 Demo')")
    assert app.js("one('#projectSelect').value==='demo' && !visible('#onboarding')")
    assert not any(p == "/api/auth/login" for p, _ in portal.calls)
    app.click("#titleSync")
    app.until("visible('#accountHeader') && visible('#devicesPanel')")
    app.click("#devicesPanel summary")
    app.until("one('#devices').innerText.includes('当前设备')")
    assert not app.js("visible('#changePassword')")
    web.click("#enterBoard")
    web.until("visible('#accountSettings') && !location.search.includes('authorize')")
    web.click("#accountSettings")
    web.until("visible('[data-revoke]')")
    assert not web.js("visible('#changePassword')")
    web.click("#closeSync")

    # Reconnect from the settings dialog with projects already present.
    app.click("#signOut")
    app.click("#syncFields .browserLogin")
    app.until("visible('#syncFields .browserWait') && opened.length===6")
    web_page.open(app.js("opened.at(-1)"))
    web.click("#approveDeviceLogin")
    web.until("visible('#enterBoard')")
    app.until("!visible('#syncDialog') && one('#titleSyncLabel').innerText.includes('已登录')")
    assert app.js("one('#projectSelect').value==='demo' && visible('#toast')")
    assert not any(p == "/api/auth/login" for p, _ in portal.calls)
    web_page.open(cloud + "?authorize=invalid")
    web.until("visible('#enterBoard') && one('#authHeading').innerText.includes('过期')")
    web.layout("cloud-invalid")

    pair = portal.sign_in(portal.users["Member"])
    web_page.call("Network.setCookie", url=cloud, name=pair.split("=")[0], value=pair.split("=")[1], path="/")
    web_page.open(cloud)
    web.until("visible('#switchAccount') && one('#authHeading').textContent==='当前主站账号无权访问此看板'")
    web.layout("cloud-forbidden")
    web.click("#switchAccount")
    web.until("visible('#portalLogin') && visible('#loginUsername')")
    assert pair not in portal.sessions
    assert not app.errors and not web.errors, (app.errors, web.errors)
    print(f"Browser login, cancellation, denial, approval, portal roles and sync OK. "
          f"{len(app.requests)+len(web.requests)} responses, no console errors or overflow.")


def verify_browser_login(root, screenshots):
    portal = Portal()
    with serving(portal), patch.dict(os.environ, portal.env), patch("state_store.ROOT", root):
        cloud = sync_server.create_server("127.0.0.1", 0, data_dir=root / "external", cookie_secure=False)
        cloud.store.create(dict(id="demo", name="示例项目"))
        desktop = root / "browser-login"
        desktop.mkdir()
        write_json(desktop / "config.json", dict(projects=[], sync=dict(deviceName="开发笔记本")))
        local = server.create_server(root=desktop, port=0)
        with (serving(cloud) as remote, serving(local) as client, edge(root / "desktop-profile") as app,
              edge(root / "web-profile") as web):
            write_json(root / "defaults.json", dict(defaultServerUrl=remote))
            browser_login(app, web, client, remote, portal, screenshots)
            assert local.pending_browser_login is None
            assert load_config(desktop)["sync"]["username"] == "Demo"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    screenshots = parser.parse_args().screenshots
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-") as directory:
        root = Path(directory)
        credentials = dict(username="Demo", password=secrets.token_urlsafe())
        with patch.dict(os.environ, ADMIN_USERNAME="", ADMIN_PASSWORD="", SYNC_TOKEN="", EXTERNAL_AUTH_BASE_URL=""):
            cloud = sync_server.create_server("127.0.0.1", 0, data_dir=root / "cloud", cookie_secure=False)
            empty = sync_server.create_server("127.0.0.1", 0, data_dir=root / "empty", cookie_secure=False)
            private = sync_server.create_server("127.0.0.1", 0, data_dir=root / "private-cloud", cookie_secure=False)
        with serving(cloud) as remote, serving(empty) as blank, patch("state_store.ROOT", root):
            desktop = sample(root, remote, credentials)
            fresh = root / "new"
            fresh.mkdir()
            write_json(fresh / "config.json", dict(projects=[], sync=dict(deviceName="书房电脑")))
            with (serving(server.create_server(root=desktop, port=0)) as local, serving(private) as new_server,
                  serving(server.create_server(root=root / "new-install", port=0)) as desktop_setup,
                  serving(server.create_server(root=fresh, port=0)) as new_pc, edge(root / "profile") as page):
                print(page.call("Browser.getVersion")["product"], flush=True)
                exercise(page, local, remote, credentials, screenshots, new_pc, blank, desktop_setup, new_server)
                assert len(load_config(fresh)["projects"]) == 2
                assert [p["syncEnabled"] for p in load_config(desktop)["projects"]] == [True, False, True]
                assert {p["id"] for p in cloud.store.projects()} == {"docs", "reports"}
        verify_browser_login(root, screenshots)


if __name__ == "__main__":
    main()
