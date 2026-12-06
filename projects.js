// Project names and report references are small local records. File drafts use IndexedDB.
function createProjectWorkspace(hooks) {
  const el = id => document.getElementById(id);
  const scope = "GapMiner:projects:" + new URL("./", document.baseURI).pathname + ":";
  const metadata = new Map();
  const fileCache = new Map();
  const demo = {id: "demo", name: "AI 就业文献", demo: true};
  let remote = [], active = null, revision = 0, database, removing = false;
  let local;
  try { local = window.localStorage; } catch { /* The current tab can still hold a draft. */ }

  function warning(message) {
    el("projectNotice").textContent = message;
  }
  function readLocal() {
    if (!local) return;
    try {
      for (let i = 0; i < local.length; i++) {
        const key = local.key(i);
        if (key?.startsWith(scope)) {
          const value = JSON.parse(local.getItem(key));
          if (value) metadata.set(key.slice(scope.length), value);
        }
      }
    } catch { warning("浏览器无法读取项目存储，本页仍可使用。"); }
  }
  function put(key, value) {
    metadata.set(key, value);
    try {
      if (!local) throw new Error();
      local.setItem(scope + key, JSON.stringify(value));
    } catch { warning("本次修改仅保留在当前页。请检查浏览器的存储空间或权限。"); }
  }
  function forget(key) {
    local?.removeItem(scope + key);
    metadata.delete(key);
  }
  function fileStore() {
    if (!database) database = new Promise((resolve, reject) => {
      const req = indexedDB.open(scope + "files", 1);
      req.onupgradeneeded = () => req.result.createObjectStore("files");
      req.onsuccess = () => {
        const db = req.result;
        db.onversionchange = () => { db.close(); database = null; };
        resolve(db);
      };
      req.onerror = () => reject(req.error);
    }).catch(error => { database = null; throw error; });
    return database;
  }
  async function getFiles(id) {
    if (fileCache.has(id)) return fileCache.get(id);
    const db = await fileStore();
    const values = await new Promise((resolve, reject) => {
      const req = db.transaction("files").objectStore("files").get(id);
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error);
    });
    if (!fileCache.has(id)) fileCache.set(id, values.map(v =>
      new File([v.blob], v.name, {type: v.blob.type, lastModified: v.lastModified})));
    return fileCache.get(id);
  }
  async function setFiles(files) {
    if (!active || active.demo) return;
    const id = active.id;
    const selected = Array.from(files);
    fileCache.set(id, selected);
    try {
      const db = await fileStore();
      // A newer selection can supersede this one while the database is opening.
      if (fileCache.get(id) !== selected) return;
      await new Promise((resolve, reject) => {
        const tx = db.transaction("files", "readwrite");
        const store = tx.objectStore("files");
        if (selected.length) {
          store.put(selected.map(file => ({blob: file, name: file.name, lastModified: file.lastModified})), id);
        } else store.delete(id);
        tx.oncomplete = resolve;
        tx.onerror = tx.onabort = () => reject(tx.error);
      });
    } catch {
      if (active?.id === id) warning("这些文件在本页可用。浏览器未能保存副本，刷新后需重新选择。");
    }
  }
  function memberships() {
    return Array.from(metadata.entries()).filter(([key]) => key.startsWith("run/")).map(([, value]) => value);
  }
  function projects() {
    const entries = Array.from(metadata.entries()).filter(([key]) => key.startsWith("project/")).map(([, p]) => p);
    const linked = new Set(memberships().map(x => x.report));
    for (const item of remote) {
      if (!linked.has(item.id)) entries.push({id:"old-" + item.id, name:item.title || "文献分析", created:item.saved_at, previous:item.id});
    }
    return entries.sort((a,b) => (b.created || "").localeCompare(a.created || "") || a.id.localeCompare(b.id));
  }
  function reports(p) {
    if (!p || p.demo) return [];
    if (p.previous) return remote.filter(r => r.id === p.previous);
    return memberships().filter(r => r.project === p.id).map(r =>
      remote.find(item => item.id === r.report) || {id:r.report, title:r.title, saved_at:r.date}
    ).sort((a,b) => (b.saved_at || "").localeCompare(a.saved_at || "") || a.id.localeCompare(b.id));
  }
  function storeProject(p) {
    put("project/" + p.id, p);
  }
  async function deleteProject() {
    if (!active || active.demo || removing || hooks.busy()) return;
    const owner = active.id;
    if (!window.confirm("删除「" + active.name + "」及其专属文献和分析结果？")) return;
    removing = true;
    el("deleteProject").disabled = true;
    try {
      const remove = async () => {
        for (const r of reports(active)) {
          const shared = memberships().some(link => link.report === r.id && link.project !== owner &&
            (!local || local.getItem(scope + "run/" + link.project + "/" + r.id) !== null));
          if (!shared) {
            await hooks.removeReport(r.id);
            remote = remote.filter(item => item.id !== r.id);
          }
          forget("run/" + owner + "/" + r.id);
        }
        await setFiles([]);
        fileCache.delete(owner);
        forget("project/" + owner);
      };
      if (navigator.locks) await navigator.locks.request(scope + "deletion", remove);
      else await remove();
      removing = false;
      el("projectSettings").close();
      await navigate(null, null, true);
    } catch (error) {
      hooks.notify(error.message || "项目删除未完成，请重试。");
      display();
    } finally { removing = false; el("deleteProject").disabled = false; }
  }
  function link(project, id, title, date) {
    put("run/" + project + "/" + id, {project, report:id, title, date});
  }
  function materialize(p) {
    if (!p.previous) return p;
    link(p.id, p.previous, p.name, p.created);
    const own = {id:p.id, name:p.name, created:p.created, idea:"", ocr:true};
    storeProject(own);
    return own;
  }
  function display() {
    const list = el("projectList");
    list.replaceChildren();
    for (const p of [demo, ...projects()]) {
      const button = document.createElement("button");
      button.type = "button"; button.className = "project-entry";
      button.dataset.project = p.id;
      if (p.id === active?.id) button.setAttribute("aria-current", "page");
      const mark = document.createElement("span"); mark.className = "project-spine"; mark.setAttribute("aria-hidden","true");
      const name = document.createElement("span"); name.className = "project-name"; name.textContent = p.name;
      button.title = p.name; button.append(mark, name);
      if (p.demo) {
        const badge = document.createElement("small"); badge.textContent = "Demo"; button.append(badge);
      }
      button.addEventListener("click", () => navigate(p.id));
      list.append(button);
    }
    if (active) el("newProject").removeAttribute("aria-current"); else el("newProject").setAttribute("aria-current","page");
    document.body.dataset.projectKind = active?.demo ? "demo" : active ? "user" : "home";
    el("projectTitle").textContent = active?.name || "";
    el("projectBar").classList.toggle("hidden", !active);
    const versions = reports(active), select = el("projectReports");
    const focused = select.value;
    select.replaceChildren();
    for (const r of versions) {
      const option = document.createElement("option");
      option.value = r.id; option.textContent = (r.saved_at ? new Date(r.saved_at).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"}) + " · " : "") + (r.title || "文献分析");
      select.add(option);
    }
    if (versions.some(r => r.id === focused)) select.value = focused;
    el("versionControl").hidden = versions.length < 2;
    el("latestReport").hidden = !versions.length;
  }
  function menu(open) {
    el("projectRail").classList.toggle("mobile-open", open);
    el("projectMenu").setAttribute("aria-expanded", String(open));
  }
  function address(id, target) {
    if (!id) return "";
    const root = "#project/" + encodeURIComponent(id);
    return target === "files" ? root + "/files" : target ? root + "/analysis/" + encodeURIComponent(target) : root;
  }
  function setAddress(hash, replace) {
    if (location.hash === hash) return;
    const url = location.pathname + location.search + hash;
    try { window.history[replace ? "replaceState" : "pushState"](null, "", url); }
    catch { location.hash = hash; }
  }
  let currentAddress = "";
  async function navigate(id = null, target = null, replace = false) {
    if (removing) return;
    if (hooks.busy()) {
      setAddress(currentAddress, true);
      hooks.notify("当前项目正在核查或分析。请先取消任务，或在完成后切换。");
      return;
    }
    let project = id === demo.id ? demo : projects().find(p => p.id === id);
    if (id && !project) {
      warning("当前浏览器中找不到这个项目。");
      id = null;
    }
    const turn = ++revision;
    menu(false);
    if (el("projectSettings").open) el("projectSettings").close();
    hooks.leave();
    active = project ? materialize(project) : null;
    const versions = reports(active);
    const report = target === "files" ? null : versions.find(r => r.id === target) || versions[0];
    currentAddress = address(id, active?.demo ? null : target === "files" ? "files" : report?.id);
    setAddress(currentAddress, replace);
    display();
    if (!active) { hooks.view("home"); return; }
    if (active.demo) { hooks.demo(); return; }
    const owner = active;
    hooks.view("input");
    el("projectWorking").hidden = false;
    el("projectWorking").textContent = report ? "正在打开项目结果…" : "正在读取项目文献…";
    el("projectFields").inert = true;
    let files = [];
    try { files = await getFiles(owner.id); }
    catch { if (turn === revision) warning("浏览器未能读取项目文献。可以重新选择文件。"); }
    if (turn !== revision) return;
    hooks.draft(owner, files);
    try {
      if (report) {
        await hooks.openReport(report.id, files, () => turn === revision);
        if (turn === revision) el("projectReports").value = report.id;
      }
    } catch (error) {
      if (turn === revision) warning(error.message || "暂时无法打开项目结果。");
    } finally {
      if (turn === revision) { el("projectFields").inert = false; el("projectWorking").hidden = true; }
    }
  }
  function saveDraft() {
    if (!active || active.demo) return;
    active.idea = el("ideaInput").value;
    active.ocr = el("ocrEnabled")?.checked ?? true;
    storeProject(active);
  }
  function record(data) {
    if (!active || active.demo || !data.history_id) return;
    const title = data.title || data.idea || active.name;
    link(active.id, data.history_id, title, data.saved_at || new Date().toISOString());
    currentAddress = address(active.id, data.history_id);
    setAddress(currentAddress, true);
    display(); el("projectReports").value = data.history_id;
  }
  async function refresh() {
    try {
      remote = await hooks.list();
      for (const r of remote) {
        if (r.project_id && metadata.has("project/" + r.project_id) && !metadata.has("run/" + r.project_id + "/" + r.id))
          link(r.project_id, r.id, r.title, r.saved_at);
      }
      display();
    }
    catch { warning("已有分析暂时无法读取。"); }
  }
  function followAddress() {
    const parts = location.hash.slice(1).split("/");
    if (parts[0] === "project") {
      return navigate(parts[1], parts[2] === "files" ? "files" : parts[2] === "analysis" ? parts[3] : null, true);
    }
    if (parts[0] === "analysis" && parts[1]) {
      const owner = memberships().find(r => r.report === parts[1]);
      return navigate(owner?.project || "old-" + parts[1], parts[1], true);
    }
    return navigate(null, null, true);
  }
  function initialize() {
    readLocal(); display();
    el("newProject").onclick = () => { navigate().then(() => { if (!active) el("projectName").focus(); }); };
    el("projectMenu").onclick = () => menu(!el("projectRail").classList.contains("mobile-open"));
    el("projectReports").onchange = () => navigate(active.id, el("projectReports").value);
    el("latestReport").onclick = () => navigate(active.id);
    el("ideaInput").addEventListener("input", saveDraft);
    el("ocrEnabled")?.addEventListener("change", saveDraft);
    el("createProjectForm").onsubmit = event => {
      event.preventDefault();
      const input = el("projectName");
      const name = input.value.trim();
      if (!name) { input.setCustomValidity("请填写项目名称。"); input.reportValidity(); return; }
      const id = "p-" + Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8,"0")).join("");
      storeProject({id, name, created:new Date().toISOString(), idea:"", ocr:true});
      input.value = ""; navigate(id, "files");
    };
    el("projectName").oninput = () => el("projectName").setCustomValidity("");
    const settings = el("projectSettings"), nameField = el("projectNewName");
    el("projectOptions").onclick = () => {
      if (!active || active.demo || hooks.busy()) return;
      nameField.value = active.name; settings.showModal(); nameField.focus(); nameField.select();
    };
    el("closeProjectSettings").onclick = () => { if (!removing) settings.close(); };
    settings.addEventListener("cancel", event => { if (removing) event.preventDefault(); });
    el("deleteProject").onclick = deleteProject;
    el("projectSettingsForm").onsubmit = event => {
      event.preventDefault();
      const name = nameField.value.trim();
      if (!name) { nameField.setCustomValidity("请填写项目名称。"); nameField.reportValidity(); return; }
      if (removing || !active || active.demo) return;
      active.name = name; storeProject(active); display(); settings.close();
    };
    nameField.oninput = () => nameField.setCustomValidity("");
    window.addEventListener("hashchange", followAddress);
    window.addEventListener("storage", event => {
      if (!event.key?.startsWith(scope)) return;
      const key = event.key.slice(scope.length);
      if (event.newValue) readLocal();
      else metadata.delete(key);
      if (!event.newValue && active && key === "project/" + active.id) { navigate(null, null, true); refresh(); }
      else { if (active && key === "project/" + active.id) active = metadata.get(key); display(); }
    });
    document.addEventListener("keydown", e => { if (e.key === "Escape" && el("projectRail").classList.contains("mobile-open")) { menu(false); el("projectMenu").focus(); } });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
    const requested = location.hash.split("/");
    const known = requested[0] === "#project" && (requested[1] === "demo" || metadata.has("project/" + requested[1]));
    if (!location.hash) hooks.view("home");
    else if (known) followAddress();
    const first = revision;
    refresh().then(() => { if (!known && revision === first && location.hash) followAddress(); });
  }
  return {initialize, navigate, record, saveDraft, setFiles, get active() { return active; }};
}
