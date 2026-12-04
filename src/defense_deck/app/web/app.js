const queryProject = new URLSearchParams(window.location.search).get("project") || "";
const state = {
  projectId: queryProject || localStorage.getItem("defenseDeckProjectId") || "",
  timer: null,
  busy: false,
};
if (queryProject) localStorage.setItem("defenseDeckProjectId", queryProject);

const $ = (id) => document.getElementById(id);
const fileInput = $("paperInput");
const projectForm = $("projectForm");
const startButton = $("startButton");
const tableOcr = $("tableOcr");
const offline = $("offline");
const jobCard = $("jobCard");
const jobDot = $("jobDot");
const jobTitle = $("jobTitle");
const jobStatus = $("jobStatus");
const jobBar = $("jobBar");
const jobMessage = $("jobMessage");
const jobError = $("jobError");
const emptyState = $("emptyState");
const outlinePanel = $("outlinePanel");
const outlineList = $("outlineList");
const outlineGate = $("outlineGate");
const approveOutlineButton = $("approveOutlineButton");
const generateButton = $("generateButton");
const resultPanel = $("resultPanel");
const exportGate = $("exportGate");
const metricRow = $("metricRow");
const qaBox = $("qaBox");
const downloadButton = $("downloadButton");
const previewLink = $("previewLink");
const approveExportButton = $("approveExportButton");
const screenshotGallery = $("screenshotGallery");
const errorPanel = $("errorPanel");
const globalError = $("globalError");
const stagePill = $("stagePill");
const workspaceTitle = $("workspaceTitle");

const stageLabels = {
  draft: "未开始",
  outline_ready: "大纲待审批",
  deck_ready: "单页完成",
  rendered: "成稿待审批",
  reviewed: "已交付",
};

const jobTitles = {
  outline: "正在生成答辩大纲",
  generate: "正在生成答辩成稿",
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function setBusy(busy) {
  state.busy = busy;
  startButton.disabled = busy || !fileInput.files?.length;
  approveOutlineButton.disabled = busy;
  generateButton.disabled = busy;
  approveExportButton.disabled = busy;
}

function setStage(stage, job) {
  const failed = job?.status === "failed";
  stagePill.textContent = failed ? "执行失败" : stageLabels[stage] || "处理中";
  stagePill.className = "stage-pill";
  if (failed) stagePill.classList.add("is-failed");
  else if (stage === "reviewed") stagePill.classList.add("is-done");
  else if (stage === "outline_ready" || stage === "rendered") stagePill.classList.add("is-ready");
  else if (job?.status === "running" || job?.status === "queued") stagePill.classList.add("is-running");
}

function renderJob(job) {
  if (!job) {
    jobCard.classList.add("hidden");
    return;
  }
  jobCard.classList.remove("hidden");
  const running = job.status === "queued" || job.status === "running";
  jobDot.style.background = job.status === "failed" ? "#9c2f2a" : running ? "#c2410c" : "#0f766e";
  jobDot.style.animation = running ? "pulse 1.2s infinite" : "none";
  jobTitle.textContent = jobTitles[job.kind] || jobTitles.outline;
  jobStatus.textContent = job.status === "queued" ? "排队中" : job.status === "running" ? "执行中" : job.status === "failed" ? "失败" : "已完成";
  jobMessage.textContent = job.message || "";
  jobBar.style.width = running ? "42%" : job.status === "completed" ? "100%" : "8%";
  jobError.textContent = job.error || "";
  jobError.classList.toggle("hidden", !job.error);
}

function renderOutline(data) {
  const outline = data.outline || [];
  if (!outline.length) {
    outlinePanel.classList.add("hidden");
    return;
  }
  outlinePanel.classList.remove("hidden");
  outlineList.innerHTML = outline
    .map(
      (slide) => `
        <article class="outline-card">
          <span class="outline-number">${escapeHtml(slide.slide_id)}</span>
          <div>
            <h3>${escapeHtml(slide.title)}</h3>
            <p>${escapeHtml(slide.key_message)}</p>
          </div>
          <div class="outline-meta">
            ${escapeHtml(slide.duration_seconds)} 秒<br>
            ${escapeHtml(slide.evidence_count)} 条证据<br>
            ${escapeHtml(slide.layout)}
          </div>
        </article>
      `,
    )
    .join("");
  const approved = data.gates?.outline === "approved";
  outlineGate.textContent = approved ? "已批准" : "待审批";
  outlineGate.style.background = approved ? "#dcebc8" : "#e8e1d4";
  outlineGate.style.color = approved ? "#3f5f1d" : "#665f53";
  approveOutlineButton.classList.toggle("hidden", approved);
  generateButton.classList.toggle("hidden", !approved);
  generateButton.textContent = data.has_deck ? "重新生成成稿" : "生成 PPT 与截图";
}

function renderResult(data) {
  if (!data.has_pptx) {
    resultPanel.classList.add("hidden");
    return;
  }
  resultPanel.classList.remove("hidden");
  const screenshotCount = (data.screenshots || []).length;
  metricRow.innerHTML = `
    <div class="metric"><strong>${escapeHtml(screenshotCount)}</strong><span>成稿页数</span></div>
    <div class="metric"><strong>${escapeHtml(data.examiner_count)}</strong><span>预答辩问题</span></div>
    <div class="metric"><strong>${escapeHtml(data.qa?.blocking ?? "—")}</strong><span>QA 阻塞问题</span></div>
    <div class="metric"><strong>${escapeHtml(data.gates?.export === "approved" ? "已批准" : "待审批")}</strong><span>导出状态</span></div>
  `;

  const qa = data.qa;
  if (!qa) {
    qaBox.innerHTML = `<div class="qa-line">QA 尚未执行</div>`;
  } else if (qa.passed) {
    qaBox.innerHTML = `<div class="qa-line">截图与版式检查通过，没有阻塞问题。</div>`;
  } else {
    qaBox.innerHTML = qa.issues
      .map(
        (issue) => `
          <div class="qa-line ${issue.severity === "error" ? "bad" : "warn"}">
            ${escapeHtml(issue.slide_id || "全局")} · ${escapeHtml(issue.message)}
          </div>
        `,
      )
      .join("");
  }
  if ((data.revisions || []).length) {
    qaBox.innerHTML += data.revisions
      .map(
        (record) => `
          <div class="qa-line">
            自动修订第 ${escapeHtml(record.round)} 轮 · ${escapeHtml(record.slide_ids.join("、"))}
            · ${escapeHtml(record.before_blocking)} → ${escapeHtml(record.after_blocking)}
          </div>
        `,
      )
      .join("");
  }

  downloadButton.href = data.pptx_url || "#";
  downloadButton.classList.toggle("hidden", !data.pptx_url);
  previewLink.href = data.preview_url || "#";
  previewLink.classList.toggle("hidden", !data.preview_url);
  const canApprove = data.qa?.passed && data.gates?.export !== "approved";
  approveExportButton.classList.toggle("hidden", !canApprove);
  exportGate.textContent = data.gates?.export === "approved" ? "已批准" : "待审批";
  exportGate.style.background = data.gates?.export === "approved" ? "#dcebc8" : "#e8e1d4";
  exportGate.style.color = data.gates?.export === "approved" ? "#3f5f1d" : "#665f53";

  screenshotGallery.innerHTML = (data.screenshots || [])
    .map(
      (url, index) => `
        <a href="${escapeHtml(url)}" target="_blank" rel="noopener">
          <img src="${escapeHtml(url)}" alt="第 ${index + 1} 页" loading="lazy">
        </a>
      `,
    )
    .join("");
}

function render(data) {
  const job = data.job;
  renderJob(job);
  const failed = job?.status === "failed";
  errorPanel.classList.toggle("hidden", !failed);
  globalError.textContent = failed ? job.error || "执行失败" : "";
  workspaceTitle.textContent = data.paper_title || (state.projectId ? "处理中" : "等待论文");
  setStage(data.stage || "draft", job);
  renderOutline(data);
  renderResult(data);

  const active = job && (job.status === "queued" || job.status === "running");
  emptyState.classList.toggle(
    "hidden",
    Boolean(active || data.outline?.length || data.has_pptx || failed),
  );
  setBusy(Boolean(active));
}

async function readError(response) {
  try {
    const data = await response.json();
    return typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
  } catch {
    return `请求失败（${response.status}）`;
  }
}

async function fetchProject() {
  if (!state.projectId) return;
  try {
    const response = await fetch(`/api/projects/${state.projectId}`, { cache: "no-store" });
    if (response.status === 404) {
      localStorage.removeItem("defenseDeckProjectId");
      state.projectId = "";
      return;
    }
    if (!response.ok) throw new Error(await readError(response));
    const data = await response.json();
    render(data);
    if (data.job && (data.job.status === "queued" || data.job.status === "running")) {
      schedulePoll();
    }
  } catch (error) {
    errorPanel.classList.remove("hidden");
    globalError.textContent = error.message;
    setBusy(false);
  }
}

function schedulePoll() {
  clearTimeout(state.timer);
  state.timer = setTimeout(fetchProject, 1300);
}

projectForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = fileInput.files?.[0];
  if (!file) {
    errorPanel.classList.remove("hidden");
    globalError.textContent = "请先选择一份论文文件。";
    return;
  }
  setBusy(true);
  errorPanel.classList.add("hidden");
  const body = new FormData();
  body.append("paper", file);
  body.append("audience", $("audience").value);
  body.append("duration_seconds", $("duration").value);
  body.append("writer_mode", $("writerMode").value);
  body.append("writer_workers", $("workers").value);
  body.append("table_ocr", String(tableOcr.checked));
  body.append("generate_images", String($("generateImages").checked));
  body.append("revision_rounds", $("autoRevision").checked ? "1" : "0");
  body.append("offline", String(offline.checked));
  try {
    const response = await fetch("/api/projects", { method: "POST", body });
    if (!response.ok) throw new Error(await readError(response));
    const data = await response.json();
    state.projectId = data.project_id;
    localStorage.setItem("defenseDeckProjectId", state.projectId);
    history.replaceState({}, "", `?project=${state.projectId}`);
    render({ job: data.job, stage: "draft", outline: [] });
    schedulePoll();
  } catch (error) {
    errorPanel.classList.remove("hidden");
    globalError.textContent = error.message;
    setBusy(false);
  }
});

approveOutlineButton.addEventListener("click", async () => {
  setBusy(true);
  try {
    const response = await fetch(`/api/projects/${state.projectId}/approve-outline`, { method: "POST" });
    if (!response.ok) throw new Error(await readError(response));
    await fetchProject();
    generateButton.classList.remove("hidden");
  } catch (error) {
    globalError.textContent = error.message;
    errorPanel.classList.remove("hidden");
    setBusy(false);
  }
});

generateButton.addEventListener("click", async () => {
  setBusy(true);
  errorPanel.classList.add("hidden");
  try {
    const response = await fetch(`/api/projects/${state.projectId}/generate`, { method: "POST" });
    if (!response.ok) throw new Error(await readError(response));
    schedulePoll();
  } catch (error) {
    globalError.textContent = error.message;
    errorPanel.classList.remove("hidden");
    setBusy(false);
  }
});

approveExportButton.addEventListener("click", async () => {
  setBusy(true);
  try {
    const response = await fetch(`/api/projects/${state.projectId}/approve-export`, { method: "POST" });
    if (!response.ok) throw new Error(await readError(response));
    await fetchProject();
  } catch (error) {
    globalError.textContent = error.message;
    errorPanel.classList.remove("hidden");
    setBusy(false);
  }
});

$("refreshButton").addEventListener("click", fetchProject);

fileInput.addEventListener("change", () => {
  const file = fileInput.files?.[0];
  $("fileLabel").textContent = file ? file.name : "拖入或选择论文";
  startButton.disabled = !file || state.busy;
});

const generateImages = $("generateImages");

function syncWriterCapabilities() {
  const unified = $("writerMode").value === "unified";
  if (offline.checked) {
    tableOcr.checked = false;
    tableOcr.disabled = true;
    generateImages.checked = false;
    generateImages.disabled = true;
  } else {
    tableOcr.disabled = false;
    generateImages.disabled = unified;
    if (unified) generateImages.checked = false;
  }
}

offline.addEventListener("change", syncWriterCapabilities);
$("writerMode").addEventListener("change", syncWriterCapabilities);

const dropzone = document.querySelector(".dropzone");
["dragenter", "dragover"].forEach((name) =>
  dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    dropzone.classList.add("dragging");
  }),
);
["dragleave", "drop"].forEach((name) =>
  dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    dropzone.classList.remove("dragging");
  }),
);
dropzone.addEventListener("drop", (event) => {
  if (event.dataTransfer.files?.length) {
    fileInput.files = event.dataTransfer.files;
    $("fileLabel").textContent = event.dataTransfer.files[0].name;
    startButton.disabled = state.busy;
  }
});

syncWriterCapabilities();
if (state.projectId) {
  setStage("draft");
  fetchProject();
}
