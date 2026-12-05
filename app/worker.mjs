import {loadPyodide} from "../vendor/pyodide.mjs";

const site = new URL("../", import.meta.url);
const vendor = new URL("vendor/", site);
const core = new URL("engine/", site);
self.gapMinerEvent = (event, payload) => self.postMessage({type:"event", event, data:JSON.parse(payload)});
self.gapMinerFinished = payload => self.postMessage({type:"done", ...JSON.parse(payload)});
self.gapMinerSource = bytes => {
  const data = Uint8Array.from(bytes);
  self.postMessage({type:"source", data}, [data.buffer]);
};

// Called only for the endpoint explicitly configured in the model dialog.
self.gapMinerModelRequest = async (target, headers, payload, seconds) => {
  const timeout = new AbortController();
  const timer = setTimeout(() => timeout.abort(), seconds * 1000);
  try {
    const url = new URL(target);
    if (!(url.protocol === "https:" || (url.protocol === "http:" &&
        ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) || url.username || url.password) {
      return JSON.stringify({error:"模型接口需要使用 HTTPS 地址。本机调试可使用 localhost。"});
    }
    const response = await fetch(url, {method:"POST", headers:JSON.parse(headers), body:payload,
      signal:timeout.signal, mode:"cors", credentials:"omit", redirect:"error", referrerPolicy:"no-referrer"});
    return JSON.stringify({status:response.status, text:await response.text()});
  } catch {
    const error = timeout.signal.aborted ? "模型响应超时。" :
      "浏览器无法连接模型接口。请检查网络、接口地址及服务商是否允许来自此站点的跨域请求（CORS）。";
    return JSON.stringify({error});
  } finally {
    clearTimeout(timer);
  }
};

async function asset(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error("未能载入网站文件 " + new URL(url).pathname.split("/").pop());
  return res;
}

self.onmessage = async ({data:{options, files}}) => {
  try {
    const py = await loadPyodide({indexURL:vendor.href});
    const sourceOnly = options.kind === "source";
    const manifest = await (await asset(new URL("files.json", core))).json();
    const names = sourceOnly ? ["backend/uploads.py","worker_engine.py"] : manifest;
    py.FS.mkdirTree("/app/backend");
    py.FS.writeFile("/app/backend/__init__.py", "");
    py.FS.mkdirTree("/inputs");
    py.FS.mount(py.FS.filesystems.WORKERFS, {blobs:files.map((data,i) => ({name:String(i),data}))}, "/inputs");
    await Promise.all([
      ...names.map(async name => py.FS.writeFile("/app/"+name, await (await asset(new URL(name,core))).text())),
      ...(sourceOnly ? [] : [py.loadPackage(["pydantic",new URL("pypdf-7.2.0-py3-none-any.whl", vendor).href])])
    ]);
    py.globals.set("job_options", JSON.stringify(options));
    await py.runPythonAsync(`import sys
sys.path.insert(0, "/app")
from worker_engine import execute
import json
from js import postMessage
from pyodide.ffi import to_js
try:
    await execute(job_options)
except Exception as exc:
    # Surface application messages; never serialize credentials, model prompts or a traceback.
    from js import Object
    message = getattr(exc, "message", None) or (str(exc) if isinstance(exc, ValueError) else "浏览器处理失败（" + type(exc).__name__ + "）。")
    postMessage(to_js({"type": "error", "message": message, "status": getattr(exc, "status_code", 400)}, dict_converter=Object.fromEntries))
`);
  } catch (error) {
    self.postMessage({type:"error", status:503, message:"浏览器分析引擎加载失败，请检查静态文件是否完整并重试。" +
      (error.message?.startsWith("未能载入网站文件") ? " " + error.message : "")});
  }
};
