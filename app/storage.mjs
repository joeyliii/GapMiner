// GitHub Pages project sites share an origin. Keep this site's records in its own database.
const scope = new URL("../", import.meta.url).pathname;
const databaseName = "GapMiner:" + scope;
let connection;

function openDatabase() {
  if (!connection) {
    connection = new Promise((resolve, reject) => {
      const request = indexedDB.open(databaseName, 1);
      request.onupgradeneeded = () => {
        const records = request.result.createObjectStore("records", {keyPath:"id"});
        records.createIndex("identity", "identity", {unique:true});
        records.createIndex("token", "token", {unique:true});
        request.result.createObjectStore("summaries", {keyPath:"id"});
      };
      request.onerror = () => reject(request.error);
      request.onsuccess = () => {
        const db = request.result;
        db.onversionchange = () => { db.close(); connection = undefined; };
        resolve(db);
      };
    }).catch(error => { connection = undefined; throw error; });
  }
  return connection;
}

async function read(storeName, operation) {
  const db = await openDatabase();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName);
    const req = operation(tx.objectStore(storeName));
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export const byId = id => read("records", s => s.get(id));
export const byIdentity = identity => read("records", s => s.index("identity").get(identity));
export const byToken = token => read("records", s => s.index("token").get(token));
export async function listRecords() {
  const rows = await read("summaries", s => s.getAll());
  return rows.sort((a,b) => b.saved_at.localeCompare(a.saved_at) || b.id.localeCompare(a.id));
}

function summary(record) {
  const r = record.result;
  const counts = record.kind === "report" ? record.counts : {
    valid_files:r.valid_files, cards:r.evidence_cards.length, topics:r.topics.length,
    pending:r.topics.filter(t => t.confidence === "unverified").length
  };
  return {id:record.id, kind:record.kind, title:record.title, created_at:record.created, project_id:record.project_id,
          saved_at:r.saved_at, ...counts};
}

// Both stores are committed by the same transaction. A late review must not resurrect a deleted report.
export async function writeRecord(record, expectedRevision = null) {
  const db = await openDatabase();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(["records","summaries"], "readwrite");
    const records = tx.objectStore("records");
    let stored = record;
    const write = () => {
      records.put(record);
      tx.objectStore("summaries").put(summary(record));
    };
    if (expectedRevision === null) {
      write();
    } else {
      const req = records.get(record.id);
      req.onsuccess = () => {
        if (req.result?.result.audit_rechecks === expectedRevision) write();
        else stored = req.result;
      };
    }
    tx.oncomplete = () => resolve(stored);
    tx.onabort = tx.onerror = () => reject(tx.error || new Error("浏览器存储写入失败。"));
  });
}

export async function removeRecord(id) {
  const db = await openDatabase();
  return new Promise((resolve,reject) => {
    const tx = db.transaction(["records","summaries"], "readwrite");
    tx.objectStore("records").delete(id);
    tx.objectStore("summaries").delete(id);
    tx.oncomplete = resolve;
    tx.onabort = tx.onerror = () => reject(tx.error);
  });
}

export async function exclusive(key, signal, run) {
  if (!navigator.locks) throw new Error("请用支持 Web Locks 的现代浏览器，通过 HTTPS 或 localhost 打开此网站。");
  return navigator.locks.request(databaseName + ":" + key, signal ? {signal} : {}, run);
}

export async function sha256(value) {
  const bytes = value instanceof Blob ? await value.arrayBuffer() : new TextEncoder().encode(value);
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(digest, b => b.toString(16).padStart(2,"0")).join("");
}
