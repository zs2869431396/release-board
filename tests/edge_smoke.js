// Only injected by the test driver into its own temporary browser profile.
window.smoke = (() => {
  const errors = [];
  window.addEventListener("error", event => errors.push(event.message));
  window.addEventListener("unhandledrejection", event => errors.push(String(event.reason)));
  const one = selector => document.querySelector(selector);
  const count = selector => document.querySelectorAll(selector).length;
  const shown = selector => Boolean(one(selector)?.getClientRects().length);
  const has = (selector, text) => one(selector)?.innerText.includes(text);
  const value = selector => one(selector)?.value;
  function check(condition, message) {
    if (!condition) throw new Error(message);
  }
  async function until(condition) {
    const end = performance.now() + 11000;
    while (!condition()) {
      check(!errors.length, errors.join("\n"));
      check(performance.now() < end, "Timed out waiting for " + condition + " " + one("#toast")?.textContent);
      await new Promise(resolve => setTimeout(resolve, 35));
    }
  }
  function click(selector) {
    const el = one(selector);
    check(shown(selector) && !el.disabled && !el.closest("[inert]"), "Cannot click " + selector);
    el.click();
  }
  function fill(selector, text) {
    const el = one(selector);
    check(shown(selector) && !el.disabled, "Cannot edit " + selector);
    el.focus();
    el.value = text;
    el.dispatchEvent(new Event("input", {bubbles:true}));
    el.dispatchEvent(new Event("change", {bubbles:true}));
    el.blur();
  }
  const project = async id => {
    fill("#projectSelect", id);
    await until(() => localStorage.selectedProjectId === id && !one("main").inert);
  };
  // Exercise the copy buttons without changing the user's system clipboard.
  let copied = "";
  navigator.clipboard.writeText = async text => { copied = text };
  async function copy(selector, ...expected) {
    copied = "";
    click(selector);
    await until(() => copied.length);
    for (const text of expected) check(copied.includes(text), "Missing copy field " + text);
    return copied;
  }
  const fetchLocal = window.fetch.bind(window);
  let holdNext = false, resume;
  window.fetch = async (url, options) => {
    const path = String(url);
    if (options?.method === "POST" && !["/api/projects/detect","/api/projects/add"].includes(path)) {
      if (!JSON.parse(options.body).project) errors.push("Unscoped write " + path);
    }
    if (path.startsWith("/api/export-") && !path.includes("?project=")) errors.push("Unscoped export");
    if (path === "/api/requirements/update" && holdNext) {
      holdNext = false;
      await new Promise(resolve => { resume = resolve });
    }
    return fetchLocal(url, options);
  };
  async function layout(name) {
    await document.fonts.ready;
    await Promise.all(document.getAnimations().filter(a => a.effect.getTiming().iterations !== Infinity)
      .map(a => a.finished.catch(() => {})));
    for (const selector of ["body",".sidebar","main","header","#content","#drawer","#detail","#projectDialog"]) {
      const el = one(selector);
      if (!shown(selector)) continue;
      check(el.scrollWidth <= el.clientWidth, name + " horizontal overflow " + selector);
      if (selector !== "#content" || name === "overview") {
        check(el.scrollHeight <= el.clientHeight, name + " vertical overflow " + selector);
      }
    }
    check(!errors.length, errors.join("\n"));
  }
  async function detect(repo) {
    check(shown("#projectDialog"), "Project dialog did not open");
    fill("#repoPath", repo + "/sub");
    click("#detectProject");
    await until(() => value("#repoPath") === repo && !one("#saveProject").disabled);
    check(value("#projectForm [name=name]") === "Demo Project", "Incorrect repository name");
    check(value("[name=ownerAuthors]") === "Developer", "Incorrect author");
    check(!shown("#projectAlias"), "Unexpected ID field");
  }
  async function addDemo(repo) {
    await detect(repo);
    fill("#projectForm [name=name]", "文档中心");
    fill("[name=qaBranch]", "integration");
    fill("[name=mainBranch]", "stable");
    fill("[name=ownerAuthors]", "Developer，其他署名");
    await layout("modal");
    click("#saveProject");
    await until(() => value("#projectSelect") === "demo-project" && has("#stamp", "已同步"));
    check(!shown("#onboarding") && !shown("#projectDialog"), "Onboarding should be closed");
    check(has("#heading","一屏总览") && !shown("[data-view=preview]"), "Incorrect Git view");
    check(!shown(".reminders") && !has(".sidebar","未获取"), "Unexpected cloud data");
    check(has("#environments","1 项待发布") && has("#environments","测试分支") && has("#environments","主分支"),
      "Incorrect local branches");
    check(localStorage.selectedProjectId === "demo-project", "Project was not selected");
    await layout("git");
  }
  return {
    layout,
    async welcome() {
      await until(() => shown("#onboarding") && !one("main").inert);
      check(has("#welcome","发布看板") && has("#connectFields .browserLogin","通过网页登录（推荐）") &&
        shown("#connectFields .passwordToggle") && !shown("#connectFields [name=username]") && shown("#firstProject"),
        "Missing welcome panel");
      check(!shown(".sidebar") && !shown("#tools") && !shown(".app-titlebar"), "Unexpected browser chrome");
      check(document.documentElement.dataset.theme === "light","Default theme should be light");
      await layout("welcome");
    },
    async first(repo) {
      click("#firstProject");
      check(!shown("#deleteProject") && !shown("#browseProject"), "Unexpected browser project action");
      await addDemo(repo);
    },
    async overview() {
      await until(() => value("#projectSelect") === "demo-app" && !one("main").inert);
      check(has(".reminders","A、B") && has(".reminders","2 项需求超过 7 天未更新"), "Incorrect reminders");
      check(count(".risk") === 1 && has(".risk","上线前检查索引"), "Incorrect release warning");
      await layout("overview");
    },
    async drawer() {
      click(".risk");
      check(has("#detail","搜索结果排序"), "Warning should open the matching item");
      click("#close");
      await copy("#weekly","Demo App · 近 7 天进度周报");
      click(".reminders [data-go=preview]");
      check(has("#heading","预览测试机"), "Missing preview machines");
      click("[data-view=overview]");
      click(".reminders [data-go=requirements]");
      check(has("#heading","需求清单"), "Missing requirements");
      click('[data-key="REQ-001"] .textRow');
      check(!shown(".sessionHistory"), "Unexpected history");
      const picker = one("#recentSession");
      check(picker.options[1].text.includes("[Codex] 搜索联调"), "Missing recent session");
      fill("#recentSession",picker.options[1].value);
      await until(() => count(".sessionHistory li") === 2);
      check(value("[data-field=sessionId]") === "search-02" &&
        value("[data-field=sessionTitle]") === "搜索联调" &&
        value("[data-field=branch]") === "feat/search" &&
        shown('[data-agent=Codex][aria-pressed=true]'), "Session selection failed");
      await until(() => !shown("#toast"));
      await layout("drawer");
    },
    async handoff(repo, demo) {
      await copy('[data-history="planning-01"]',"planning-01");
      await copy("[data-copy=start]", "Demo App", repo, "REQ-001", "按标签搜索", "客户", "多个标签",
        "board_req_upsert", '"status": "doing"', "agent", "sessionTitle", "sessionId", "branch",
        "--project demo-app req-update REQ-001");
      fill("#recentSession", one("#recentSession").options[2].value);
      await until(() => count(".sessionHistory li") === 3);
      check(value("[data-field=sessionId]") === "review-03" && value("[data-field=branch]") === "feat/search",
        "Handoff changed assigned branch");
      click("#theme");
      check(document.documentElement.dataset.theme === "dark","Theme did not switch");
      await layout("dark drawer");
      click("#close");
      fill("#search","整理标签规则");
      check(count(".reqLine") === 1, "Historical session search failed");
      click("[data-view=preview]");
      click("#addProject");
      check(!shown("#deleteProject"), "Default project can be deleted");
      await addDemo(demo);
    },
    async afterReload() {
      await until(() => value("#projectSelect") === "demo-project" && !one("main").inert);
      await copy("#copy","文档中心");
      click("[data-view=requirements]");
      click("#addReq");
      fill("#reqForm [name=title]","整理使用说明");
      click("#saveReq");
      await until(() => count(".reqLine") === 1);
      click(".reqLine .textRow");
      check(!shown("#recentSession"), "Another project's sessions leaked");
      const report = await copy("#weekly","整理使用说明");
      check(!report.includes("按标签搜索"), "Another project's requirements leaked");
      await copy("#copy","整理使用说明");
    },
    async concurrentEdit() {
      await until(() => count(".reqLine") === 2 && shown("#recentSession"));
      holdNext = true;
      fill("[data-field=note]", "文档中心的备注");
      check(document.hasFocus(), "Page does not have keyboard focus");
      await until(() => resume);
      fill("#recentSession", one("#recentSession").options[1].value);
      await project("demo-app");
      check(!shown("#drawer") && shown("[data-view=preview]"), "Stale project drawer");
      resume();
      await until(() => !has("#content","整理使用说明"));
      await project("demo-project");
      await until(() => has("#content","文档中心的备注") && has("#content","文档整理"));
      check(document.title === "文档中心 · 发布看板","Incorrect project title");
    },
    async remove() {
      click("#addProject");
      window.confirm = () => false;
      click("#deleteProject");
      check(shown("#projectDialog"), "Cancelled removal closed the dialog");
      window.confirm = () => true;
      click("#deleteProject");
      await until(() => value("#projectSelect") === "demo-app" && !one("main").inert);
    },
    async reservedId(repo) {
      click("#addProject");
      await detect(repo);
      click("#saveProject");
      await until(() => shown("#projectAlias"));
      fill("#projectAlias input","another-board");
      click("#saveProject");
      await until(() => value("#projectSelect") === "another-board" && has("#stamp","已同步"));
      check(count(".reqLine") === 0, "Reserved project data leaked");
      await this.remove();
    },
    async external() {
      await until(() => count("#projectSelect option") === 2);
      await project("external");
      await until(() => has("#stamp","已同步"));
      check(document.title === "外部项目 · 发布看板","Missing external project");
    },
    async finish() {
      await until(() => value("#projectSelect") === "demo-app" && count("#projectSelect option") === 1);
      check(!errors.length, errors.join("\n"));
    }
  };
})();
