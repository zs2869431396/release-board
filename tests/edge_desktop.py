"""Check desktop layouts and the preload contract in an isolated headless Edge profile."""
import argparse
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from state_store import ROOT, exclusive, save_config, write_json
from tests.edge import edge
from tests.edge_smoke import instance, sample_board
from tests.test_v2 import make_repo


def exercise(page, root, screenshots):
    errors = []

    def observe(method, params):
        if (method == "Runtime.exceptionThrown"
                or method == "Runtime.consoleAPICalled" and params["type"] == "error"
                or method == "Log.entryAdded" and params["entry"]["level"] == "error"):
            errors.append(method)

    page.on_event = observe
    for domain in ("Page", "Runtime", "Log"):
        page.call(domain + ".enable")
    page.call("Page.addScriptToEvaluateOnNewDocument", source="""
        window.one = selector => document.querySelector(selector);
        window.visible = selector => !!one(selector)?.getClientRects().length;
    """)
    js = page.evaluate

    def until(condition):
        deadline = time.monotonic() + 10
        while not js(condition):
            assert not errors and time.monotonic() < deadline, (condition, errors)
            time.sleep(.05)

    def click(selector):
        until(f"visible('{selector}') && !one('{selector}').disabled && !one('{selector}').closest('[inert]')")
        js(f"one('{selector}').click()")

    def resize(width, height):
        page.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)

    def check_layout(name, theme, capture=True):
        js("""(async () => {await document.fonts.ready;
          await Promise.all(document.getAnimations().map(a => a.finished.catch(() => {})))})()""")
        assert js("document.documentElement.dataset.theme") == theme
        assert js("one('.app-titlebar').clientHeight === 36 && one('.app-shell').clientHeight === innerHeight-36")
        sizes = js("""Object.fromEntries(['html','body','.app-shell','.main','#onboarding','#welcomeLocal',
          '.welcomeIntro','.welcomeConnect','#connectForm'].filter(visible).map(selector=>{
            const el=one(selector);
            return [selector,[el.scrollWidth,el.clientWidth,el.scrollHeight,el.clientHeight]];
          }))""")
        assert all(sw <= w and sh <= h for sw, w, sh, h in sizes.values()), sizes
        if name.startswith("onboarding"):
            assert js("one('.welcomeIntro').getBoundingClientRect().right <= one('#connectForm').getBoundingClientRect().left")
            assert js("one('#welcomeLogo').naturalWidth && visible('#connectFields .passwordToggle')")
            bounds = js("""['#welcomeLogo','#firstProject','#connectFields [name=username]','#connectFields [name=password]',
              '#connectFields .passwordToggle','#connectFields .browserLogin',
              '#connectFields [name=serverUrl]','#connectFields [name=confirmation]','#connectSubmit','#connectMode'].filter(visible)
              .map(s=>{const r=one(s).getBoundingClientRect();return [r.left,r.top,r.right,r.bottom]})""")
            assert all(0 <= x < right <= sizes["html"][1] and 36 <= y < bottom <= sizes["html"][3]
                       for x, y, right, bottom in bounds), bounds
        else:
            assert js("one('#content').scrollHeight <= one('#content').clientHeight")
            assert js("one('#content').scrollWidth <= one('#content').clientWidth")
            assert js("document.querySelectorAll('.reqOverview button').length===4")
        assert not errors, errors
        width, height = sizes["html"][1::2]
        label = f"{name}-{width}x{height}-{theme}"
        print(label, "html", sizes["html"], "main", sizes[".main"], flush=True)
        if screenshots and capture:
            page.screenshot(screenshots / (label + ".png"))

    fresh, demo = root / "first", root / "demo"
    with patch("state_store.ROOT", root), instance(fresh) as welcome, instance(demo) as workspace:
        write_json(fresh / "config.json", dict(projects=[], sync=dict(deviceName="开发笔记本")))
        resize(860, 560)
        page.open(welcome + "?desktopPreview=1")
        until("visible('#titleSync') && visible('#connectFields .browserLogin')")
        assert js("one('#titleSyncLabel').innerText==='仅本地'")
        for personal in (False, True):
            if personal:
                write_json(root / "defaults.json", dict(defaultServerUrl="https://board.example.com"))
                page.open(welcome + "?desktopPreview=1")
                until("visible('#connectFields .serverHint')")
                assert "board.example.com" in js("one('#connectFields .serverHint').innerText")
                assert not js("visible('#connectFields [name=serverUrl]')")
            else:
                assert js("visible('#connectFields [name=serverUrl]')")
            name = "onboarding-default" if personal else "onboarding"
            for theme in ("light", "dark"):
                resize(860, 560)
                check_layout(name, theme)
                assert not js("visible('#connectFields [name=username]') || visible('#connectSubmit')")
                click("#connectFields .passwordToggle")
                assert js("visible('#connectFields [name=username]') && visible('#connectSubmit')")
                click("#connectMode")
                assert js("visible('#connectFields [name=confirmation]')")
                check_layout(name + "-setup", theme, capture=theme == "light")
                resize(1160, 760)
                check_layout(name + "-setup", theme, capture=False)
                click("#connectMode")
                check_layout(name + "-password", theme, capture=theme == "light")
                click("#connectFields .passwordToggle")
                if theme == "light" or not personal:
                    click("#welcomeTheme")
        resize(860, 560)
        click("#titleSync")
        until("visible('#syncFields .serverHint')")
        assert not js("visible('#syncFields [name=serverUrl]')")
        assert js("visible('#syncFields .browserLogin') && !visible('#syncLogin')")
        click("#syncFields .passwordToggle")
        click("#syncMode")
        assert js("one('#syncDialog').scrollHeight <= one('#syncDialog').clientHeight")
        click("#closeSync")
        click("#connectFields .changeServer")
        assert js("visible('#connectFields [name=serverUrl]') && one('#connectFields [name=serverUrl]').value === 'https://board.example.com'")
        click("#connectFields .passwordToggle")
        click("#connectMode")
        check_layout("onboarding-switch", "dark", capture=False)
        click("#connectMode")
        resize(390, 844)
        assert js("!visible('.app-titlebar') && one('.welcomeIntro').getBoundingClientRect().bottom <= "
                  "one('#connectForm').getBoundingClientRect().top")

        board = sample_board(demo)
        board.config["syncEnabled"] = True
        save_config(demo, dict(board.settings, sync=dict(enabled=True, deviceName="开发笔记本")))
        with exclusive(board.state_lock):
            state = board.read()
            board.save_synced_state(state, state["facts"]["syncedAt"])
        resize(1160, 760)
        page.open(workspace + "?desktopPreview=1")
        until("visible('.reqOverview') && visible('#titleSync .ok')")
        check_layout("workspace", "light")
        click("#theme")
        check_layout("workspace", "dark")
        for stage, count in (("todo", 2), ("doing", 3), ("testing", 2), ("done", 2)):
            selector = f"[data-stage={stage}]"
            assert js(f"one('{selector} strong').innerText") == str(count)
            click(".reqOverview " + selector)
            assert js(f"one('.reqFilters {selector}').getAttribute('aria-pressed')==='true'")
            assert js("document.querySelectorAll('.reqLine').length") == count
            click("[data-view=overview]")
        board.record_sync_error("Offline")
        until("visible('#titleSync .warn') && one('#titleSyncLabel').innerText==='同步异常'")
        click("#titleSync")
        until("visible('#syncDialog') && one('#syncMessage').innerText==='Offline'")
        click("#closeSync")

        # Simulate only the Electron preload. Project detection still uses a real local Git repo.
        repo = make_repo(root / "Demo Project")
        page.call("Page.addScriptToEvaluateOnNewDocument", source="""
          window.calls = [];
          window.releaseBoardDesktop = {
            isElectron:true, minimize:()=>calls.push("min"), close:()=>calls.push("close"),
            toggleMaximize:()=>window.changed(true), onMaximizedChanged:fn=>window.changed=fn,
            pickDirectory:async()=>window.picked
          };
        """)
        resize(860, 560)
        page.open(welcome)
        until("visible('#titlebar') && visible('#firstProject')")
        assert js("document.documentElement.dataset.theme==='dark'")
        for action in ("minimize", "maximize", "close"):
            click(f"#{action}Window")
        assert js("calls.join()==='min,close' && one('#maximizeWindow').title==='还原'")
        js("window.changed(false)")
        assert js("one('#maximizeWindow').title==='最大化'")
        click("#firstProject")
        until("!one('#firstProject').disabled && !visible('#projectDialog')")
        js("window.picked=" + json.dumps(str(repo / "sub")))
        click("#firstProject")
        until("visible('#browseProject') && one('#projectForm [name=name]').value==='Demo Project'")
        assert js("one('#repoPath').value") == str(repo)
        js("one('#repoPath').value=''")
        click("#browseProject")
        until("!one('#saveProject').disabled && one('#repoPath').value===" + json.dumps(str(repo)))
        click("#cancelProject")
        assert not errors, errors
        page.open("about:blank")
        print("Desktop bridge, picker, status changes and four filters passed. No console errors.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    screenshots = parser.parse_args().screenshots
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-") as directory:
        root = Path(directory)
        with edge(root / "profile") as page:
            print(page.call("Browser.getVersion")["product"], flush=True)
            exercise(page, root, screenshots)


if __name__ == "__main__":
    main()
