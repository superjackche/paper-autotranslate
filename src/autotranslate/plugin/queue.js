/* global Zotero, Services, Components */
var PaperAutoV5 = class {
  constructor(api, prompt) {
    this.api = api;
    this.prompt = prompt || Services.prompt;
    this.artifactData = new Map();
  }
  requestBody(mode, source, options = {}) {
    return {
      source_key: source,
      mode,
      engine: options.engine || "auto",
      model_policy: options.modelPolicy || "quality",
      force: options.force === true,
      idempotency_key: options.idempotencyKey ||
        (mode + ":" + source + ":" + Date.now().toString(36) + ":" + Math.random().toString(36).slice(2))
    };
  }
  async create(mode, source, options) {
    const body = this.requestBody(mode, source, options);
    if (options?.outputs) {
      if (!Array.isArray(options.outputs) || !options.outputs.length ||
          options.outputs.some(kind => !["mono", "dual"].includes(kind)) ||
          new Set(options.outputs).size !== options.outputs.length) {
        throw new Error("输出必须为 mono/dual 的非空子集");
      }
      body.outputs = options.outputs;
    }
    return this.api.call("/api/v1/jobs", body);
  }
  async approval(job, decision, reviewerOverride) {
    let reviewedBy = (reviewerOverride || "").trim();
    if (!reviewedBy) {
      const value = { value: "" };
      if (!this.prompt.prompt(null, "Paper AutoTranslate", "复核者姓名", value, null, {})) {
        throw new Error("批准或拒绝必须填写复核者姓名");
      }
      reviewedBy = value.value.trim();
    }
    if (!reviewedBy) throw new Error("批准或拒绝必须填写复核者姓名");
    if (decision !== "approve" && decision !== "reject") throw new Error("无效的审校决定");
    const sha = job?.qa?.report_sha256;
    if (!/^[0-9a-f]{64}$/.test(sha || "")) throw new Error("缺少有效的 QA 报告 SHA-256");
    return this.api.call("/api/v1/jobs/" + encodeURIComponent(job.id) + "/qa/approve", {
      report_sha256: sha, reviewed_by: reviewedBy, decision, notes: ""
    });
  }
  async open(path, name) {
    const isPdf = name.endsWith(".pdf");
    const response = await this.api.call(path, undefined, isPdf ? { responseType: "arraybuffer" } : {});
    if (response === undefined || response === null) throw new Error("后台未返回报告或页面数据");
    const types = {
      "qa-report.json": "application/json",
      "segments.jsonl": "application/x-ndjson",
      "translations.jsonl": "application/x-ndjson"
    };
    const type = types[name] || (isPdf ? "application/pdf" : "application/json");
    const file = Components.classes["@mozilla.org/file/local;1"].createInstance(Components.interfaces.nsIFile);
    file.initWithPath(Zotero.DataDirectory.dir);
    file.append((jobId(path) || "paper-auto") + "-" + name.replaceAll("/", "-"));
    const stream = Components.classes["@mozilla.org/network/file-output-stream;1"]
      .createInstance(Components.interfaces.nsIFileOutputStream);
    stream.init(file, 0x02 | 0x08 | 0x20, 0o600, 0);
    try {
      if (isPdf) stream.write(response, response.byteLength);
      else {
        const text = typeof response === "string" ? response : JSON.stringify(response, null, 2);
        stream.write(text, text.length);
      }
    } finally {
      stream.close();
    }
    await Zotero.launchFile(file.path, type);
    return file.path;
  }
};

function jobId(path) {
  return (path.match(/\/api\/v1\/jobs\/([^/]+)/) || [])[1] || "";
}

function launchPath(path) {
  const url = new URL(path, "https://paper-auto.invalid");
  if (url.origin !== "https://paper-auto.invalid" || url.username || url.password) {
    throw new Error("报告地址必须为同源相对路径");
  }
  const match = url.pathname.match(
    /^\/api\/v1\/jobs\/([0-9a-f]{64})\/artifacts\/(qa-report\.json|manifest\.json|segments\.jsonl|translations\.jsonl|glossary\.json|outputs\/(?:zh|bilingual)\.pdf)$/
  );
  if (!match) throw new Error("不支持的报告地址");
  return { path: url.pathname, jobId: match[1], name: match[2] };
}

var PaperAutoQueue = class {
  constructor(api, document, window, prompt) {
    this.api = api;
    this.document = document;
    this.window = window;
    this.v5 = api.paperAutoV5 || new PaperAutoV5(api, prompt);
    this.jobs = new Map();
    this.requests = new Map();
    this.paused = false;
    this.filter = "all";
    this.query = "";
    this.lastStatus = null;
    this.titleCache = new Map();
    this.titlePending = new Set();
  }

  isPlaceholderTitle(title) {
    const t = (title || "").trim();
    return !t || t === "PDF" || t === "原文 PDF" || t === "Full Text PDF" || t === "等待论文元数据";
  }

  resolveLocalTitle(sourceKey, titleNode) {
    if (!sourceKey || typeof Zotero === "undefined") return;
    if (this.titleCache.has(sourceKey)) {
      const cached = this.titleCache.get(sourceKey);
      if (cached && titleNode) titleNode.textContent = cached;
      return;
    }
    if (this.titlePending.has(sourceKey)) return;
    this.titlePending.add(sourceKey);
    Promise.resolve().then(async () => {
      try {
        const item = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, sourceKey);
        if (!item) return;
        let resolved = "";
        if (item.parentItemID) {
          const parent = await Zotero.Items.getAsync(item.parentItemID);
          if (parent) resolved = (parent.getField("title") || "").trim();
        }
        if (!resolved) {
          const fname = (item.attachmentFilename || "").replace(/\.pdf$/i, "").trim();
          if (fname) resolved = fname;
        }
        if (resolved) {
          this.titleCache.set(sourceKey, resolved);
          if (titleNode) titleNode.textContent = resolved;
        }
      } catch (_err) {
        // ignore lookup failures
      } finally {
        this.titlePending.delete(sourceKey);
      }
    });
  }

  el(tag, cls, text) {
    const node = this.document.createElementNS("http://www.w3.org/1999/xhtml", tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  setError(msg) {
    const box = this.document.getElementById("error");
    box.textContent = msg || "";
    box.className = msg ? "banner show" : "banner";
  }

  stateMeta(job) {
    const s = job.qa?.status === "manual_review" ? "manual_review" : (job.state || "waiting");
    const map = {
      done: ["已完成", "badge-ok", "done"],
      translated: ["已翻译", "badge-ok", "done"],
      passed: ["已通过", "badge-ok", "done"],
      queued: ["排队中", "badge-run", "active"],
      running: ["翻译中", "badge-run", "active"],
      publishing: ["回挂中", "badge-run", "active"],
      redo: ["待重译", "badge-run", "active"],
      manual_review: ["待复核", "badge-warn", "review"],
      failed: ["需处理", "badge-err", "failed"],
      blocked: ["已阻断", "badge-err", "failed"],
      waiting: ["等待同步", "badge-idle", "active"],
      cancelled: ["已取消", "badge-idle", "failed"],
      skipped: ["已跳过", "badge-idle", "done"]
    };
    return map[s] || [s, "badge-idle", "active"];
  }

  modelSummary(job) {
    const actual = [...new Set(job.actual_models || (job.actual_model ? [job.actual_model] : []))];
    const req = [...new Set(job.requested_models || (job.requested_model ? [job.requested_model] : []))];
    if (actual.length) return actual.join(", ");
    if (req.length) return req.join(", ");
    const ms = (job.models || []).map(m => m.actual_model || m.requested_model).filter(Boolean);
    return ms.length ? [...new Set(ms)].join(", ") : "";
  }

  ocrSummary(job) {
    const ocr = job.ocr || {};
    if (!ocr.requested_layout_model && !ocr.actual_model) return "数字 PDF";
    return "OCR: " + (ocr.actual_model || ocr.requested_layout_model);
  }

  collectRows(status) {
    this.jobs.clear();
    this.requests.clear();
    for (const job of status.jobs || []) if (job.id) this.jobs.set(job.id, job);
    const rows = new Map();
    const seenJobs = new Set();
    const seenSources = new Set();
    for (const req of status.requests || []) {
      const jid = req.job_id || req.job;
      if (jid) {
        this.requests.set(jid, req);
        seenJobs.add(jid);
      }
      const base = (jid && this.jobs.get(jid)) || req;
      const src = req.source || base.source_key || base.source;
      const key = src || base.id;
      if (src) seenSources.add(src);
      if (rows.has(key)) continue;
      const rawTitle = (req.title || base.title || "").trim();
      const displayTitle = (!rawTitle || rawTitle === "PDF" || rawTitle === "原文 PDF")
        ? ("Zotero 附件 · " + (src || (base.id || "").slice(0, 8)))
        : rawTitle;
      rows.set(key, {
        ...base,
        source: src,
        title: displayTitle,
        state: req.state || base.state,
        error: req.error || base.error
      });
    }
    for (const job of this.jobs.values()) {
      const src = job.source_key || job.source;
      if (!job.id || seenJobs.has(job.id) || (src && seenSources.has(src)) || rows.has(job.id)) continue;
      rows.set(job.id, {
        ...job,
        source: src,
        title: job.title || ("Zotero 任务 · " + (src || job.id.slice(0, 8)))
      });
    }
    return [...rows.values()];
  }

  renderTabs(allRows) {
    const counts = { all: allRows.length, active: 0, done: 0, review: 0, failed: 0 };
    for (const r of allRows) counts[this.stateMeta(r)[2]]++;
    const defs = [
      ["all", "全部"],
      ["active", "进行中"],
      ["done", "已完成"],
      ["review", "待复核"],
      ["failed", "需处理"]
    ];
    const bar = this.document.getElementById("tabs");
    bar.replaceChildren();
    for (const [id, label] of defs) {
      if (id !== "all" && id !== "active" && id !== "done" && counts[id] === 0 && this.filter !== id) continue;
      const btn = this.el("button", "tab" + (this.filter === id ? " active" : ""), `${label} (${counts[id]})`);
      btn.onclick = () => {
        this.filter = id;
        if (this.lastStatus) this.render(this.lastStatus);
      };
      bar.append(btn);
    }
  }

  addArtifactLink(container, label, path) {
    const a = this.el("a", "pill-link", label);
    a.href = "#";
    a.onclick = ev => {
      ev.preventDefault();
      Promise.resolve()
        .then(() => this.v5.open(path, launchPath(path).name))
        .catch(err => this.setError(err.message));
    };
    container.append(a);
  }

  renderRow(job) {
    const tr = this.el("tr");
    const [stateLabel, badgeCls] = this.stateMeta(job);

    // Col 1: Title + clean chips
    const tdPaper = this.el("td");
    const cachedTitle = job.source ? this.titleCache.get(job.source) : "";
    const titleText = cachedTitle || job.title || "Zotero 附件";
    const titleNode = this.el("div", "paper-title", titleText);
    if (!cachedTitle && job.source && (this.isPlaceholderTitle(job.title) || titleText.startsWith("Zotero 附件"))) {
      this.resolveLocalTitle(job.source, titleNode);
    }
    tdPaper.append(titleNode);
    const meta = this.el("div", "meta-row");
    if (job.engine) meta.append(this.el("span", "chip", job.engine));
    if (job.stage) meta.append(this.el("span", "chip", job.stage));
    const model = this.modelSummary(job);
    if (model) meta.append(this.el("span", "chip", model));
    meta.append(this.el("span", "chip", this.ocrSummary(job)));
    tdPaper.append(meta);
    tr.append(tdPaper);

    // Col 2: Status badge
    const tdState = this.el("td");
    tdState.append(this.el("span", "badge " + badgeCls, stateLabel));
    if (job.error) {
      const err = this.el("div", "err-note", job.error);
      err.title = job.error;
      tdState.append(err);
    }
    tr.append(tdState);

    // Col 3: Deduplicated artifacts
    const tdOut = this.el("td");
    const links = this.el("div", "links");
    const seen = new Set();
    const addOnce = (label, path) => {
      if (seen.has(path)) return;
      seen.add(path);
      this.addArtifactLink(links, label, path);
    };
    for (const art of job.artifacts || []) {
      const path = typeof art === "string" ? art : art?.url;
      if (typeof path !== "string") continue;
      if (!/^\/api\/v1\/jobs\/[0-9a-f]{64}\/artifacts\/(?:qa-report\.json|outputs\/(?:zh|bilingual)\.pdf)$/.test(path)) continue;
      if (path.endsWith("zh.pdf")) addOnce("单语 PDF", path);
      else if (path.endsWith("bilingual.pdf")) addOnce("双语 PDF", path);
      else if (path.endsWith("qa-report.json")) addOnce("QA 报告", path);
    }
    if (!seen.size && /^[0-9a-f]{64}$/.test(job.id || "") && job.engine && job.engine !== "legacy") {
      addOnce("QA 报告", "/api/v1/jobs/" + encodeURIComponent(job.id) + "/artifacts/qa-report.json");
    }
    if (!links.childNodes.length) links.append(this.el("span", "chip", "—"));
    tdOut.append(links);
    tr.append(tdOut);

    // Col 4: Practical actions
    const tdAct = this.el("td");
    const actRow = this.el("div", "act-row");
    if (job.source) {
      const redoBtn = this.el("button", "btn btn-sm", job.state === "failed" ? "重试" : "1.8 重译");
      redoBtn.onclick = async () => {
        redoBtn.disabled = true;
        redoBtn.textContent = "提交中…";
        try {
          await this.v5.create("translate", job.source, {
            engine: "paperlocale",
            modelPolicy: "primary",
            outputs: ["mono", "dual"],
            force: true
          });
          await this.refresh();
        } catch (err) {
          this.setError("重译提交失败：" + err.message);
          redoBtn.disabled = false;
          redoBtn.textContent = "1.8 重译";
        }
      };
      actRow.append(redoBtn);
    }
    tdAct.append(actRow);

    if (job.qa?.status === "manual_review" && !job.preview) {
      const rbox = this.el("div", "review-box");
      const inp = this.el("input", "review-input");
      inp.type = "text";
      inp.placeholder = "复核者姓名";
      const ok = this.el("button", "btn btn-sm btn-primary", "批准");
      const no = this.el("button", "btn btn-sm btn-danger", "拒绝");
      const decide = decision => {
        if (!inp.value.trim()) { this.setError("批准或拒绝必须填写复核者姓名"); return; }
        ok.disabled = no.disabled = inp.disabled = true;
        this.v5.approval(job, decision, inp.value.trim())
          .then(() => this.refresh())
          .catch(err => this.setError(err.message))
          .finally(() => { ok.disabled = no.disabled = inp.disabled = false; });
      };
      ok.onclick = () => decide("approve");
      no.onclick = () => decide("reject");
      rbox.append(inp, ok, no);
      tdAct.append(rbox);
    }

    tr.append(tdAct);
    return tr;
  }

  render(status) {
    this.lastStatus = status;
    const allRows = this.collectRows(status);
    this.renderTabs(allRows);
    const q = this.query.trim().toLowerCase();
    const visible = allRows.filter(r => {
      if (this.filter !== "all" && this.stateMeta(r)[2] !== this.filter) return false;
      if (q && !(r.title || "").toLowerCase().includes(q)) return false;
      return true;
    });
    const body = this.document.getElementById("jobs");
    body.replaceChildren();
    if (!visible.length) {
      const tr = this.el("tr");
      const td = this.el("td", "empty", "没有匹配的论文任务");
      td.colSpan = 4;
      tr.append(td);
      body.append(tr);
      return;
    }
    for (const r of visible) body.append(this.renderRow(r));
  }

  async refresh() {
    try {
      const status = await this.api.call("/status");
      this.paused = !!status.paused;
      const pauseBtn = this.document.getElementById("pause");
      pauseBtn.disabled = false;
      pauseBtn.textContent = this.paused ? "继续队列" : "暂停队列";
      const outbox = this.api.pending().length;
      const wait = {
        disk_space: "等待磁盘空间",
        memory: "等待可用内存",
        manual_translation: "等待手动翻译完成",
        preferred_model_recovery: "等待首选模型恢复后重译"
      }[status.queue_wait];
      this.setError([
        wait,
        status.worker_error,
        status.discovery_error,
        this.api.prefetch.error,
        outbox ? outbox + " 份论文等待提交" : ""
      ].filter(Boolean).join("\n"));
      this.render(status);
    } catch (error) {
      this.setError("连接后台失败：" + error.message + "\n请检查 Tailscale 与后台服务。");
    }
  }

  bind() {
    this.document.getElementById("refresh").onclick = () => this.refresh();
    this.document.getElementById("pause").onclick = async () => {
      try {
        await this.api.call("/pause", { paused: !this.paused });
        await this.refresh();
      } catch (error) {
        this.setError(error.message);
      }
    };
    const search = this.document.getElementById("search");
    search.oninput = () => {
      this.query = search.value;
      if (this.lastStatus) this.render(this.lastStatus);
    };
    const timer = this.window.setInterval(() => this.refresh(), 15000);
    this.window.addEventListener("unload", () => this.window.clearInterval(timer));
    this.refresh();
  }
};

if (typeof window !== "undefined") {
  window.addEventListener("DOMContentLoaded", () => {
    const queue = new PaperAutoQueue(window.arguments[0], document, window);
    queue.bind();
  });
}
