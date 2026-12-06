import {byId, byIdentity, byToken, exclusive, listRecords, removeRecord, sha256, writeRecord} from "./storage.mjs";

const activeRestores = new Map();
let unsavedReview;
const encoder = new TextEncoder();
const site = new URL("../", import.meta.url);
const owner = site.hostname.match(/^([\w-]+)\.github\.io$/i)?.[1];
if (owner) {
  const link = document.getElementById("pagesRepoLink");
  const project = site.pathname.split("/").filter(Boolean)[0] || owner + ".github.io";
  if (link) {
    link.href = "https://github.com/" + owner + "/" + project;
    link.hidden = false;
  }
}
const reportLimit = 12 * 1024 * 1024;
const json = (data, status = 200) => Response.json(data, {status});
const problem = (detail, status = 400) => json({detail}, status);
const missingKey = "没有匹配的已保存结果。请先在「模型配置」填写支持浏览器直连的接口和 API Key。";
const streamingHeaders = {"Content-Type":"text/event-stream; charset=utf-8"};
const eventBytes = (event, data) => encoder.encode("event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n");

async function decodeReport(file) {
  if (!(file instanceof Blob)) throw new Error("请选择 Markdown 报告。");
  if (file.size > reportLimit) throw new Error("报告超过 12 MiB。");
  try { return new TextDecoder("utf-8", {fatal:true, ignoreBOM:true}).decode(await file.arrayBuffer()); }
  catch { throw new Error("请选择 GapMiner 导出的 UTF-8 Markdown 报告。"); }
}

async function importReport(file, signal) {
  const markdown = await decodeReport(file);
  const text = markdown.replace(/^\uFEFF/, "").replace(/\r\n?/g,"\n");
  const sections = text.split("\n## 原文证据卡片附录\n");
  const header = sections[0].split("\n## ")[0];
  const count = header.match(/^- \*\*有效文献数\*\*：([0-9]{1,9}) 篇$/m);
  const groups = [...sections[0].matchAll(/^## (推荐选题|待核查选题|已降级选题)（([0-9]{1,9})）$/gm)];
  if (sections.length < 2 || !groups.length || !count || text.includes("\0") ||
      !/^# (AI 文献缺口挖掘与选题分析报告|GapMiner 分析报告)\s*$/.test(header.split("\n")[0]) ||
      !/^- \*\*运行模式\*\*：live$/m.test(header)) {
    return problem("请选择 GapMiner 真实分析导出的完整报告，包含选题分组和原文证据卡片附录。");
  }
  const identity = "report:" + await sha256(file);
  return exclusive(identity, signal, async () => {
    const previous = await byIdentity(identity);
    if (previous) return json(previous.result);
    const id = crypto.randomUUID(), created = new Date().toISOString();
    const idea = header.match(/^- \*\*初步研究想法\*\*：(.+)$/m)?.[1]?.trim();
    const title = (idea && idea !== "（纯文献盲挖）" ? idea : file.name.replace(/\.md(?:own)?$/i, "")).slice(0,180);
    const result = {kind:"report", history_id:id, title, saved_at:created, markdown};
    const counts = {valid_files:Number(count[1]), cards:(sections[1].match(/^- \*\*\[E\d+\] /gm) || []).length,
      topics:groups.reduce((n,g) => n + Number(g[2]), 0), pending:Number(groups.find(g => g[1] === "待核查选题")?.[2] || 0)};
    await writeRecord({id, identity, kind:"report", title, created, result, counts});
    return json(result);
  });
}

function runWorker(options, files, signal, onEvent) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    const worker = new Worker(new URL("worker.mjs", import.meta.url), {type:"module"});
    const stop = () => {
      worker.terminate();
      signal?.removeEventListener("abort", abort);
    };
    const abort = () => { stop(); reject(signal.reason || new DOMException("已取消","AbortError")); };
    signal?.addEventListener("abort", abort, {once:true});
    worker.onerror = () => { stop(); reject(new Error("无法启动浏览器分析任务，请重新打开页面后重试。")); };
    worker.onmessage = ({data}) => {
      if (data.type === "event" && data.event !== "error") {
        onEvent?.(data.event, data.data);
        return;
      }
      stop();
      if (data.type === "done" || data.type === "source") resolve(data);
      else {
        const issue = data.data || data;
        const error = new Error(issue.message || "本次分析未完成。");
        error.status = issue.status || 400;
        error.details = issue;
        reject(error);
      }
    };
    worker.postMessage({options, files});
  });
}

async function fingerprintFiles(files, signal) {
  const inputs = [];
  for (const file of files) {
    signal.throwIfAborted();
    inputs.push({name:file.name, size:file.size, sha256:await sha256(file)});
  }
  return inputs;
}

async function persistNew(result, context, kind, identity, uploads, projectId) {
  const created = new Date().toISOString();
  const id = crypto.randomUUID();
  const saved = {...result, history_id:id, saved_at:created, source_uploads:uploads};
  const record = {id, kind, identity, created, project_id:projectId, result:saved, context,
    title:(saved.idea?.trim() || uploads[0].name).slice(0,180)};
  if (saved.audit_token) record.token = saved.audit_token;
  try {
    await writeRecord(record);
    return saved;
  } catch {
    saved.history_id = saved.saved_at = null;
    saved.history_save_warning = "浏览器未能保存这次分析，请在离开前导出 Markdown 报告，并检查站点存储空间。";
    unsavedReview = record;
    return saved;
  }
}

async function analyze(kind, init) {
  const form = init.body, files = form.getAll("files");
  if (!files.length) return problem("请选择 PDF 或 ZIP。");
  const controller = new AbortController();
  const signal = controller.signal;
  const abort = () => controller.abort();
  const token = init.headers?.["X-Restore-Token"];
  if (init.signal?.aborted) throw init.signal.reason;
  init.signal?.addEventListener("abort", abort, {once:true});
  if (token) activeRestores.set(token, controller);
  const clean = () => {
    init.signal?.removeEventListener("abort", abort);
    if (token) activeRestores.delete(token);
  };
  try {
    const o = {kind, key:form.get("api_key") || "", url:(form.get("base_url") || "").trim().replace(/\/+$/, ""),
      model:(form.get("model") || "").trim(), vision:(form.get("vision_model") || "").trim(),
      ocr:form.get("enable_ocr") === "true", idea:(form.get("idea") || "").trim(), names:files.map(f => f.name)};
    const uploads = await fingerprintFiles(files, signal);
    const report = form.get("report");
    if (kind === "restore") o.report = await decodeReport(report);
    const identity = await sha256(JSON.stringify([1, kind, uploads, o.idea, o.url, o.model,
      o.ocr, o.ocr ? o.vision || o.model : "", report ? await sha256(report) : null]));
    const existing = await byIdentity(identity);
    if (existing) {
      clean();
      return new Response(eventBytes("result",{...existing.result, history_reused:true}), {headers:streamingHeaders});
    }
    if (!o.key.trim()) { clean(); return problem(missingKey,401); }
    const stream = new ReadableStream({
      start(output) {
        const emit = (event,data) => { if (!signal.aborted) output.enqueue(eventBytes(event,data)); };
        if (kind === "analyze") emit("log",{level:"info",message:"正在加载浏览器分析引擎，准备读取 PDF。"});
        exclusive(identity, signal, async () => {
          const previous = await byIdentity(identity);
          if (previous) return {...previous.result, history_reused:true};
          const completed = await runWorker(o, files, signal, emit);
          return persistNew(completed.result, completed.context, kind, identity, uploads, form.get("project_id"));
        }).then(result => emit("result", result)).catch(err => {
          emit("error", {code:"ANALYSIS_ERROR",message:err.message,...err.details});
        }).finally(() => {
          clean();
          try { output.close(); } catch { /* Consumer already cancelled. */ }
        });
      },
      cancel:abort
    });
    return new Response(stream,{headers:streamingHeaders});
  } catch (err) {
    clean();
    throw err;
  }
}

async function recheck(init) {
  const q = JSON.parse(init.body);
  return exclusive("review:"+q.audit_token, init.signal, async () => {
    const temporary = unsavedReview?.token === q.audit_token;
    const row = temporary ? unsavedReview : await byToken(q.audit_token);
    if (!row) return problem("该记录已删除，或当前浏览器没有这批原文。",410);
    const r = row.result;
    if (r.audit_rechecks !== q.audit_rechecks || !r.audit_token) return json(r);
    if (!q.api_key) return problem("请先配置文本模型。",401);
    if (!row.context) return problem("未找到该选题的原文核查记录。",409);
    const {result, context} = await runWorker({kind:"recheck", record:r, context:row.context, topic_id:q.topic_id,
      key:q.api_key, url:q.base_url, model:q.model}, [], init.signal);
    if (result.audit_rechecks === r.audit_rechecks) return json(r);
    if (temporary) { unsavedReview = {...row,result,context}; return json(result); }
    result.saved_at = new Date().toISOString();
    result.history_reused = false;
    try {
      const stored = await writeRecord({...row, result, context}, r.audit_rechecks);
      return stored ? json(stored.result) : problem("该报告已删除。",410);
    } catch {
      result.history_save_warning = "本轮复核已完成，浏览器保存失败。请导出最新报告。";
      unsavedReview = {...row, result, context};
      return json(result);
    }
  });
}

// The desktop interface consumes Response and streaming events. These browser operations
// only read local assets and IndexedDB. Only the worker's model call goes to a provider.
export async function request(path, init = {}) {
  try {
    if (path === "/api/demo") return fetch(new URL("demo.json", site), {signal:init.signal});
    if (path === "/openapi.json") return json({info:{version:"pages"}});
    if (path === "/api/history") return json({items:await listRecords()});
    if (path === "/api/history/import-report") return await importReport(init.body.get("report"),init.signal);
    if (path.startsWith("/api/history/")) {
      const id = decodeURIComponent(path.slice("/api/history/".length));
      if (init.method === "DELETE") {
        await removeRecord(id);
        return new Response(null, {status:204});
      }
      const row = await byId(id);
      return row ? json(row.result) : problem("这条记录已删除或不在此浏览器中。",404);
    }
    if (path === "/api/analyze") return await analyze("analyze",init);
    if (path === "/api/restore-audit") return await analyze("restore",init);
    if (path === "/api/restore-audit/cancel") {
      activeRestores.get(JSON.parse(init.body).token)?.abort();
      return json({cancelled:true});
    }
    if (path === "/api/recheck") return await recheck(init);
    if (path === "/api/source-pdf") {
      const file = init.body.get("archive");
      const payload = await runWorker({kind:"source", names:[file.name],
        indices:JSON.parse(init.body.get("member_indices"))}, [file], init.signal);
      return new Response(payload.data, {headers:{"Content-Type":"application/pdf"}});
    }
    return problem("未识别的页面操作。",404);
  } catch (err) {
    if (err.name === "AbortError") throw err;
    return problem(err instanceof DOMException ? "浏览器无法读取或保存本网站的数据，请检查存储权限。" : err.message,
                   err.status || 400);
  }
}
