/* PaperStage · 论文答辩工作台前端
   纯原生脚本：状态轮询、阶段导轨、画布标签页、检查器与单页审阅。
   所有来自接口或用户的文本都经过 escapeHtml / html`` 模板转义后再写入 DOM。 */

(() => {
  "use strict";

  /* ------------------------------------------------------------------ 常量 */

  const STORAGE_KEY = "paperStageProjectId";
  const PROJECT_PATTERN = /^[0-9a-f]{12}$/;
  const POLL_INTERVAL = 1300;
  const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;
  const MAX_TEMPLATE_BYTES = 50 * 1024 * 1024;
  const MAX_BULLETS = 8;
  const TAB_ORDER = ["outline", "deck", "slide", "audit"];

  /* 这些映射在 setLang() 里由 applyLocaleLabels() 按当前词条填充。 */
  let STAGE_LABELS = {};
  let STAGE_NOTES = {};
  let JOB_TITLES = {};
  let JOB_STEPS = {};
  let JOB_STATUS_LABELS = {};
  let LAYOUT_LABELS = {};
  let KIND_LABELS = {};
  let DIFFICULTY_LABELS = {};
  let SEVERITY_LABELS = {};
  let PACING_TONES = {};
  let AUDIT_KIND_LABELS = {};
  let AUDIT_SOURCE_LABELS = {};
  let DIFF_FIELD_LABELS = {};

  /* ------------------------------------------------------------------ 状态 */

  const queryProject = new URLSearchParams(window.location.search).get("project") || "";
  const savedProject = (() => {
    try {
      return localStorage.getItem(STORAGE_KEY) || "";
    } catch {
      return "";
    }
  })();

  const state = {
    projectId: PROJECT_PATTERN.test(queryProject)
      ? queryProject
      : PROJECT_PATTERN.test(savedProject)
        ? savedProject
        : "",
    data: null,
    timer: null,
    busy: false,
    pollingJob: false,
    projectRequest: 0,
    slideRequest: 0,
    hydrated: false,
    fetchError: "",
    tab: "outline",
    tabTouched: false,
    available: { outline: false, deck: false, slide: false },
    slideId: "",
    loadedSlideId: "",
    slideDetail: null,
    slidePart: 1,
    slideListKey: "",
    pendingSlideReload: false,
    gallery: [],
    galleryKey: "",
    outlineKey: "",
    outlineLanguageKey: "",
    qaKey: "",
    overviewKey: "",
    pacingKey: "",
    recentKey: "",
    rehearsalKey: "",
    templates: [],
    templateLibraryKey: "",
    templateSelect: "",
    templateBusy: false,
    lightboxIndex: 0,
    lightboxReturn: null,
    presenter: null,
    presenterIndex: 0,
    presenterElapsed: 0,
    presenterStartedAt: null,
    presenterTimer: null,
    presenterReturn: null,
    lang: "zh",
    langFollowed: false,
    sse: false,
    compareRuns: [],
    compareLoading: false,
    compareIndex: 0,
    compareRunId: "",
    auditKey: "",
    auditLoading: false,
    auditStructureReady: false,
    timeline: null,
    auditRuns: [],
    diffFrom: "__auto__",
    diffTo: "",
    diffSlide: "",
    diffData: null,
    diffRequest: 0,
    comments: null,
    commentsSlideId: "",
    commentsProject: "",
    commentsRequest: 0,
    auth: false,
    user: null,
    view: "canvas",
  };

  if (PROJECT_PATTERN.test(queryProject)) {
    try {
      localStorage.setItem(STORAGE_KEY, queryProject);
    } catch {
      /* 隐私模式下忽略存储失败 */
    }
  }

  /* ------------------------------------------------------------------ 工具 */

  const $ = (id) => document.getElementById(id);

  /* ------------------------------------------------------------------ 界面语言 */
  /* 词条在 /static/locales/zh.json 和 en.json：ui 给脚本用，static 给页面静态文案用。
     中文是源语言，静态文案不需要映射；切回中文时靠首次记录的原值还原。 */

  const LANG_STORAGE_KEY = "paperStageLocale";
  let locale = { ui: {}, static: {} };
  let fallbackUi = {};
  const textOriginals = new WeakMap();
  const attrOriginals = new WeakMap();
  let documentTitleOriginal = null;

  function t(key, params) {
    let text = locale.ui[key];
    if (text === undefined) text = fallbackUi[key];
    if (text === undefined) text = key;
    if (params) {
      for (const [name, value] of Object.entries(params)) {
        text = text.split(`{${name}}`).join(String(value));
      }
    }
    return text;
  }

  async function fetchLocale(lang) {
    const response = await fetch(`/static/locales/${lang}.json`, { cache: "no-store" });
    if (!response.ok) throw new Error(t("error.locale_missing", { lang }));
    return response.json();
  }

  function savedLang() {
    try {
      const value = localStorage.getItem(LANG_STORAGE_KEY);
      return value === "zh" || value === "en" ? value : "";
    } catch {
      return "";
    }
  }

  function applyStaticText() {
    const table = locale.static || {};
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const parent = node.parentElement;
        if (!parent) return NodeFilter.FILTER_REJECT;
        if (parent.tagName === "SCRIPT" || parent.tagName === "STYLE") return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      let original = textOriginals.get(node);
      if (original === undefined) {
        original = node.nodeValue;
        textOriginals.set(node, original);
      }
      const translated = table[(original || "").trim()];
      if (translated === undefined) {
        if (node.nodeValue !== original) node.nodeValue = original;
        continue;
      }
      const lead = (original.match(/^\s*/) || [""])[0];
      const trail = (original.match(/\s*$/) || [""])[0];
      const next = `${lead}${translated}${trail}`;
      if (node.nodeValue !== next) node.nodeValue = next;
    }
    for (const attr of ["placeholder", "aria-label", "title", "alt"]) {
      document.querySelectorAll(`[${attr}]`).forEach((element) => {
        let stored = attrOriginals.get(element);
        if (!stored) {
          stored = {};
          attrOriginals.set(element, stored);
        }
        if (stored[attr] === undefined) stored[attr] = element.getAttribute(attr);
        const original = stored[attr];
        if (original === null || original === undefined) return;
        const translated = table[String(original).trim()];
        element.setAttribute(attr, translated === undefined ? original : translated);
      });
    }
    document.querySelectorAll("[data-i18n]").forEach((element) => {
      setText(element, t(element.dataset.i18n));
    });
    if (documentTitleOriginal === null) documentTitleOriginal = document.title;
    const translatedTitle = table[documentTitleOriginal.trim()];
    document.title = translatedTitle === undefined ? documentTitleOriginal : translatedTitle;
  }

  function applyLocaleLabels() {
    STAGE_LABELS = {
      draft: t("stage.draft"),
      evidence_ready: t("stage.evidence_ready"),
      outline_ready: t("stage.outline_ready"),
      deck_ready: t("stage.deck_ready"),
      rendered: t("stage.rendered"),
      reviewed: t("stage.reviewed"),
    };
    STAGE_NOTES = {
      draft: t("stage_note.draft"),
      evidence_ready: t("stage_note.evidence_ready"),
      outline_ready: t("stage_note.outline_ready"),
      deck_ready: t("stage_note.deck_ready"),
      rendered: t("stage_note.rendered"),
      reviewed: t("stage_note.reviewed"),
    };
    JOB_TITLES = {
      outline: t("job.outline"),
      outline_language: t("job.outline_language"),
      generate: t("job.generate"),
      edit_slide: t("job.edit_slide"),
      regenerate_slide: t("job.regenerate_slide"),
      restore_slide: t("job.restore_slide"),
      vision_qa: t("job.vision_qa"),
      rerender: t("job.rerender"),
    };
    JOB_STATUS_LABELS = {
      queued: t("job_status.queued"),
      running: t("job_status.running"),
      completed: t("job_status.completed"),
      failed: t("job_status.failed"),
      cancelled: t("job_status.cancelled"),
    };
    JOB_STEPS = {
      outline_language: [["outline", t("step.outline")]],
      outline: [
        ["extract", t("step.extract")],
        ["transcribe", t("step.transcribe")],
        ["outline", t("step.outline")],
      ],
      generate: [
        ["write", t("step.write")],
        ["examine", t("step.examine")],
        ["render", t("step.render")],
        ["qa", t("step.qa")],
        ["revise", t("step.revise")],
        ["preview", t("step.preview")],
      ],
      edit_slide: [
        ["examine", t("step.examine")],
        ["render", t("step.render")],
        ["qa", t("step.qa")],
        ["preview", t("step.preview")],
      ],
      regenerate_slide: [
        ["revise", t("step.revise")],
        ["examine", t("step.examine")],
        ["render", t("step.render")],
        ["qa", t("step.qa")],
        ["preview", t("step.preview")],
      ],
      restore_slide: [
        ["examine", t("step.examine")],
        ["render", t("step.render")],
        ["qa", t("step.qa")],
        ["preview", t("step.preview")],
      ],
      vision_qa: [
        ["vision_qa", t("step.vision_qa")],
        ["qa", t("step.vision_merge")],
      ],
      rerender: [
        ["render", t("step.render")],
        ["qa", t("step.qa")],
        ["preview", t("step.preview")],
      ],
    };
    LAYOUT_LABELS = {
      title: t("layout.title"),
      bullets: t("layout.bullets"),
      two_column: t("layout.two_column"),
      figure: t("layout.figure"),
      table: t("layout.table"),
      timeline: t("layout.timeline"),
      summary: t("layout.summary"),
    };
    KIND_LABELS = {
      background: t("kind.background"),
      problem: t("kind.problem"),
      method: t("kind.method"),
      result: t("kind.result"),
      figure: t("kind.figure"),
      table: t("kind.table"),
      limitation: t("kind.limitation"),
      contribution: t("kind.contribution"),
      other: t("kind.other"),
    };
    DIFFICULTY_LABELS = {
      easy: t("difficulty.easy"),
      medium: t("difficulty.medium"),
      hard: t("difficulty.hard"),
    };
    SEVERITY_LABELS = {
      error: t("severity.error"),
      warning: t("severity.warning"),
      info: t("severity.info"),
    };
    PACING_TONES = {
      over: t("pacing.over"),
      tight: t("pacing.tight"),
      sparse: t("pacing.sparse"),
      ok: t("pacing.ok"),
    };
    AUDIT_KIND_LABELS = {
      project_created: t("audit.kind.project_created"),
      outline_generated: t("audit.kind.outline_generated"),
      outline_approved: t("audit.kind.outline_approved"),
      deck_generated: t("audit.kind.deck_generated"),
      render: t("audit.kind.render"),
      qa: t("audit.kind.qa"),
      revision: t("audit.kind.revision"),
      slide_edited: t("audit.kind.slide_edited"),
      export_approved: t("audit.kind.export_approved"),
      pdf_exported: t("audit.kind.pdf_exported"),
      comment: t("audit.kind.comment"),
      comment_resolved: t("audit.kind.comment_resolved"),
    };
    AUDIT_SOURCE_LABELS = {
      snapshot: t("audit.source.snapshot"),
      history: t("audit.source.history"),
      live: t("audit.source.live"),
      screenshots: t("audit.source.screenshots"),
    };
    DIFF_FIELD_LABELS = {
      title: t("audit.field.title"),
      key_message: t("audit.field.key_message"),
      bullets: t("audit.field.bullets"),
      evidence_ids: t("audit.field.evidence_ids"),
      layout: t("audit.field.layout"),
      speaker_notes: t("audit.field.speaker_notes"),
      passed: t("audit.field.passed"),
      blocking: t("audit.field.blocking"),
      issues: t("audit.field.issues"),
      outline: t("audit.field.outline"),
      export: t("audit.field.export"),
      stage: t("audit.field.stage"),
    };
  }

  async function setLang(lang, { persist = true } = {}) {
    const next = lang === "en" ? "en" : "zh";
    if (!Object.keys(fallbackUi).length) {
      try {
        fallbackUi = (await fetchLocale("zh")).ui || {};
      } catch {
        fallbackUi = {};
      }
    }
    try {
      locale = next === "zh" ? { ui: {}, static: {} } : await fetchLocale(next);
    } catch {
      locale = { ui: {}, static: {} };
    }
    state.lang = next;
    document.documentElement.lang = next === "en" ? "en" : "zh-CN";
    if (persist) {
      try {
        localStorage.setItem(LANG_STORAGE_KEY, next);
      } catch {
        /* 忽略存储失败 */
      }
    }
    setText(langButton, t(next === "en" ? "lang.toggle" : "lang.current"));
    langButton.setAttribute("aria-label", next === "en" ? t("lang.switch_to_zh") : t("lang.switch_to_en"));
    langButton.lang = next === "en" ? "zh-CN" : "en";
    applyLocaleLabels();
    applyStaticText();
    setSourceCollapsed(sourcePanel.dataset.collapsed === "true");
    state.galleryKey = "";
    state.outlineKey = "";
    state.qaKey = "";
    state.overviewKey = "";
    state.pacingKey = "";
    state.outlineLanguageKey = "";
    state.recentKey = "";
    state.rehearsalKey = "";
    state.auditKey = "";
    state.auditStructureReady = false;
    state.comments = null;
    state.commentsSlideId = "";
    state.commentsProject = "";
    state.templateLibraryKey = "";
    render(state.data || { stage: "draft" });
  }

  function preferredLang(data) {
    const saved = savedLang();
    if (saved) return saved;
    const projectLang = data && data.output_language;
    if (projectLang === "en" || projectLang === "zh") return projectLang;
    const browser = (navigator.language || "").toLowerCase();
    return browser.startsWith("zh") ? "zh" : "en";
  }

  /** 只在内容变化时写入文本节点，避免轮询时重复触发 DOM 更新与读屏播报。 */
  function setText(element, text) {
    const value = String(text ?? "");
    if (element.textContent !== value) element.textContent = value;
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  const RAW = Symbol("raw");
  const HTML_MARK = Symbol("html");

  function raw(markup) {
    return { [RAW]: String(markup) };
  }

  function join(parts) {
    return raw(parts.join(""));
  }

  function interpolate(value) {
    if (value === null || value === undefined || value === false) return "";
    if (Array.isArray(value)) return value.map(interpolate).join("");
    if (typeof value === "object") {
      if (RAW in value) return value[RAW];
      // html`` 的结果已经转义过，嵌套使用时不重复转义。
      if (HTML_MARK in value) return value.valueOf();
    }
    return escapeHtml(String(value));
  }

  /** 自动转义的 HTML 模板：插值默认转义；raw() 与嵌套的 html`` 结果按原样拼接。 */
  function html(strings, ...values) {
    let out = "";
    for (let index = 0; index < strings.length; index += 1) {
      out += strings[index];
      if (index < values.length) out += interpolate(values[index]);
    }
    const marked = new String(out);
    marked[HTML_MARK] = true;
    return marked;
  }

  function jobActive(job) {
    return Boolean(job && (job.status === "queued" || job.status === "running"));
  }

  function pad2(value) {
    return String(value).padStart(2, "0");
  }

  function formatDuration(seconds) {
    const total = Number(seconds) || 0;
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    if (!minutes) return t("duration.seconds", { count: rest });
    return rest
      ? t("duration.minutes_seconds", { minutes, seconds: rest })
      : t("duration.minutes", { count: minutes });
  }

  async function readError(response) {
    try {
      const data = await response.json();
      const detail = data && data.detail;
      if (typeof detail === "string") return detail;
      if (Array.isArray(detail)) {
        return detail.map((item) => item.msg || JSON.stringify(item)).join(t("list.separator"));
      }
      if (detail) return JSON.stringify(detail);
      return t("error.request_failed", { status: response.status });
    } catch {
      return t("error.request_failed", { status: response.status });
    }
  }

  /* ------------------------------------------------------------------ 元素 */

  const projectTitle = $("projectTitle");
  const projectChip = $("projectChip");
  const stageTag = $("stageTag");
  const noticeBar = $("noticeBar");
  const refreshButton = $("refreshButton");
  const langButton = $("langButton");
  const logoutButton = $("logoutButton");
  const loginOverlay = $("loginOverlay");
  const loginForm = $("loginForm");
  const loginUser = $("loginUser");
  const loginPass = $("loginPass");
  const loginError = $("loginError");
  const loginButton = $("loginButton");
  const newProjectButton = $("newProjectButton");
  const stageRail = $("stageRail");
  const viewSwitch = $("viewSwitch");

  const sourcePanel = $("sourcePanel");
  const sourceToggle = $("sourceToggle");
  const sourceLead = $("sourceLead");
  const projectForm = $("projectForm");
  const fileInput = $("paperInput");
  const dropzone = $("dropzone");
  const fileLabel = $("fileLabel");
  const fileHint = $("fileHint");
  const paperError = $("paperError");
  const startButton = $("startButton");
  const optionHint = $("optionHint");
  const recentPanel = $("recentPanel");
  const recentCount = $("recentCount");
  const recentList = $("recentList");
  const templateLibrary = $("templateLibrary");
  const templateCount = $("templateCount");
  const templateInput = $("templateInput");
  const templateUploadButton = $("templateUploadButton");
  const templateUploadStatus = $("templateUploadStatus");
  const templateError = $("templateError");
  const templateProjectStatus = $("templateProjectStatus");
  const clearTemplateButton = $("clearTemplateButton");
  const templateEmpty = $("templateEmpty");
  const templateList = $("templateList");
  const templateSelect = $("templateSelect");
  const tableOcr = $("tableOcr");
  const generateImages = $("generateImages");
  const offlineBox = $("offline");
  const writerMode = $("writerMode");

  const canvasHeading = $("canvasHeading");
  const canvasSub = $("canvasSub");
  const tabList = $("tabList");
  const tabButtons = { outline: $("tabOutline"), deck: $("tabDeck"), slide: $("tabSlide"), audit: $("tabAudit") };
  const tabPanels = { outline: $("panelOutline"), deck: $("panelDeck"), slide: $("slideReview"), audit: $("panelAudit") };

  const loadingState = $("loadingState");
  const emptyState = $("emptyState");
  const errorPanel = $("errorPanel");
  const globalError = $("globalError");
  const retryButton = $("retryButton");

  const outlineList = $("outlineList");
  const outlineTotal = $("outlineTotal");
  const outlineGate = $("outlineGate");
  const approveOutlineButton = $("approveOutlineButton");
  const outlineLanguageForm = $("outlineLanguageForm");
  const outlineLanguage = $("outlineLanguage");
  const changeOutlineLanguage = $("changeOutlineLanguage");
  const outlineLanguageHelp = $("outlineLanguageHelp");
  const outlineLanguageModel = $("outlineLanguageModel");
  const outlineLanguageModelOption = $("outlineLanguageModelOption");
  const generateButton = $("generateButton");
  const outlineActionNote = $("outlineActionNote");

  const exportGate = $("exportGate");
  const deckNote = $("deckNote");
  const claimAuditButton = $("claimAuditButton");
  const approveExportButton = $("approveExportButton");
  const retryRenderButton = $("retryRenderButton");
  const downloadButton = $("downloadButton");
  const handoutLink = $("handoutLink");
  const visionQaButton = $("visionQaButton");
  const compareButton = $("compareButton");
  const compareDialog = $("compareDialog");
  const compareRunSelect = $("compareRunSelect");
  const comparePrev = $("comparePrev");
  const compareNext = $("compareNext");
  const compareCount = $("compareCount");
  const compareClose = $("compareClose");
  const compareOldImage = $("compareOldImage");
  const compareOldMeta = $("compareOldMeta");
  const compareCurrentImage = $("compareCurrentImage");
  const compareCurrentMeta = $("compareCurrentMeta");
  const exportPdfButton = $("exportPdfButton");
  const pdfLink = $("pdfLink");
  const panelAudit = $("panelAudit");
  const previewLink = $("previewLink");
  const deliveryNote = $("deliveryNote");
  const contactSheet = $("contactSheet");
  const contactSheetLink = $("contactSheetLink");
  const contactSheetImage = $("contactSheetImage");
  const pacingPanel = $("pacingPanel");
  const pacingSummary = $("pacingSummary");
  const pacingList = $("pacingList");
  const rehearsalSummaryPanel = $("rehearsalSummaryPanel");
  const rehearsalSummaryCount = $("rehearsalSummaryCount");
  const rehearsalMeter = $("rehearsalMeter");
  const rehearsalSummaryList = $("rehearsalSummaryList");
  const galleryCount = $("galleryCount");
  const screenshotGallery = $("screenshotGallery");

  const slidePicker = $("slidePicker");
  const slidePrevButton = $("slidePrevButton");
  const slideNextButton = $("slideNextButton");
  const slideReviewStatus = $("slideReviewStatus");
  const slideReviewContent = $("slideReviewContent");

  const jobCard = $("jobCard");
  const jobTitle = $("jobTitle");
  const jobStatus = $("jobStatus");
  const jobProgress = $("jobProgress");
  const jobBar = $("jobBar");
  const jobSteps = $("jobSteps");
  const jobMessage = $("jobMessage");
  const jobError = $("jobError");
  const cancelJobButton = $("cancelJobButton");

  const overviewPanel = $("overviewPanel");
  const inspectorMetrics = $("inspectorMetrics");
  const gateSummary = $("gateSummary");
  const qaPanel = $("qaPanel");
  const qaCount = $("qaCount");
  const qaBox = $("qaBox");
  const evidencePanel = $("evidencePanel");
  const evidenceCount = $("evidenceCount");
  const evidenceBox = $("evidenceBox");
  const questionPanel = $("questionPanel");
  const questionCount = $("questionCount");
  const questionBox = $("questionBox");
  const historyPanel = $("historyPanel");
  const historyBox = $("historyBox");
  const inspectorEmpty = $("inspectorEmpty");

  const lightbox = $("lightbox");
  const lightboxImage = $("lightboxImage");
  const lightboxCaption = $("lightboxCaption");
  const lightboxClose = $("lightboxClose");
  const lightboxPrev = $("lightboxPrev");
  const lightboxNext = $("lightboxNext");

  const presenterButton = $("presenterButton");
  const presenterDialog = $("presenterDialog");
  const presenterCount = $("presenterCount");
  const presenterTitle = $("presenterTitle");
  const presenterElapsed = $("presenterElapsed");
  const presenterToggle = $("presenterToggle");
  const presenterReset = $("presenterReset");
  const presenterClose = $("presenterClose");
  const presenterImage = $("presenterImage");
  const presenterMissing = $("presenterMissing");
  const presenterNotes = $("presenterNotes");
  const presenterSuggest = $("presenterSuggest");
  const presenterNextHint = $("presenterNextHint");
  const presenterPrev = $("presenterPrev");
  const presenterNextButton = $("presenterNextButton");

  /* ------------------------------------------------------------------ 小部件 */

  function setSourceCollapsed(collapsed) {
    sourcePanel.dataset.collapsed = String(collapsed);
    sourceToggle.setAttribute("aria-expanded", String(!collapsed));
    sourceToggle.textContent = collapsed ? t("expand") : t("collapse");
    if (!collapsed) loadRecent();
  }

  /* ------------------------------------------------------------------ 最近项目 */

  function relativeTime(iso) {
    const time = Date.parse(iso || "");
    if (Number.isNaN(time)) return "";
    const seconds = Math.max(0, (Date.now() - time) / 1000);
    if (seconds < 60) return t("recent.just_now");
    if (seconds < 3600) return t("recent.minutes", { count: Math.floor(seconds / 60) });
    if (seconds < 86400) return t("recent.hours", { count: Math.floor(seconds / 3600) });
    if (seconds < 86400 * 7) return t("recent.days", { count: Math.floor(seconds / 86400) });
    return new Date(time).toLocaleDateString(state.lang === "en" ? "en" : "zh-CN");
  }

  function renderRecent(data) {
    const projects = data.projects || [];
    recentPanel.hidden = !projects.length;
    setText(recentCount, projects.length ? t("recent.count", { count: projects.length }) : "");
    const key = JSON.stringify([
      state.projectId,
      ...projects.map((project) => [project.project_id, project.updated_at, project.running, project.stage]),
    ]);
    if (key === state.recentKey) return;
    state.recentKey = key;
    recentList.innerHTML = projects
      .map((project) => {
        const title = project.title || project.error || project.project_id;
        const meta = [
          STAGE_LABELS[project.stage] || project.stage,
          project.slide_count ? t("recent.pages", { count: project.slide_count }) : "",
          relativeTime(project.updated_at),
          project.running ? t("recent.running") : "",
        ]
          .filter(Boolean)
          .join(" · ");
        return html`
          <li class="recent-item${project.project_id === state.projectId ? " is-current" : ""}">
            <button class="recent-open" type="button" data-open-project="${project.project_id}">
              <span class="recent-title">${title}</span>
              <span class="recent-meta">${meta}</span>
            </button>
            <button
              class="recent-delete"
              type="button"
              data-delete-project="${project.project_id}"
              data-project-title="${title}"
              aria-label="${t("recent.delete_aria", { title })}"
            >${t("recent.delete")}</button>
          </li>
        `;
      })
      .join("");
  }

  async function loadRecent() {
    try {
      const response = await fetch("/api/projects", { cache: "no-store" });
      if (!response.ok) return;
      renderRecent(await response.json());
    } catch {
      /* 列表拿不到不影响主流程 */
    }
  }

  async function deleteRecent(button) {
    const projectId = button.dataset.deleteProject;
    const title = button.dataset.projectTitle || projectId;
    if (!window.confirm(t("recent.confirm", { title }))) return;
    button.disabled = true;
    try {
      const response = await fetch(`/api/projects/${projectId}`, { method: "DELETE" });
      if (!response.ok) throw new Error(await readError(response));
      state.recentKey = "";
      if (projectId === state.projectId) resetProject();
      await loadRecent();
      showNotice(t("recent.deleted"));
    } catch (error) {
      button.disabled = false;
      showNotice(error.message || t("recent.delete_failed"));
    }
  }

  function openRecent(button) {
    const projectId = button.dataset.openProject;
    if (!PROJECT_PATTERN.test(projectId || "")) return;
    window.location.assign(`${window.location.pathname}?project=${projectId}`);
  }

  /* ------------------------------------------------------------------ PPTX 模板库 */

  function showTemplateError(message) {
    const text = String(message || "");
    templateError.textContent = text;
    templateError.hidden = !text;
  }

  function templateNumber(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "0";
    return String(Number(number.toFixed(2)));
  }

  function renderTemplateProjectStatus() {
    const info = state.data && state.data.template ? state.data.template : null;
    const active = Boolean(state.projectId && info && info.template_id);
    templateProjectStatus.hidden = !active;
    clearTemplateButton.hidden = !active;
    clearTemplateButton.disabled = state.busy || state.templateBusy;
    if (!active) {
      setText(templateProjectStatus, "");
      templateProjectStatus.dataset.tone = "";
      return;
    }
    const name = info.name || info.template_id;
    setText(
      templateProjectStatus,
      info.missing ? t("template.missing", { name }) : t("template.current", { name }),
    );
    templateProjectStatus.dataset.tone = info.missing ? "error" : "";
  }

  function renderTemplateSelect() {
    const options = [html`<option value="">${t("template.none")}</option>`];
    state.templates.forEach((item) => {
      options.push(html`<option value="${item.template_id}">${item.name}</option>`);
    });
    templateSelect.innerHTML = interpolate(join(options));
    const current = state.templateSelect || "";
    templateSelect.value = state.templates.some((item) => item.template_id === current) ? current : "";
    state.templateSelect = templateSelect.value;
  }

  function renderTemplateLibrary() {
    const projectInfo = (state.data && state.data.template) || null;
    const key = JSON.stringify([
      state.lang,
      state.projectId,
      projectInfo,
      state.busy,
      state.templateBusy,
      state.templates.map((item) => [item.template_id, item.name, item.slide_count]),
    ]);
    if (key === state.templateLibraryKey) return;
    state.templateLibraryKey = key;
    setText(templateCount, t("template.count", { count: state.templates.length }));
    templateEmpty.hidden = state.templates.length > 0;
    templateUploadButton.disabled = state.templateBusy;
    renderTemplateProjectStatus();
    renderTemplateSelect();
    const activeId = projectInfo && projectInfo.template_id ? projectInfo.template_id : "";
    templateList.innerHTML = state.templates.map((item) => {
      const layouts = Array.isArray(item.layouts) ? item.layouts : [];
      const layoutNames = layouts.length
        ? layouts.slice(0, 4).join(t("list.comma")) + (layouts.length > 4 ? "…" : "")
        : t("template.layouts_none");
      const tokens = Array.isArray(item.tokens) ? item.tokens : [];
      const placeholderCount = Number(item.placeholder_count) || 0;
      const meta = t("template.meta", {
        count: Number(item.slide_count) || 0,
        width: templateNumber(item.width_inches),
        height: templateNumber(item.height_inches),
      });
      const markers = [];
      if (tokens.length) {
        markers.push(t("template.tokens", {
          names: tokens.map((name) => `{{${name}}}`).join(t("list.comma")),
        }));
      }
      if (placeholderCount) markers.push(t("template.placeholders", { count: placeholderCount }));
      const isActive = Boolean(activeId && item.template_id === activeId);
      return String(html`
        <li class="template-item${isActive ? " is-active" : ""}" data-template-id="${item.template_id}">
          <div class="template-info">
            <strong class="template-name">${item.name}</strong>
            <span class="template-meta">${meta}</span>
            <span class="template-meta">${t("template.layouts", { names: layoutNames })}</span>
            <span class="template-meta">${markers.length ? markers.join(" · ") : t("template.no_markers")}</span>
          </div>
          <div class="template-actions">
            ${isActive
              ? html`<span class="template-active">${t("template.in_use")}</span>`
              : state.projectId
                ? html`<button class="btn btn-quiet template-use" type="button" data-use-template="${item.template_id}">${t("template.use_project")}</button>`
                : ""}
            <button class="btn btn-quiet recent-delete" type="button" data-delete-template="${item.template_id}"
                    aria-label="${t("template.delete_aria", { name: item.name })}">${t("template.delete")}</button>
          </div>
        </li>
      `);
    }).join("");
    templateList.querySelectorAll("button").forEach((button) => {
      button.disabled = state.busy || state.templateBusy;
    });
  }

  async function loadTemplates() {
    try {
      const response = await fetch("/api/templates", { cache: "no-store" });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      state.templates = Array.isArray(data.templates) ? data.templates : [];
      showTemplateError("");
    } catch (error) {
      state.templates = [];
      showTemplateError(t("template.load_failed", { error: error.message || t("error.failed") }));
    }
    state.templateLibraryKey = "";
    renderTemplateLibrary();
  }

  async function uploadTemplate() {
    if (state.templateBusy) return;
    const file = templateInput.files?.[0];
    if (!file) return;
    showTemplateError("");
    let problem = "";
    if (!/\.pptx$/i.test(file.name)) problem = t("template.error_extension");
    else if (!file.size) problem = t("template.error_empty");
    else if (file.size > MAX_TEMPLATE_BYTES) problem = t("template.error_too_large");
    if (problem) {
      showTemplateError(problem);
      templateInput.value = "";
      return;
    }
    state.templateBusy = true;
    state.templateLibraryKey = "";
    setText(templateUploadStatus, t("template.uploading"));
    templateUploadButton.disabled = true;
    renderTemplateLibrary();
    try {
      const body = new FormData();
      body.append("template", file);
      const response = await fetch("/api/templates", { method: "POST", body });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      const uploaded = data.template || {};
      await loadTemplates();
      if (uploaded.template_id) {
        state.templateSelect = uploaded.template_id;
        renderTemplateSelect();
        showNotice(t("template.uploaded", { name: uploaded.name || uploaded.filename || "" }));
      }
    } catch (error) {
      showTemplateError(error.message || t("error.failed"));
    } finally {
      state.templateBusy = false;
      templateInput.value = "";
      setText(templateUploadStatus, "");
      state.templateLibraryKey = "";
      renderTemplateLibrary();
    }
  }

  async function deleteTemplate(button) {
    const templateId = button.dataset.deleteTemplate;
    if (!templateId || state.templateBusy) return;
    const item = state.templates.find((entry) => entry.template_id === templateId);
    const name = (item && item.name) || templateId;
    if (!window.confirm(t("template.delete_confirm", { name }))) return;
    showTemplateError("");
    button.disabled = true;
    try {
      const response = await fetch(`/api/templates/${templateId}`, { method: "DELETE" });
      if (!response.ok) throw new Error(await readError(response));
      if (state.templateSelect === templateId) state.templateSelect = "";
      await loadTemplates();
      showNotice(t("template.deleted"));
    } catch (error) {
      showTemplateError(error.message || t("template.delete_failed"));
      state.templateLibraryKey = "";
      renderTemplateLibrary();
    }
  }

  async function applyProjectTemplate(templateId) {
    if (!state.projectId || state.busy || state.templateBusy) return;
    const hasRender = Boolean(state.data && state.data.has_pptx);
    if (hasRender && !window.confirm(t("template.apply_confirm"))) return;
    showTemplateError("");
    state.templateBusy = true;
    state.templateLibraryKey = "";
    renderTemplateLibrary();
    try {
      const response = await fetch(`/api/projects/${state.projectId}/template`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ template_id: templateId || null }),
      });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      const info = data.template || {};
      if (info.template_id) {
        const matched = state.templates.find((item) => item.template_id === info.template_id);
        showNotice(t("template.applied", {
          name: (matched && matched.name) || info.name || info.template_id,
        }));
      } else {
        showNotice(t("template.cleared"));
      }
      if (data.job) {
        state.pollingJob = true;
        renderJob(data.job);
      }
      state.templateBusy = false;
      state.templateLibraryKey = "";
      await fetchProject();
      renderTemplateLibrary();
    } catch (error) {
      showTemplateError(error.message || t("template.apply_failed"));
    } finally {
      if (state.templateBusy) {
        state.templateBusy = false;
        state.templateLibraryKey = "";
        renderTemplateLibrary();
      }
    }
  }

  function setView(view) {
    state.view = view;
    document.body.dataset.view = view;
    [...viewSwitch.querySelectorAll("[data-view-btn]")].forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.viewBtn === view));
    });
  }

  function setReviewStatus(text, tone = "") {
    setText(slideReviewStatus, text || "");
    slideReviewStatus.dataset.tone = tone;
  }

  function showNotice(text) {
    setText(noticeBar, text || "");
    noticeBar.hidden = !text;
  }

  function setBusy(busy) {
    state.busy = busy;
    startButton.disabled = busy || Boolean(selectionProblem());
    renderOutlineLanguage(state.data);
    generateButton.disabled = busy;
    approveExportButton.disabled = busy;
    retryRenderButton.disabled = busy;
    refreshButton.disabled = busy || !state.projectId;
    const saveButton = $("saveSlideButton");
    if (saveButton) saveButton.disabled = busy;
    const resetButton = $("resetSlideButton");
    if (resetButton) resetButton.disabled = busy;
    clearTemplateButton.disabled = busy || state.templateBusy;
    state.templateLibraryKey = "";
    renderTemplateLibrary();
  }

  function paperProblem(file) {
    if (!file) return t("upload.need_file");
    if (!/\.(pdf|docx)$/i.test(file.name)) return t("upload.only_pdf_docx");
    if (!file.size) return t("upload.empty");
    if (file.size > MAX_UPLOAD_BYTES) return t("upload.too_large");
    return "";
  }

  function selectionProblem() {
    const files = fileInput.files ? [...fileInput.files] : [];
    if (!files.length) return t("upload.need_file");
    for (const file of files) {
      const problem = paperProblem(file);
      if (problem) return problem;
    }
    return "";
  }

  function updatePaperSelection() {
    const files = fileInput.files ? [...fileInput.files] : [];
    const problem = files.length ? selectionProblem() : "";
    if (files.length === 1) {
      fileLabel.textContent = files[0].name;
      fileHint.textContent = `${(files[0].size / 1024 / 1024).toFixed(2)} ${t("upload.reselect")}`;
    } else if (files.length > 1) {
      fileLabel.textContent = t("upload.multi_selected", { count: files.length });
      const total = files.reduce((sum, file) => sum + file.size, 0) / 1024 / 1024;
      fileHint.textContent = `${total.toFixed(2)} ${t("upload.reselect")}`;
    } else {
      fileLabel.textContent = t("upload.choose");
      fileHint.textContent = t("upload.hint");
    }
    paperError.textContent = problem;
    paperError.hidden = !problem;
    setBusy(state.busy);
  }

  function syncWriterCapabilities() {
    const offlineOn = offlineBox.checked;
    const unified = writerMode.value === "unified";
    let hint = "";
    if (offlineOn) {
      tableOcr.checked = false;
      tableOcr.disabled = true;
      generateImages.checked = false;
      generateImages.disabled = true;
      hint = t("writer.offline_hint");
    } else {
      tableOcr.disabled = false;
      if (unified) {
        generateImages.checked = false;
        generateImages.disabled = true;
        hint = t("writer.unified_no_images");
      } else {
        generateImages.disabled = false;
      }
    }
    optionHint.textContent = hint;
  }

  function beginAction() {
    clearTimeout(state.timer);
    state.projectRequest += 1;
    state.fetchError = "";
    setBusy(true);
  }

  /* ------------------------------------------------------------------ 阶段导轨与顶栏 */

  function renderStageRail(data) {
    const job = data.job;
    const active = jobActive(job);
    const order = ["paper", "outline", "deck", "qa", "delivery"];
    const outline = data.outline || [];
    const reached = {
      paper: true,
      outline: outline.length > 0,
      deck: Boolean(data.has_deck),
      qa: Boolean(data.has_pptx),
      delivery: data.gates?.export === "approved",
    };
    const current = active
      ? job.kind === "outline" || job.kind === "outline_language"
        ? "outline"
        : job.kind === "edit_slide"
          ? "qa"
          : "deck"
      : data.stage === "reviewed"
        ? "delivery"
        : data.has_pptx
          ? "qa"
          : outline.length
            ? "outline"
            : "paper";
    const currentIndex = order.indexOf(current);

    [...stageRail.children].forEach((item, index) => {
      const step = item.dataset.step;
      let itemState = "";
      if (step === current) itemState = current === "delivery" ? "done" : "active";
      else if (reached[step] && index < currentIndex) itemState = "done";
      item.dataset.state = itemState;
      if (step === current) item.setAttribute("aria-current", "step");
      else item.removeAttribute("aria-current");
    });
  }

  function renderTopbar(data) {
    const job = data.job;
    const active = jobActive(job);
    const failed = job?.status === "failed";
    const stage = data.stage || "draft";

    setText(
      projectTitle,
      data.paper_title
        ? data.paper_title
        : state.projectId
          ? active
            ? t("topbar.processing_paper")
            : t("topbar.no_content")
          : t("topbar.no_project"),
    );

    setText(projectChip, state.projectId);
    projectChip.hidden = !state.projectId;

    setText(
      stageTag,
      failed
        ? t("topbar.failed")
        : active
          ? t("topbar.running")
          : STAGE_LABELS[stage] || t("stage.draft"),
    );
    stageTag.dataset.state = failed
      ? "failed"
      : active
        ? "running"
        : stage === "reviewed"
          ? "done"
          : stage === "outline_ready" || stage === "rendered"
            ? "ready"
            : "idle";

    newProjectButton.hidden = !state.projectId;
    refreshButton.disabled = !state.projectId || state.busy;

    setText(canvasHeading, data.paper_title || (state.projectId ? t("topbar.processing") : t("topbar.new_deck")));
    setText(
      canvasSub,
      state.projectId
        ? [data.output_language === "en" ? t("topbar.language_en") : "", STAGE_NOTES[stage] || STAGE_NOTES.draft].filter(Boolean).join(" · ")
        : t("topbar.upload_lead"),
    );
    setText(
      sourceLead,
      state.projectId ? t("source.uploaded") : t("source.ready"),
    );
  }

  /* ------------------------------------------------------------------ 任务卡 */

  function renderJob(job) {
    if (!job) {
      jobCard.hidden = true;
      cancelJobButton.hidden = true;
      jobSteps.replaceChildren();
      return;
    }
    jobCard.hidden = false;
    cancelJobButton.hidden = !(job.status === "queued" || job.status === "running");
    const running = job.status === "queued" || job.status === "running";
    const failed = job.status === "failed";
    const completed = job.status === "completed";
    const steps = JOB_STEPS[job.kind] || [];
    const activeIndex = steps.findIndex(([phase]) => phase === job.phase);
    const progress = completed
      ? 100
      : Math.round(((Math.max(activeIndex, 0) + 1) / (steps.length + 1)) * 100);

    setText(jobTitle, JOB_TITLES[job.kind] || JOB_TITLES.outline);
    setText(jobStatus, JOB_STATUS_LABELS[job.status] || job.status);
    jobStatus.dataset.state = failed ? "failed" : running ? "running" : "done";
    jobBar.style.width = `${progress}%`;
    jobProgress.setAttribute("aria-valuenow", String(progress));
    jobProgress.setAttribute("aria-valuetext", t("job.progress_aria", { status: jobStatus.textContent, progress }));
    setText(jobMessage, job.message || "");
    jobSteps.replaceChildren(
      ...steps.map(([, label], index) => {
        const item = document.createElement("li");
        item.textContent = label;
        item.dataset.state =
          completed || index < activeIndex
            ? "done"
            : index === activeIndex && running
              ? "active"
              : "";
        return item;
      }),
    );
    setText(jobError, job.error || "");
    jobError.hidden = !job.error;
    const metrics = job.metrics;
    $("jobMetrics").hidden = !metrics;
    if (metrics) {
      const number = value => Math.round(value).toLocaleString(state.lang === "en" ? "en" : "zh-CN");
      const rows = [t("job.metrics_queue", {
        queue: number(metrics.queue_wait_ms), elapsed: number(metrics.elapsed_ms),
      })];
      const labels = Object.fromEntries(steps);
      const roles = {
        director: t("role.director"), text: t("role.text"), visual: t("role.visual"),
        table: t("role.table"), writer: t("role.writer"), examiner: t("role.examiner"),
        reviser: t("role.reviser"),
      };
      for (const [phase, ms] of Object.entries(metrics.phase_ms)) {
        rows.push(`${labels[phase] || phase} · ${number(ms)} ms`);
      }
      for (const [role, stat] of Object.entries(metrics.agents)) {
        rows.push(t("job.metrics_role", {
          role: roles[role] || role, calls: stat.calls, elapsed: number(stat.elapsed_ms),
        }));
      }
      for (const stat of metrics.models) {
        const usage = stat.calls_with_usage
          ? t("job.usage", {
              input: stat.input_tokens, output: stat.output_tokens,
              used: stat.calls_with_usage, total: stat.calls,
            })
          : t("job.no_usage");
        const cost = stat.priced_calls
          ? t("job.cost", {
              cost: stat.estimated_cost_usd.toPrecision(3),
              priced: stat.priced_calls, total: stat.calls,
            })
          : "";
        rows.push(t("job.model_line", {
          role: roles[stat.role] || stat.role, model: stat.model, calls: stat.calls,
          elapsed: number(stat.elapsed_ms), usage, cost,
        }));
      }
      $("jobMetricsList").replaceChildren(...rows.map(text => {
        const item = document.createElement("li");
        item.textContent = text;
        return item;
      }));
    }
  }
  /* ------------------------------------------------------------------ 检查器：概览与质检 */

  function renderOverview(data) {
    const hasStage = Boolean(state.projectId && data.stage);
    overviewPanel.hidden = !hasStage;
    if (!hasStage) return;

    const slides = data.slides || [];
    const qa = data.qa;
    const exportApproved = data.gates?.export === "approved";
    const outlineApproved = data.gates?.outline === "approved";
    const blocking = qa ? qa.blocking : null;
    const key = JSON.stringify([
      state.projectId,
      data.stage,
      slides.length,
      data.has_deck,
      data.examiner_count,
      qa ? [qa.passed, qa.blocking] : null,
      data.gates,
    ]);
    if (key === state.overviewKey) return;
    state.overviewKey = key;

    inspectorMetrics.innerHTML = html`
      <div>
        <dt>${t("overview.slides")}</dt>
        <dd>${data.has_deck || slides.length ? slides.length || "—" : "—"}</dd>
      </div>
      <div>
        <dt>${t("overview.questions")}</dt>
        <dd>${data.examiner_count ?? "—"}</dd>
      </div>
      <div data-tone="${qa ? (blocking ? "danger" : "success") : ""}">
        <dt>${t("overview.blocking")}</dt>
        <dd>${blocking === null || blocking === undefined ? "—" : blocking}</dd>
      </div>
      <div data-tone="${exportApproved ? "success" : "warning"}">
        <dt>${t("overview.export")}</dt>
        <dd>${exportApproved ? t("gate.approved") : t("gate.pending")}</dd>
      </div>
    `;

    const gateLabel = (value) => t(value === "approved" ? "gate.approved" : "gate.pending");
    gateSummary.innerHTML = html`
      <li><span>${t("gate.outline")}</span><span class="gate" data-state="${outlineApproved ? "approved" : "pending"}">${gateLabel(data.gates?.outline)}</span></li>
      <li><span>${t("gate.export")}</span><span class="gate" data-state="${exportApproved ? "approved" : "pending"}">${gateLabel(data.gates?.export)}</span></li>
      <li><span>${t("gate.qa")}</span><span class="gate" data-state="${qa ? (qa.passed ? "approved" : "pending") : ""}">${qa ? (qa.passed ? t("gate.passed") : t("gate.failed")) : t("gate.not_run")}</span></li>
    `;
  }

  function renderQA(data) {
    const qa = data.qa;
    const revisions = data.revisions || [];
    qaPanel.hidden = !(qa || revisions.length);
    if (qaPanel.hidden) return;

    const issues = qa?.issues || [];
    setText(qaCount, qa ? t("qa.issues", { count: issues.length }) : "");

    const key = JSON.stringify([state.projectId, qa, revisions]);
    if (key === state.qaKey) return;
    state.qaKey = key;

    const lines = [];
    if (qa && qa.passed) {
      lines.push(html`<div class="qa-line" data-severity="pass"><span>${t("qa.passed")}</span></div>`);
    }
    issues.forEach((issue) => {
      lines.push(html`
        <div class="qa-line" data-severity="${issue.severity}">
          <span class="num">${issue.slide_id || t("qa.global")}</span>
          <span>${issue.message}</span>
        </div>
      `);
    });
    if (revisions.length) {
      revisions.forEach((record) => {
        lines.push(html`
          <div class="qa-line">
            <span class="num">${t("revision.round", { round: record.round })}</span>
            <span>${t("revision.line", {
              slides: record.slide_ids.join(t("list.comma")),
              before: record.before_blocking,
              after: record.after_blocking,
              result: record.passed ? t("revision.passed") : t("revision.failed"),
            })}</span>
          </div>
        `);
      });
    }
    qaBox.innerHTML = lines.length
      ? lines.join("")
      : html`<div class="qa-line"><span>${t("qa.no_verdict")}</span></div>`;
  }

  /* ------------------------------------------------------------------ 画布：大纲 */

  function renderOutlineLanguage(data) {
    const details = data?.outline_language;
    outlineLanguageForm.hidden = !details?.editable;
    approveOutlineButton.disabled = state.busy;
    if (!details?.editable) return;

    const key = `${state.projectId}:${data.outline_version}`;
    if (state.outlineLanguageKey !== key) {
      state.outlineLanguageKey = key;
      outlineLanguage.value = data.output_language;
      outlineLanguageModel.checked = false;
    }
    const selected = outlineLanguage.value;
    const changed = selected !== data.output_language;
    const busy = state.busy || jobActive(data.job);
    const localCount = details.local_evidence[selected] || 0;
    const allowOptIn = changed && details.offline && details.model_configured;
    const useModel = details.model_configured && (!details.offline || (allowOptIn && outlineLanguageModel.checked));
    outlineLanguageModelOption.hidden = !allowOptIn;
    outlineLanguage.disabled = busy;
    outlineLanguageModel.disabled = busy;
    changeOutlineLanguage.disabled = busy || !changed || (!localCount && !useModel);
    approveOutlineButton.disabled = busy || changed;

    const detected = details.detected === "en"
      ? t("outline_language.detected_en")
      : t("outline_language.detected_zh");
    const hint = !changed
      ? t("outline_language.hint_same", { language: detected })
      : useModel
        ? t("outline_language.hint_model")
        : localCount
          ? t("outline_language.hint_local", { count: localCount })
          : details.model_configured
            ? t("outline_language.hint_missing_model")
            : t("outline_language.hint_missing");
    setText(outlineLanguageHelp, hint);
  }

  function renderOutline(data) {
    const outline = data.outline || [];
    if (!outline.length) {
      outlineList.replaceChildren();
      setText(outlineTotal, "");
      approveOutlineButton.hidden = true;
      generateButton.hidden = true;
      setText(outlineActionNote, "");
      return;
    }
    const maxDuration = Math.max(...outline.map((slide) => Number(slide.duration_seconds) || 0), 1);
    const totalSeconds = outline.reduce(
      (sum, slide) => sum + (Number(slide.duration_seconds) || 0),
      0,
    );

    const outlineKey = JSON.stringify([state.projectId, outline]);
    if (outlineKey !== state.outlineKey) {
      state.outlineKey = outlineKey;
      outlineList.innerHTML = outline
        .map((slide, index) => {
          const duration = Number(slide.duration_seconds) || 0;
          const width = Math.max(6, Math.round((duration / maxDuration) * 100));
          return html`
            <li>
              <span class="num">${pad2(index + 1)}</span>
              <div>
                <h3>${slide.title}</h3>
                <p>${slide.key_message}</p>
                <div class="outline-meta">
                  <span class="tag">${LAYOUT_LABELS[slide.layout] || slide.layout}</span>
                  <span class="tag">${t("outline.evidence_count", { count: slide.evidence_count })}</span>
                  <span>${slide.slide_id}</span>
                </div>
              </div>
              <div class="outline-seconds">
                <strong>${duration}</strong>
                <span>${t("duration.seconds_unit")}</span>
              </div>
              <div class="outline-duration" aria-hidden="true"><span style="width:${width}%"></span></div>
            </li>
          `;
        })
        .join("");
    }

    setText(outlineTotal, t("outline.total", {
      pages: outline.length, time: formatDuration(totalSeconds),
    }));

    const approved = data.gates?.outline === "approved";
    setText(outlineGate, approved ? t("outline.approved") : t("outline.pending"));
    outlineGate.dataset.state = approved ? "approved" : "pending";
    approveOutlineButton.hidden = approved;
    generateButton.hidden = !approved;
    const retryRender = data.resume_phase === "rerender";
    const resumeStep = retryRender
      ? t("step.render")
      : JOB_STEPS.generate.find(([phase]) => phase === data.resume_phase)?.[1];
    const canResume = Boolean(resumeStep || data.can_resume_writing);
    setText(
      generateButton,
      retryRender
        ? t("outline.retry_render")
        : canResume
          ? t("outline.continue")
          : data.has_deck
            ? t("outline.regenerate")
            : t("outline.generate"),
    );

    const active = jobActive(data.job);
    setText(
      outlineActionNote,
      active
        ? t("outline.note_active")
        : approved
          ? data.can_resume_writing
            ? t("outline.note_checkpoint")
            : resumeStep
              ? t("outline.note_resume_step", { step: resumeStep })
              : data.has_deck
                ? t("outline.note_overwrite")
                : t("outline.note_ready")
          : t("outline.note_approve"),
    );
  }

  /* ------------------------------------------------------------------ 画布：成稿 */

  function renderRehearsalSummary(summary) {
    rehearsalSummaryPanel.hidden = false;
    const practiced = summary.practiced_slides || 0;
    const total = summary.total_slides || 0;
    const bits = [t("rehearsal.practiced", { practiced, total })];
    if (summary.average_rounds) bits.push(t("rehearsal.average", { rounds: summary.average_rounds }));
    if (summary.unpracticed_slides) bits.push(t("rehearsal.unpracticed", { count: summary.unpracticed_slides }));
    if (summary.stalled_slides) bits.push(t("rehearsal.stalled", { count: summary.stalled_slides }));
    setText(rehearsalSummaryCount, bits.join(" · "));

    const ratio = Math.round((summary.coverage || 0) * 100);
    rehearsalMeter.hidden = !total;
    rehearsalMeter.dataset.ready = summary.ready ? "true" : "false";
    const fill = rehearsalMeter.firstElementChild;
    if (fill) fill.style.width = `${Math.min(100, Math.max(0, ratio))}%`;

    const pending = [...(summary.unpracticed || []), ...(summary.stalled || [])];
    const rows = pending.slice(0, 6).map((item) => html`
      <li class="rehearsal-summary-item">
        <span class="pacing-num">${pad2(item.number)}</span>
        <span class="pacing-title">${item.title}</span>
        <button class="btn btn-quiet" type="button" data-practice-slide="${item.slide_id}">${t("rehearsal.practice")}</button>
      </li>
    `);
    if (summary.improvements && summary.improvements.length) {
      rows.push(html`
        <li class="rehearsal-summary-note">
          <span>${t("rehearsal.improvements", { items: summary.improvements.slice(0, 2).join(t("list.separator")) })}</span>
        </li>
      `);
    }
    if (!rows.length) {
      const hint = pending.length
      ? (summary.unpracticed_slides
          ? t("rehearsal.hint_unpracticed", { count: summary.unpracticed_slides })
          : t("rehearsal.hint_stalled", { count: summary.stalled_slides }))
      : t("rehearsal.done");
    rows.push(html`<li class="rehearsal-summary-note"><span>${hint}</span></li>`);
    }
    rehearsalSummaryList.innerHTML = rows.join("");
  }

  function loadRehearsalSummary(key) {
    state.rehearsalKey = key;
    if (!state.projectId) return;
    fetch(`/api/projects/${state.projectId}/rehearsal-summary`, { cache: "no-store" })
      .then((response) => (response.ok ? response.json() : null))
      .then((summary) => {
        if (!summary || !state.projectId) return;
        renderRehearsalSummary(summary);
      })
      .catch(() => {});
  }

  function practiceSlideFromSummary(button) {
    const slideId = button.dataset.practiceSlide;
    if (!PROJECT_PATTERN.test(state.projectId || "") || !slideId) return;
    selectSlide(slideId, { focusPanel: true });
  }

  function renderPacing(data) {
    const pacing = data.pacing;
    if (!pacing || !pacing.slides || !pacing.slides.length) {
      pacingPanel.hidden = true;
      return;
    }
    pacingPanel.hidden = false;
    const bits = [t("pacing.estimated", { time: clockText(pacing.total_estimated_seconds) })];
    if (pacing.total_planned_seconds) bits.push(t("pacing.planned", { time: clockText(pacing.total_planned_seconds) }));
    if (pacing.target_duration_seconds) bits.push(t("pacing.target", { time: clockText(pacing.target_duration_seconds) }));
    const pressed = (pacing.over_slide_ids || []).length + (pacing.tight_slide_ids || []).length;
    if (pressed) bits.push(t("pacing.pressed", { count: pressed }));
    setText(pacingSummary, bits.join(" · "));

    const key = JSON.stringify(pacing);
    if (key === state.pacingKey) return;
    state.pacingKey = key;
    pacingList.innerHTML = pacing.slides
      .map((slide) => {
        const planned = slide.planned_seconds ? ` / ${clockText(slide.planned_seconds)}` : "";
        return html`
          <li class="pacing-item" data-tone="${slide.tone}">
            <span class="pacing-num">${pad2(slide.number)}</span>
            <span class="pacing-title">${slide.title}</span>
            <span class="pacing-time">${clockText(slide.estimated_seconds)}${planned}</span>
            <span class="pacing-tone">${PACING_TONES[slide.tone] || ""}</span>
          </li>
        `;
      })
      .join("");
  }

  function renderDeck(data) {
    const slides = data.pages || data.slides || [];
    const exportApproved = data.gates?.export === "approved";
    const qa = data.qa;
    const active = jobActive(data.job);

    setText(exportGate, t(exportApproved ? "gate.approved" : "gate.pending"));
    exportGate.dataset.state = exportApproved ? "approved" : "pending";

    const previewCount = slides.filter((slide) => slide.screenshot_url).length;
    setText(
      deckNote,
      slides.length
        ? t("deck.pages", { pages: slides.length, shots: previewCount })
        : data.has_deck
          ? t("deck.no_shots_yet")
          : t("deck.none"),
    );

    const draftInProgress = data.resume_phase && data.resume_phase !== "preview";
    const retryRender = data.resume_phase === "rerender";
    const retryPreview = data.resume_phase === "preview" && data.job?.status === "failed";
    retryRenderButton.hidden = !(retryRender || retryPreview) || active;
    setText(retryRenderButton, retryPreview ? t("deck.retry_preview") : t("outline.retry_render"));
    claimAuditButton.hidden = !data.has_deck || active;
    claimAuditButton.disabled = active || !data.has_deck;
    approveExportButton.hidden = Boolean(draftInProgress) || !(qa && qa.passed && !exportApproved);
    downloadButton.hidden = !data.pptx_url;
    downloadButton.href = data.pptx_url || "#";
    presenterButton.hidden = !(data.has_pptx && slides.some((slide) => slide.screenshot_url));
    handoutLink.hidden = !data.has_deck;
    handoutLink.href = data.has_deck
      ? `/api/projects/${state.projectId}/handout?format=html`
      : "#";
    visionQaButton.hidden = !(data.has_pptx && data.model_configured);
    compareButton.hidden = !data.has_pptx;
    visionQaButton.disabled = active || !data.has_pptx;
    exportPdfButton.hidden = !data.has_pptx;
    exportPdfButton.disabled = active || !data.has_pptx;
    pdfLink.hidden = !data.pdf_url;
    pdfLink.href = data.pdf_url || "#";
    previewLink.hidden = !data.preview_url;
    previewLink.href = data.preview_url || "#";

    setText(
      deliveryNote,
      exportApproved
        ? t("deck.export_approved")
        : retryRender
          ? t("deck.note_rerender")
          : retryPreview
            ? t("deck.note_preview")
            : draftInProgress
              ? t("deck.note_resume")
              : qa && qa.passed
                ? t("deck.qa_passed")
                : qa
                  ? t("deck.qa_blocking", { count: qa.blocking })
                  : t("deck.waiting_qa"),
    );

    renderPacing(data);
    const rehearsalKey = [state.projectId, slides.length, data.job?.finished_at || ""].join(":");
    if (state.rehearsalKey !== rehearsalKey) loadRehearsalSummary(rehearsalKey);

    contactSheet.hidden = !data.preview_url;
    if (data.preview_url) {
      contactSheetLink.href = data.preview_url;
      if (contactSheetImage.dataset.src !== data.preview_url) {
        contactSheetImage.dataset.src = data.preview_url;
        contactSheetImage.src = data.preview_url;
      }
    } else {
      contactSheetImage.removeAttribute("src");
      contactSheetImage.dataset.src = "";
    }

    const gallery = slides.filter((slide) => slide.screenshot_url);
    const galleryKey = JSON.stringify([state.projectId, slides.length, gallery, data.preview_url]);
    if (galleryKey === state.galleryKey) return;
    state.galleryKey = galleryKey;
    closeLightbox();
    state.gallery = gallery;
    setText(
      galleryCount,
      slides.length
        ? t("deck.gallery_ready", { shown: gallery.length, total: slides.length })
        : t("deck.zero_pages"),
    );

    if (!gallery.length) {
      screenshotGallery.innerHTML = html`<p class="gallery-empty">${
        slides.length ? t("deck.gallery_missing") : t("deck.gallery_none")
      }</p>`;
      return;
    }

    screenshotGallery.innerHTML = gallery
      .map((slide, index) => html`
        <figure>
          <button class="gallery-trigger" type="button" data-index="${index}" aria-label="${t("deck.zoom_page", { number: slide.number })}">
            <img src="${slide.screenshot_url}" alt="${t("deck.image_alt", { number: slide.number, title: slide.title })}" loading="lazy">
          </button>
          <figcaption class="gallery-caption">
            <strong>${slide.title}</strong>
            <span class="num">${pad2(slide.number)}</span>
          </figcaption>
          <div class="gallery-actions">
            ${slide.cover ? "" : html`<button type="button" data-review="${slide.slide_id}" data-part="${slide.part || 1}">${t("deck.review_page")}</button>`}
          </div>
        </figure>
      `)
      .join("");
  }

  /* ------------------------------------------------------------------ 画布：单页审阅 */

  function renderSlidePicker(data) {
    const slides = data.slides || [];
    const active = jobActive(data.job);
    const key = JSON.stringify([state.projectId, slides, data.job?.finished_at || ""]);
    let reloaded = false;

    if (key !== state.slideListKey) {
      state.slideListKey = key;
      const previous = state.slideId;
      slidePicker.replaceChildren(
        ...slides.map((slide) => new Option(`${slide.slide_id} · ${slide.title}`, slide.slide_id)),
      );
      state.slideId = slides.some((slide) => slide.slide_id === previous)
        ? previous
        : slides[0]?.slide_id || "";
      if (state.slideId !== previous) state.slidePart = 1;
      slidePicker.value = state.slideId;
      if (state.slideId) {
        loadSlideReview();
        reloaded = true;
      } else {
        clearSlideReview();
      }
    }

    const index = slides.findIndex((slide) => slide.slide_id === state.slideId);
    slidePicker.disabled = active || !slides.length;
    slidePrevButton.disabled = active || index <= 0;
    slideNextButton.disabled = active || index < 0 || index >= slides.length - 1;
    return reloaded;
  }

  function clearSlideReview() {
    state.slideDetail = null;
    state.loadedSlideId = "";
    state.comments = null;
    state.commentsSlideId = "";
    slideReviewContent.replaceChildren();
    setReviewStatus("");
  }

  function selectSlide(slideId, { focusPanel = false, part = 1 } = {}) {
    if (!slideId) return;
    state.slideId = slideId;
    state.slidePart = part;
    if (slidePicker.value !== slideId) slidePicker.value = slideId;
    state.tabTouched = true;
    applyTab("slide");
    setView("canvas");
    loadSlideReview();
    if (focusPanel) tabButtons.slide.focus();
  }

  function stepSlide(delta) {
    const slides = state.data?.slides || [];
    const index = slides.findIndex((slide) => slide.slide_id === state.slideId);
    const next = slides[index + delta];
    if (next) selectSlide(next.slide_id);
  }

  function renderSlideReview(detail) {
    const slide = detail.slide;
    const pages = detail.render_pages || [];
    const page = pages.find((entry) => entry.part === state.slidePart) || pages[0];
    const imageUrl = page ? page.screenshot_url : detail.image_url;
    const pageLabel = page ? t("slide.page", { number: page.number }) : slide.slide_id;
    const bullets = (slide.bullets || []).join("\n");
    const issues = (detail.qa_issues || []).filter((issue) => !issue.page_number || issue.page_number === page?.number);
    const editableCells = detail.table_edit_cells || [];
    const resultLinks = detail.result_links || [];
    const meta = [
      slide.slide_id,
      ...(page && page.parts > 1 ? [t("slide.shard", { page: pageLabel, part: page.part, parts: page.parts })] : []),
      LAYOUT_LABELS[slide.layout] || slide.layout,
      t("slide.evidence_count", { count: (slide.evidence_ids || []).length }),
      t("slide.version", { version: String(detail.version).slice(0, 8) }),
    ].join(" · ");

    slideReviewContent.innerHTML = html`
      <div class="review-media">
        <figure class="review-figure">
          ${
            imageUrl
              ? html`<img src="${imageUrl}" alt="${t("slide.image_alt", { page: pageLabel })}">`
              : html`<p class="review-empty">${t("slide.no_screenshot")}</p>`
          }
          <figcaption>
            <span>${meta}</span>
            ${
              imageUrl
                ? html`<a href="${imageUrl}" target="_blank" rel="noopener">${t("slide.open_full")}</a>`
                : ""
            }
          </figcaption>
        </figure>
        ${resultLinks.length ? html`
          <section class="result-links" aria-label="${t("result.section_aria")}">
            <h3 class="eyebrow">${t("result.section")}</h3>
            <ul>${join(resultLinks.map((link, index) => html`
              <li><button class="result-link" type="button" data-result-link="${index}">
                <span>${link.text}</span><span class="result-link-action">${t("result.locate")}</span>
              </button></li>
            `))}</ul>
          </section>
        ` : ""}
        ${
          issues.length
            ? html`
                <section class="review-qa" aria-label="${t("slide.qa_aria")}">
                  <h3 class="eyebrow">${t("slide.qa_title", { count: issues.length })}</h3>
                  ${join(
                    issues.map((issue) =>
                      html`
                        <div class="qa-line" data-severity="${issue.severity}">
                          <span class="num">${SEVERITY_LABELS[issue.severity] || issue.severity}</span>
                          <span>${issue.message}${issue.suggestion ? t("slide.suggestion", { suggestion: issue.suggestion }) : ""}</span>
                        </div>
                      `,
                    ),
                  )}
                </section>
              `
            : ""
        }
      </div>

      <form class="review-form" id="slideEditForm" novalidate>
        <label class="field">
          <span class="field-label">${t("slide.field_title")}</span>
          <input type="text" name="title" maxlength="160" required value="${slide.title}">
        </label>
        <label class="field">
          <span class="field-label">${t("slide.field_key_message")}</span>
          <textarea name="key_message" rows="3" maxlength="360" required>${slide.key_message}</textarea>
        </label>
        <label class="field">
          <span class="field-label">${t("slide.field_bullets")} <span>${t("slide.field_bullets_hint", { max: MAX_BULLETS })}</span></span>
          <textarea name="bullets" rows="6">${bullets}</textarea>
        </label>
        <label class="field">
          <span class="field-label">${t("slide.field_notes")}</span>
          <textarea name="speaker_notes" rows="5" maxlength="3000">${slide.speaker_notes}</textarea>
        </label>
        ${editableCells.length ? html`
          <section class="table-repair" aria-label="${t("slide.table_repair_aria")}">
            <h3 class="eyebrow">${t("slide.table_repair_title")}</h3>
            <p class="fineprint">${t("slide.table_repair_hint")}</p>
            ${join(editableCells.map((cell) => html`
              <label class="field">
                <span class="field-label">${t("slide.table_cell", { row: cell.row, column: cell.column })}</span>
                <textarea data-table-row="${cell.row}" data-table-column="${cell.column}" rows="3" maxlength="4000">${cell.text}</textarea>
              </label>
            `))}
          </section>
        ` : ""}
        <section class="regenerate" aria-label="${t("slide.regenerate_aria")}">
          <h3 class="eyebrow">${t("slide.regenerate_title")}</h3>
          <p class="fineprint">
            ${t("slide.regenerate_hint")}
          </p>
          <div class="regenerate-row">
            <label class="field field-compact">
              <span class="field-label">${t("slide.regenerate_focus")}</span>
              <select id="regenerateFocus">
                <option value="rewrite">${t("slide.focus_rewrite")}</option>
                <option value="concise">${t("slide.focus_concise")}</option>
                <option value="evidence">${t("slide.focus_evidence")}</option>
                <option value="conclusion">${t("slide.focus_conclusion")}</option>
              </select>
            </label>
            <label class="field field-compact field-grow">
              <span class="field-label">${t("slide.regenerate_instruction")}</span>
              <input type="text" id="regenerateInstruction" maxlength="200" placeholder="${t("slide.regenerate_placeholder")}">
            </label>
            <button class="btn" id="regenerateSlideButton" type="button">${t("slide.regenerate_button")}</button>
          </div>
        </section>
        <div class="review-actions">
          <button class="btn btn-primary" id="saveSlideButton" type="submit">${t("slide.save_button")}</button>
          <button class="btn" id="resetSlideButton" type="button">${t("slide.reset_button")}</button>
          <button class="btn" id="openRehearsal" type="button">${t("slide.rehearsal_button")}</button>
          <span class="fineprint">${t("slide.save_hint")}</span>
        </div>
      </form>

      <section class="comments" id="slideComments" aria-label="${t("comments.aria")}">
        <header class="comments-head">
          <h3 class="eyebrow">${t("comments.title")}</h3>
          <p class="fineprint">${t("comments.hint")}</p>
        </header>
        <p class="fineprint" id="commentsStatus" role="status"></p>
        <ul class="comment-list" id="commentsList"></ul>
        <form class="comment-form" id="commentForm" novalidate>
          <label class="field">
            <span class="field-label">${t("comments.add_label")}</span>
            <textarea id="commentText" rows="2" maxlength="2000" placeholder="${t("comments.placeholder")}" required></textarea>
          </label>
          <button class="btn" id="addCommentButton" type="submit">${t("comments.add_button")}</button>
        </form>
      </section>
    `;

    const form = $("slideEditForm");
    form.addEventListener("submit", submitSlideEdit);
    slideReviewContent.querySelectorAll("[data-result-link]").forEach(button => {
      button.addEventListener("click", () => openResultEvidence(detail, resultLinks[Number(button.dataset.resultLink)]));
    });
    $("openRehearsal").addEventListener("click", () => openRehearsal(detail));
    $("regenerateSlideButton").addEventListener("click", () => submitRegenerate(detail));
    $("resetSlideButton").addEventListener("click", () => {
      renderSlideReview(state.slideDetail);
      setReviewStatus(t("slide.status_reset"));
    });
    const commentForm = $("commentForm");
    if (commentForm) commentForm.addEventListener("submit", submitComment);
    const commentsList = $("commentsList");
    if (commentsList) {
      commentsList.addEventListener("click", handleCommentAction);
      commentsList.addEventListener("submit", handleCommentReply);
    }
    loadComments(slide.slide_id);
    const phase = state.data?.resume_phase;
    setFormDisabled(jobActive(state.data?.job) || Boolean(phase && phase !== "preview"));
    setBusy(state.busy);
  }

  function setFormDisabled(disabled) {
    const form = $("slideEditForm");
    if (!form) return;
    [...form.elements].forEach((element) => {
      element.disabled = disabled;
    });
  }

  async function loadSlideReview() {
    const project = state.projectId;
    const slideId = state.slideId;
    const request = ++state.slideRequest;
    if (!project || !slideId) {
      clearSlideReview();
      updateInspector();
      return;
    }
    setReviewStatus(t("slide.status_loading"));
    try {
      const response = await fetch(`/api/projects/${project}/slides/${slideId}`, {
        cache: "no-store",
      });
      if (!response.ok) throw new Error(await readError(response));
      const detail = await response.json();
      if (request !== state.slideRequest || project !== state.projectId) return;
      state.slideDetail = detail;
      state.loadedSlideId = slideId;
      renderSlideReview(detail);
      renderSlideInspector(detail);
      setReviewStatus(
        detail.previous
          ? t("slide.status_loaded_previous")
          : t("slide.status_loaded"),
      );
    } catch (error) {
      if (request !== state.slideRequest) return;
      clearSlideReview();
      setReviewStatus(error.message, "error");
    }
    updateInspector();
  }

  /* ------------------------------------------------------------------ 单页评论 */

  function commentTime(iso) {
    if (!iso) return "";
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return iso;
    return date.toLocaleString(state.lang === "en" ? "en" : "zh-CN");
  }

  async function loadComments(slideId, { force = false } = {}) {
    const project = state.projectId;
    if (!project || !slideId) return;
    if (
      !force &&
      state.commentsProject === project &&
      state.commentsSlideId === slideId &&
      state.comments
    ) {
      renderComments();
      return;
    }
    const request = ++state.commentsRequest;
    try {
      const response = await fetch(
        `/api/projects/${project}/comments?slide_id=${encodeURIComponent(slideId)}`,
        { cache: "no-store" },
      );
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      if (request !== state.commentsRequest || state.projectId !== project || state.slideId !== slideId) return;
      state.comments = data.comments || [];
      state.commentsSlideId = slideId;
      state.commentsProject = project;
      renderComments();
    } catch (error) {
      if (request !== state.commentsRequest) return;
      const status = $("commentsStatus");
      if (status) setText(status, error.message || t("comments.load_failed"));
    }
  }

  function renderComments() {
    const list = $("commentsList");
    const status = $("commentsStatus");
    if (!list) return;
    const comments = state.comments || [];
    if (status) setText(status, "");
    if (!comments.length) {
      list.innerHTML = html`<li class="comment-empty">${t("comments.empty")}</li>`;
      return;
    }
    list.innerHTML = comments.map((comment) => html`
      <li class="comment-item" data-comment-id="${comment.id}" data-resolved="${comment.resolved ? "true" : "false"}">
        <header class="comment-meta">
          <strong>${comment.author || t("comments.anonymous")}</strong>
          <span class="num">${commentTime(comment.created_at)}</span>
          <span class="comment-state">${comment.resolved ? t("comments.resolved") : t("comments.open")}</span>
        </header>
        <p class="comment-text">${comment.text}</p>
        ${(comment.replies || []).length ? html`
          <ul class="comment-replies">
            ${join((comment.replies || []).map((reply) => html`
              <li>
                <strong>${reply.author || t("comments.anonymous")}</strong>
                <span class="num">${commentTime(reply.created_at)}</span>
                <p>${reply.text}</p>
              </li>
            `))}
          </ul>
        ` : ""}
        <div class="comment-actions">
          <button class="btn btn-quiet" type="button" data-comment-resolve="${comment.id}">
            ${comment.resolved ? t("comments.reopen") : t("comments.resolve")}
          </button>
          <button class="btn btn-quiet" type="button" data-comment-delete="${comment.id}">${t("comments.delete")}</button>
        </div>
        <form class="comment-reply" data-comment-reply-form="${comment.id}">
          <input type="text" maxlength="2000" placeholder="${t("comments.reply_placeholder")}" aria-label="${t("comments.reply_placeholder")}" required>
          <button class="btn btn-quiet" type="submit">${t("comments.reply_button")}</button>
        </form>
      </li>
    `).join("");
  }

  function setCommentsStatus(message) {
    const status = $("commentsStatus");
    if (status) setText(status, message || "");
  }

  async function submitComment(event) {
    event.preventDefault();
    const slideId = state.loadedSlideId;
    const project = state.projectId;
    const input = $("commentText");
    const text = input ? input.value.trim() : "";
    if (!project || !slideId || !text) return;
    try {
      const response = await fetch(`/api/projects/${project}/comments`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slide_id: slideId, text }),
      });
      if (!response.ok) throw new Error(await readError(response));
      if (input) input.value = "";
      await loadComments(slideId, { force: true });
    } catch (error) {
      setCommentsStatus(error.message || t("comments.save_failed"));
    }
  }

  async function handleCommentAction(event) {
    const resolveButton = event.target.closest("[data-comment-resolve]");
    const deleteButton = event.target.closest("[data-comment-delete]");
    const project = state.projectId;
    const slideId = state.loadedSlideId;
    if (!project || !slideId) return;
    try {
      if (resolveButton) {
        const comment = (state.comments || []).find((item) => item.id === resolveButton.dataset.commentResolve);
        if (!comment) return;
        const response = await fetch(`/api/projects/${project}/comments/${comment.id}/resolve`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ resolved: !comment.resolved }),
        });
        if (!response.ok) throw new Error(await readError(response));
        await loadComments(slideId, { force: true });
      } else if (deleteButton) {
        if (!window.confirm(t("comments.confirm_delete"))) return;
        const response = await fetch(
          `/api/projects/${project}/comments/${deleteButton.dataset.commentDelete}`,
          { method: "DELETE" },
        );
        if (!response.ok) throw new Error(await readError(response));
        await loadComments(slideId, { force: true });
      }
    } catch (error) {
      setCommentsStatus(error.message || t("comments.save_failed"));
    }
  }

  async function handleCommentReply(event) {
    const form = event.target.closest("[data-comment-reply-form]");
    if (!form) return;
    event.preventDefault();
    const project = state.projectId;
    const slideId = state.loadedSlideId;
    const input = form.querySelector("input");
    const text = input ? input.value.trim() : "";
    if (!project || !slideId || !text) return;
    try {
      const response = await fetch(`/api/projects/${project}/comments/${form.dataset.commentReplyForm}/replies`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (!response.ok) throw new Error(await readError(response));
      if (input) input.value = "";
      await loadComments(slideId, { force: true });
    } catch (error) {
      setCommentsStatus(error.message || t("comments.save_failed"));
    }
  }

  async function submitSlideEdit(event) {
    event.preventDefault();
    const detail = state.slideDetail;
    const project = state.projectId;
    const slideId = state.loadedSlideId;
    if (!detail || !project || !slideId || slideId !== state.slideId) {
      setReviewStatus(t("slide.status_loading_save"), "error");
      return;
    }

    const form = event.currentTarget;
    const payload = {
      version: detail.version,
      language: "zh",
      title: form.title.value.trim(),
      key_message: form.key_message.value.trim(),
      bullets: form.bullets.value
        .split(/\r?\n/)
        .map((text) => text.trim())
        .filter(Boolean),
      speaker_notes: form.speaker_notes.value.trim(),
    };

    if (!payload.title || !payload.key_message) {
      setReviewStatus(t("slide.error_required"), "error");
      return;
    }
    if (payload.bullets.length > MAX_BULLETS) {
      setReviewStatus(t("slide.error_bullets", { max: MAX_BULLETS, count: payload.bullets.length }), "error");
      return;
    }
    const originalCells = new Map((detail.table_edit_cells || []).map((cell) => [
      `${cell.row},${cell.column}`, cell.text.replace(/\r\n?/g, "\n").replace(/^\n/, ""),
    ]));
    const tableEdits = [...form.querySelectorAll("[data-table-row]")].map((input) => ({
      row: Number(input.dataset.tableRow),
      column: Number(input.dataset.tableColumn),
      text: input.value,
    })).filter((cell) => cell.text !== originalCells.get(`${cell.row},${cell.column}`));
    tableEdits.forEach((cell) => { cell.text = cell.text.trim(); });
    if (tableEdits.some((cell) => !cell.text || cell.text.length > 4000)) {
      setReviewStatus(t("slide.error_table_cell"), "error");
      return;
    }
    if (tableEdits.length) payload.table_cell_edits = tableEdits;

    beginAction();
    setFormDisabled(true);
    try {
      const response = await fetch(`/api/projects/${project}/slides/${slideId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) throw new Error(await readError(response));
      const result = await response.json();
      state.pollingJob = true;
      state.pendingSlideReload = true;
      renderJob(result.job);
      setReviewStatus(t("slide.status_edit_submitted"));
      await fetchProject();
    } catch (error) {
      setReviewStatus(error.message, "error");
      setFormDisabled(false);
      setBusy(false);
      if (/已经改变/.test(error.message)) loadSlideReview();
    }
  }

  async function restoreSlide(detail) {
    if (!window.confirm(t("slide.confirm_restore"))) return;
    beginAction();
    setFormDisabled(true);
    try {
      const response = await fetch(
        `/api/projects/${state.projectId}/slides/${detail.slide.slide_id}/restore`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ version: detail.version }),
        },
      );
      if (!response.ok) throw new Error(await readError(response));
      const result = await response.json();
      state.pollingJob = true;
      state.pendingSlideReload = true;
      renderJob(result.job);
      setReviewStatus(t("slide.status_restore_submitted"));
      await fetchProject();
    } catch (error) {
      setReviewStatus(error.message, "error");
      setFormDisabled(false);
      setBusy(false);
      if (/已经改变/.test(error.message)) loadSlideReview();
    }
  }

  async function submitRegenerate(detail) {
    const project = state.projectId;
    const slideId = state.loadedSlideId;
    if (!detail || !project || !slideId || slideId !== state.slideId) {
      setReviewStatus(t("slide.status_loading_regenerate"), "error");
      return;
    }
    const focus = $("regenerateFocus").value;
    const instruction = ($("regenerateInstruction").value || "").trim();
    beginAction();
    setFormDisabled(true);
    try {
      const response = await fetch(
        `/api/projects/${project}/slides/${slideId}/regenerate`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ version: detail.version, focus, instruction }),
        },
      );
      if (!response.ok) throw new Error(await readError(response));
      const result = await response.json();
      state.pollingJob = true;
      state.pendingSlideReload = true;
      renderJob(result.job);
      setReviewStatus(t("slide.status_regenerate_submitted"));
      await fetchProject();
    } catch (error) {
      setReviewStatus(error.message, "error");
      setFormDisabled(false);
      setBusy(false);
      if (/已经改变/.test(error.message)) loadSlideReview();
    }
  }

  async function runVisionQA() {
    if (!state.projectId) return;
    beginAction();
    visionQaButton.disabled = true;
    showNotice(t("vision.starting"));
    try {
      const response = await fetch(`/api/projects/${state.projectId}/vision-qa`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!response.ok) throw new Error(await readError(response));
      const result = await response.json();
      state.pollingJob = true;
      state.qaKey = "";
      renderJob(result.job);
      await fetchProject();
    } catch (error) {
      showNotice(error.message || t("vision.not_started"));
    } finally {
      state.busy = false;
      setBusy(false);
    }
  }

  /* ------------------------------------------------------------------ PDF 导出 */

  async function exportPdf() {
    if (!state.projectId || state.busy) return;
    const projectId = state.projectId;
    exportPdfButton.disabled = true;
    showNotice(t("pdf.exporting"));
    try {
      const response = await fetch(`/api/projects/${projectId}/export/pdf`, { method: "POST" });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      if (state.projectId !== projectId) return;
      showNotice(t("pdf.exported", { filename: data.filename || "PDF" }));
      await fetchProject();
    } catch (error) {
      if (state.projectId === projectId) showNotice(error.message || t("pdf.export_failed"));
    } finally {
      if (state.projectId === projectId) exportPdfButton.disabled = false;
    }
  }

  /* ------------------------------------------------------------------ 版本并排对比 */

  async function openCompare() {
    const projectId = state.projectId;
    if (!projectId || state.compareLoading) return;
    state.compareLoading = true;
    let data;
    try {
      const response = await fetch(`/api/projects/${projectId}/renders`, { cache: "no-store" });
      if (!response.ok) throw new Error(await readError(response));
      data = await response.json();
    } catch (error) {
      if (state.projectId === projectId) showNotice(error.message || t("compare.failed"));
      return;
    } finally {
      state.compareLoading = false;
    }
    if (state.projectId !== projectId) return;
    const runs = (data.runs || []).filter((run) => run.pages > 0);
    const current = runs.find((run) => run.is_current) || runs[0];
    const others = runs.filter((run) => run !== current);
    if (!others.length) {
      showNotice(t("compare.single"));
      return;
    }
    state.compareRuns = runs;
    state.compareIndex = 0;
    state.compareRunId = others[0].run_id;
    compareRunSelect.replaceChildren(
      ...others.map((run) => new Option(compareOptionLabel(run), run.run_id)),
    );
    compareRunSelect.value = state.compareRunId;
    renderCompare();
    if (!compareDialog.open) {
      if (typeof compareDialog.showModal === "function") compareDialog.showModal();
      else compareDialog.setAttribute("open", "");
    }
    compareClose.focus();
  }

  function compareOptionLabel(run) {
    const when = new Date(run.created_ts * 1000).toLocaleString(state.lang === "en" ? "en" : "zh-CN");
    return `${when} · ${run.pages}${t("compare.pages")}${run.is_current ? ` · ${t("compare.current")}` : ""}`;
  }

  function compareRun(runId) {
    return state.compareRuns.find((run) => run.run_id === runId) || null;
  }

  function comparePages(older, current) {
    if (!older.page_refs || !current.page_refs) {
      return older.screenshots.map((url, index) => ({ older: { url, number: index + 1 } }));
    }
    const pairs = new Map();
    for (const [side, run] of Object.entries({ older, current })) {
      run.page_refs.forEach(({ slide_id, part }, index) => {
        const key = `${slide_id}/${part}`;
        const row = pairs.get(key) || { slideId: slide_id, part };
        row[side] = { url: run.screenshots[index], number: index + 1 };
        pairs.set(key, row);
      });
    }
    return [...pairs.values()].sort((a, b) => a.slideId.localeCompare(b.slideId) || a.part - b.part);
  }

  function renderCompare() {
    const older = compareRun(state.compareRunId);
    const current = state.compareRuns.find((run) => run.is_current) || state.compareRuns[0];
    if (!older || !current) return;
    const pairs = comparePages(older, current);
    const total = pairs.length;
    state.compareIndex = Math.min(Math.max(state.compareIndex, 0), Math.max(0, total - 1));
    setText(compareCount, `${state.compareIndex + 1} / ${total}`);
    comparePrev.disabled = state.compareIndex === 0;
    compareNext.disabled = state.compareIndex >= total - 1;

    const pair = pairs[state.compareIndex] || {};
    const legacy = !older.page_refs || !current.page_refs;
    for (const [page, image, caption, run, label] of [
      [pair.older, compareOldImage, compareOldMeta, older, "older"],
      [pair.current, compareCurrentImage, compareCurrentMeta, current, "newer"],
    ]) {
      image.hidden = !page;
      if (page) {
        image.src = page.url;
        image.alt = t(`compare.${label}_alt`, { page: page.number });
        setText(caption, t(`compare.${label}`, { pages: run.pages }));
      } else {
        image.removeAttribute("src");
        setText(caption, t(legacy ? "compare.legacy" : "compare.missing_page"));
      }
    }
  }

  function stepCompare(delta) {
    state.compareIndex += delta;
    renderCompare();
  }

  /* ------------------------------------------------------------------ 画布：审计与版本 */

  function auditTimeLabel(iso) {
    if (!iso) return t("audit.time_unknown");
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return iso;
    return date.toLocaleString(state.lang === "en" ? "en" : "zh-CN");
  }

  function formatDiffValue(value) {
    if (value === null || value === undefined) return "—";
    if (Array.isArray(value)) return value.length ? value.join("\n") : "—";
    if (typeof value === "boolean") return value ? t("audit.yes") : t("audit.no");
    if (typeof value === "object") return JSON.stringify(value);
    return String(value) || "—";
  }

  function diffStatusLabel(status) {
    const map = {
      changed: t("audit.status.changed"),
      unchanged: t("audit.status.unchanged"),
      added: t("audit.status.added"),
      removed: t("audit.status.removed"),
      unknown: t("audit.status.unknown"),
    };
    return map[status] || status;
  }

  function renderAudit(data) {
    const panel = panelAudit;
    if (!panel) return;
    if (!data || !state.projectId) {
      panel.innerHTML = "";
      state.auditStructureReady = false;
      return;
    }
    if (!state.auditStructureReady) {
      panel.innerHTML = html`
        <header class="panel-head">
          <div>
            <h2 class="panel-title">${t("audit.title")}</h2>
            <p class="panel-note">${t("audit.note")}</p>
          </div>
        </header>
        <section class="audit-section">
          <h3 class="eyebrow">${t("audit.timeline_title")}</h3>
          <ol class="audit-timeline" id="auditTimeline"></ol>
        </section>
        <section class="audit-section">
          <h3 class="eyebrow">${t("audit.diff_title")}</h3>
          <form class="audit-diff-controls" id="diffForm">
            <label class="field field-compact">
              <span class="field-label">${t("audit.from_label")}</span>
              <select id="diffFrom"></select>
            </label>
            <label class="field field-compact">
              <span class="field-label">${t("audit.to_label")}</span>
              <select id="diffTo"></select>
            </label>
            <label class="field field-compact">
              <span class="field-label">${t("audit.slide_label")}</span>
              <select id="diffSlide"></select>
            </label>
            <button class="btn" id="diffRefresh" type="submit">${t("audit.refresh")}</button>
          </form>
          <p class="fineprint" id="auditDiffStatus" role="status"></p>
          <div id="diffResult"></div>
        </section>
      `;
      state.auditStructureReady = true;
      $("diffForm").addEventListener("submit", (event) => {
        event.preventDefault();
        loadDiff();
      });
      $("diffFrom").addEventListener("change", () => {
        state.diffFrom = $("diffFrom").value;
        loadDiff();
      });
      $("diffTo").addEventListener("change", () => {
        state.diffTo = $("diffTo").value;
        loadDiff();
      });
      $("diffSlide").addEventListener("change", () => {
        state.diffSlide = $("diffSlide").value;
        loadDiff();
      });
    }
    const key = JSON.stringify([
      state.projectId,
      data.updated_ts || "",
      data.job?.finished_at || "",
      data.job?.status || "",
    ]);
    if (state.tab === "audit" && state.auditKey !== key && !state.auditLoading) {
      state.auditKey = key;
      loadAudit();
    }
  }

  async function loadAudit() {
    const projectId = state.projectId;
    if (!projectId || state.auditLoading) return;
    state.auditLoading = true;
    const status = $("auditDiffStatus");
    if (status) setText(status, t("audit.loading"));
    try {
      const [timelineResponse, runsResponse] = await Promise.all([
        fetch(`/api/projects/${projectId}/timeline`, { cache: "no-store" }),
        fetch(`/api/projects/${projectId}/renders`, { cache: "no-store" }),
      ]);
      if (!timelineResponse.ok) throw new Error(await readError(timelineResponse));
      if (!runsResponse.ok) throw new Error(await readError(runsResponse));
      const [timelineData, runsData] = await Promise.all([timelineResponse.json(), runsResponse.json()]);
      if (state.projectId !== projectId) return;
      state.timeline = timelineData.events || [];
      state.auditRuns = (runsData.runs || []).filter((run) => run.pages > 0 || run.has_pptx);
      renderTimeline();
      populateDiffControls();
      await loadDiff();
    } catch (error) {
      if (state.projectId !== projectId) return;
      if (status) setText(status, error.message || t("audit.load_failed"));
    } finally {
      state.auditLoading = false;
    }
  }

  function renderTimeline() {
    const list = $("auditTimeline");
    if (!list) return;
    const events = state.timeline || [];
    if (!events.length) {
      list.innerHTML = html`<li class="audit-empty">${t("audit.timeline_empty")}</li>`;
      return;
    }
    list.innerHTML = events.map((event) => html`
      <li class="audit-event" data-kind="${event.kind}">
        <time class="audit-time" datetime="${event.timestamp || ""}">${auditTimeLabel(event.timestamp)}</time>
        <div class="audit-event-body">
          <span class="audit-kind">${AUDIT_KIND_LABELS[event.kind] || event.kind}</span>
          <p class="audit-summary">${event.summary}</p>
          ${event.detail ? html`<p class="fineprint">${event.detail}</p>` : ""}
        </div>
      </li>
    `).join("");
  }

  function runOptionLabel(run) {
    const when = run.created_at
      ? new Date(run.created_at).toLocaleString(state.lang === "en" ? "en" : "zh-CN")
      : run.run_id;
    const parts = [when, `${run.pages}${t("compare.pages")}`];
    if (run.is_current) parts.push(t("compare.current"));
    if (run.has_snapshot) parts.push(t("audit.has_snapshot"));
    return parts.join(" · ");
  }

  function populateDiffControls() {
    const fromSelect = $("diffFrom");
    const toSelect = $("diffTo");
    const slideSelect = $("diffSlide");
    if (!fromSelect || !toSelect || !slideSelect) return;
    const runs = state.auditRuns || [];
    const current = runs.find((run) => run.is_current) || runs[0] || null;
    fromSelect.replaceChildren(
      new Option(t("audit.auto_from"), "__auto__"),
      new Option(t("audit.history_from"), "history"),
      ...runs.map((run) => new Option(runOptionLabel(run), run.run_id)),
    );
    if (![...fromSelect.options].some((option) => option.value === state.diffFrom)) {
      state.diffFrom = "__auto__";
    }
    fromSelect.value = state.diffFrom;
    toSelect.replaceChildren(...runs.map((run) => new Option(runOptionLabel(run), run.run_id)));
    toSelect.disabled = !runs.length;
    if (state.diffTo && runs.some((run) => run.run_id === state.diffTo)) {
      toSelect.value = state.diffTo;
    } else if (current) {
      state.diffTo = current.run_id;
      toSelect.value = current.run_id;
    } else {
      state.diffTo = "";
      toSelect.value = "";
    }
    const slides = state.data?.slides || [];
    slideSelect.replaceChildren(
      new Option(t("audit.slide_all"), ""),
      ...slides.map((slide) => new Option(`${slide.slide_id} · ${slide.title}`, slide.slide_id)),
    );
    if (slides.some((slide) => slide.slide_id === state.diffSlide)) {
      slideSelect.value = state.diffSlide;
    } else {
      state.diffSlide = "";
      slideSelect.value = "";
    }
  }

  async function loadDiff() {
    const projectId = state.projectId;
    if (!projectId) return;
    const result = $("diffResult");
    const status = $("auditDiffStatus");
    if (!result) return;
    const request = ++state.diffRequest;
    const params = new URLSearchParams();
    if (state.diffFrom && state.diffFrom !== "__auto__") params.set("from_run", state.diffFrom);
    if (state.diffTo) params.set("to_run", state.diffTo);
    if (state.diffSlide) params.set("slide_id", state.diffSlide);
    if (status) setText(status, t("audit.diff_loading"));
    try {
      const response = await fetch(`/api/projects/${projectId}/diff?${params.toString()}`, { cache: "no-store" });
      if (!response.ok) throw new Error(await readError(response));
      const diff = await response.json();
      if (request !== state.diffRequest || state.projectId !== projectId) return;
      state.diffData = diff;
      if (status) setText(status, "");
      renderDiff(diff);
    } catch (error) {
      if (request !== state.diffRequest) return;
      if (status) setText(status, error.message || t("audit.diff_failed"));
      result.innerHTML = "";
    }
  }

  function renderDiff(diff) {
    const container = $("diffResult");
    if (!container || !diff) return;
    const parts = [];
    const fromSource = AUDIT_SOURCE_LABELS[diff.from?.source] || diff.from?.source || "";
    const toSource = AUDIT_SOURCE_LABELS[diff.to?.source] || diff.to?.source || "";
    parts.push(html`
      <p class="audit-diff-meta">
        ${t("audit.source_label", { source: fromSource })} → ${t("audit.source_label", { source: toSource })}
      </p>
    `);
    const screenshots = diff.screenshots || {};
    if (screenshots.changed) {
      parts.push(html`
        <p class="fineprint">${t("audit.screenshots_changed", {
          before: screenshots.before?.pages ?? "—",
          after: screenshots.after?.pages ?? "—",
        })}</p>
      `);
      if ((screenshots.changed_slides || []).length) {
        parts.push(html`
          <p class="fineprint">${t("audit.screenshots_changed_slides", {
            slides: screenshots.changed_slides.join(t("list.comma")),
          })}</p>
        `);
      }
    }
    if (!diff.available) {
      parts.push(html`<p class="review-empty">${t("audit.text_unavailable")}</p>`);
    } else {
      const summary = diff.summary || {};
      parts.push(html`
        <p class="audit-diff-summary">${t("audit.summary", {
          changed: summary.changed || 0,
          unchanged: summary.unchanged || 0,
          unknown: summary.unknown || 0,
        })}</p>
      `);
      const qa = diff.qa;
      if (qa && qa.before && qa.after) {
        const beforeState = `${qa.before.passed ? t("audit.qa_passed") : t("audit.qa_failed")} · ${t("audit.qa_blocking", { count: qa.before.blocking || 0 })}`;
        const afterState = `${qa.after.passed ? t("audit.qa_passed") : t("audit.qa_failed")} · ${t("audit.qa_blocking", { count: qa.after.blocking || 0 })}`;
        parts.push(html`
          <section class="diff-block">
            <h4>${t("audit.qa_title")}</h4>
            <p class="fineprint">${t("audit.qa_state", { before: beforeState, after: afterState })}</p>
            ${(qa.added_issues || []).length
              ? join(qa.added_issues.map((issue) => html`
                  <p class="diff-issue">${t("audit.qa_added_issue", { message: issue.message })}</p>
                `))
              : ""}
            ${(qa.removed_issues || []).length
              ? join(qa.removed_issues.map((issue) => html`
                  <p class="diff-issue">${t("audit.qa_removed_issue", { message: issue.message })}</p>
                `))
              : ""}
          </section>
        `);
      }
      const approvals = diff.approvals;
      if (approvals && approvals.changed) {
        parts.push(html`
          <section class="diff-block">
            <h4>${t("audit.approvals_title")}</h4>
            ${join((approvals.changes || []).map((change) => html`
              <p class="diff-change-line">${t("audit.approval_change", {
                field: DIFF_FIELD_LABELS[change.field] || change.field,
                before: formatDiffValue(change.before),
                after: formatDiffValue(change.after),
              })}</p>
            `))}
          </section>
        `);
      }
      const slides = diff.slides || [];
      if (!slides.length) {
        parts.push(html`<p class="review-empty">${t("audit.no_changes")}</p>`);
      } else {
        parts.push(join(slides.map((entry) => html`
          <article class="diff-slide" data-status="${entry.status}">
            <header class="diff-slide-head">
              <strong>${entry.slide_id}</strong>
              <span class="audit-status">${diffStatusLabel(entry.status)}</span>
              <span class="fineprint">${entry.after?.title || entry.before?.title || ""}</span>
            </header>
            ${(entry.changes || []).length
              ? join((entry.changes || []).map((change) => html`
                  <div class="diff-row">
                    <span class="diff-field">${DIFF_FIELD_LABELS[change.field] || change.field}</span>
                    <div class="diff-values">
                      <div class="diff-before">
                        <span class="fineprint">${t("audit.before")}</span>
                        <pre>${formatDiffValue(change.before)}</pre>
                      </div>
                      <div class="diff-after">
                        <span class="fineprint">${t("audit.after")}</span>
                        <pre>${formatDiffValue(change.after)}</pre>
                      </div>
                    </div>
                  </div>
                `))
              : ""}
          </article>
        `)));
      }
    }
    if ((diff.notes || []).length) {
      parts.push(html`
        <div class="audit-notes">
          ${join(diff.notes.map((note) => html`<p class="fineprint">${note}</p>`))}
        </div>
      `);
    }
    container.innerHTML = parts.join("");
  }

  /* ------------------------------------------------------------------ 检查器：单页上下文 */

  function openResultEvidence(detail, link) {
    const source = detail.evidence.find(item => item.evidence_id === link.evidence_id);
    const panel = [...evidenceBox.querySelectorAll("[data-evidence-id]")].find(
      element => element.dataset.evidenceId === link.evidence_id);
    if (!source || !panel) return;

    evidenceBox.querySelectorAll(".result-cell-target").forEach(cell => cell.classList.remove("result-cell-target"));
    evidenceBox.querySelectorAll(".result-trace").forEach(trace => {
      trace.hidden = true;
      trace.replaceChildren();
    });

    const targets = link.fact_ids.map(id => {
      const fact = source.result_facts.find(item => item.fact_id === id);
      const cell = fact && panel.querySelector(`[data-source-row="${fact.row}"][data-source-column="${fact.column}"]`);
      return { fact, cell };
    });
    if (targets.some(({ cell }) => !cell)) {
      setReviewStatus(t("result.locate_error"), "error");
      return;
    }

    const trace = panel.querySelector(".result-trace");
    trace.innerHTML = html`
      <h4>${t("result.trace_title")}</h4>
      <p>${link.text}</p>
      <ul>${join(targets.map(({ fact }, index) => html`
        <li>
          <button class="btn btn-quiet" type="button" data-trace-cell="${index}">
            ${t("result.cell_position", { row: fact.row, column: fact.column })}
          </button>
          <span>${[fact.method, fact.dataset, fact.metric, fact.display_value].filter(Boolean).join(" · ")}</span>
        </li>
      `))}</ul>
    `;
    trace.hidden = false;
    setView("inspector");
    panel.open = true;
    targets.forEach(({ cell }) => cell.classList.add("result-cell-target"));
    const focusCell = cell => {
      cell.focus({ preventScroll: true });
      cell.scrollIntoView({ block: "nearest", inline: "nearest" });
    };
    trace.querySelectorAll("[data-trace-cell]").forEach(button => {
      button.addEventListener("click", () => focusCell(targets[Number(button.dataset.traceCell)].cell));
    });
    focusCell(targets[0].cell);
  }

  function sourceMarkup(source) {
    const location = [
      source.page ? t("evidence.page", { page: source.page }) : "",
      source.locator,
      source.section,
    ]
      .filter(Boolean)
      .join(" · ");
    const label = source.figure_label || location || source.evidence_id;
    const rows = source.table_rows || [];
    const facts = source.result_facts || [];

    return html`
      <details class="source" data-evidence-id="${source.evidence_id}">
        <summary>
          <span class="summary-id">${source.evidence_id}</span>
          <span class="summary-text">${label}</span>
          <span class="difficulty">${KIND_LABELS[source.kind] || source.kind}</span>
        </summary>
        <div class="detail-body">
          <div class="result-trace" hidden></div>
          ${source.figure_label && location ? html`<p class="detail-meta">${location}</p>` : ""}
          ${source.summary ? html`<p>${source.summary}</p>` : ""}
          <blockquote>${source.quote}</blockquote>
          ${source.table_excerpt ? html`<p class="detail-meta">${t("evidence.table_excerpt")}</p>` : ""}
          ${source.table_ocr ? html`<p class="detail-meta">${t("evidence.table_ocr")}</p>` : ""}
          ${
            facts.length
              ? join([
                  html`<p class="detail-meta">${t("evidence.shared_data")}</p>`,
                  html`<ul>${join(
                    facts.map((fact) =>
                      html`<li>${t("evidence.fact_position", {
                        values: [fact.method, fact.dataset, fact.metric, fact.display_value]
                          .filter(Boolean)
                          .join(" · "),
                        row: fact.row,
                        column: fact.column,
                      })}</li>`,
                    ),
                  )}</ul>`,
                ])
              : ""
          }
          ${
            rows.length
              ? join([
                  html`<div class="data-table"><table><tbody>${join(
                    rows.map((row, rowIndex) => html`<tr>${join(row.map((cell, columnIndex) => html`
                      <td tabindex="-1" data-source-row="${rowIndex + 1}" data-source-column="${columnIndex + 1}">${cell}</td>
                    `))}</tr>`),
                  )}</tbody></table></div>`,
                ])
              : ""
          }
          ${
            source.image_url
              ? html`<p><a href="${source.image_url}" target="_blank" rel="noopener">${t("evidence.open_image")}</a></p>`
              : ""
          }
        </div>
      </details>
    `;
  }

  const rehearsalDialog = $("rehearsalDialog");
  const rehearsalContent = $("rehearsalContent");
  const rehearsalStatus = $("rehearsalStatus");
  let rehearsal = null;
  let eventSource = null;

  /* 浏览器语音辅助：题目朗读用 SpeechSynthesis，回答听写用 SpeechRecognition。
     不支持时保持原有文字输入，并用当前界面语言说明原因。 */
  const voice = {
    utterance: null,
    recognition: null,
    speaking: false,
    listening: false,
    status: "",
    tone: "",
    baseText: "",
    transcript: "",
    joiner: "",
  };

  function speechSynthesisAvailable() {
    return typeof window !== "undefined"
      && Boolean(window.speechSynthesis)
      && typeof window.SpeechSynthesisUtterance === "function";
  }

  function SpeechRecognitionClass() {
    if (typeof window === "undefined") return null;
    return window.SpeechRecognition || window.webkitSpeechRecognition || null;
  }

  function voiceStatus(text = "", tone = "") {
    voice.status = text;
    voice.tone = tone;
    const status = rehearsalContent.querySelector("#rehearsalVoiceStatus");
    if (status) {
      setText(status, text);
      status.dataset.tone = tone;
    }
  }

  function updateVoiceControls() {
    const speakButton = rehearsalContent.querySelector('[data-rehearsal="speak"]');
    if (speakButton) {
      setText(speakButton, voice.speaking ? t("rehearsal.stop_speaking") : t("rehearsal.speak_question"));
      speakButton.setAttribute("aria-pressed", String(voice.speaking));
    }
    const dictateButton = rehearsalContent.querySelector('[data-rehearsal="dictate"]');
    if (dictateButton) {
      setText(dictateButton, voice.listening ? t("rehearsal.stop_dictating") : t("rehearsal.dictate"));
      dictateButton.setAttribute("aria-pressed", String(voice.listening));
    }
    const status = rehearsalContent.querySelector("#rehearsalVoiceStatus");
    if (status) {
      setText(status, voice.status);
      status.dataset.tone = voice.tone || "";
    }
  }

  function stopSpeaking({ clear = true } = {}) {
    const utterance = voice.utterance;
    voice.utterance = null;
    if (utterance) {
      utterance.onstart = null;
      utterance.onend = null;
      utterance.onerror = null;
    }
    if (speechSynthesisAvailable()) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* 忽略朗读取消失败 */
      }
    }
    voice.speaking = false;
    if (clear) voiceStatus("");
    updateVoiceControls();
  }

  function stopDictation({ clear = true } = {}) {
    const recognition = voice.recognition;
    voice.recognition = null;
    voice.listening = false;
    if (recognition) {
      recognition.onresult = null;
      recognition.onerror = null;
      recognition.onend = null;
      try {
        recognition.stop();
      } catch {
        /* 识别可能尚未启动 */
      }
      try {
        recognition.abort();
      } catch {
        /* 忽略停止失败 */
      }
    }
    if (clear) voiceStatus("");
    updateVoiceControls();
  }

  function stopVoice() {
    const utterance = voice.utterance;
    voice.utterance = null;
    if (utterance) {
      utterance.onstart = null;
      utterance.onend = null;
      utterance.onerror = null;
    }
    if (speechSynthesisAvailable()) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* 忽略朗读取消失败 */
      }
    }
    const recognition = voice.recognition;
    voice.recognition = null;
    if (recognition) {
      recognition.onresult = null;
      recognition.onerror = null;
      recognition.onend = null;
      try {
        recognition.abort();
      } catch {
        /* 忽略停止失败 */
      }
    }
    voice.speaking = false;
    voice.listening = false;
    voice.status = "";
    voice.tone = "";
    voice.baseText = "";
    voice.transcript = "";
    const status = rehearsalContent.querySelector("#rehearsalVoiceStatus");
    if (status) {
      status.textContent = "";
      status.dataset.tone = "";
    }
    updateVoiceControls();
  }

  function speakQuestion() {
    if (!speechSynthesisAvailable()) {
      voiceStatus(t("rehearsal.voice_speak_unsupported"), "error");
      updateVoiceControls();
      return;
    }
    if (voice.speaking) {
      stopSpeaking();
      return;
    }
    stopSpeaking({ clear: true });
    const question = (rehearsal && rehearsal.attempt && rehearsal.attempt.question)
      || (rehearsalContent.querySelector("#rehearsalQuestion")?.textContent || "");
    if (!question.trim()) return;
    const language = rehearsal && rehearsal.language === "en" ? "en" : "zh";
    const utterance = new window.SpeechSynthesisUtterance(question);
    utterance.lang = language === "en" ? "en-US" : "zh-CN";
    utterance.rate = 1;
    try {
      const synth = window.speechSynthesis;
      const voices = typeof synth.getVoices === "function" ? synth.getVoices() : [];
      const prefix = language === "en" ? "en" : "zh";
      const match = voices.find((item) => String(item.lang || "").toLowerCase() === utterance.lang.toLowerCase())
        || voices.find((item) => String(item.lang || "").toLowerCase().startsWith(prefix));
      if (match) utterance.voice = match;
      voice.utterance = utterance;
      utterance.onstart = () => {
        if (voice.utterance !== utterance) return;
        voice.speaking = true;
        voiceStatus(t("rehearsal.speaking"));
        updateVoiceControls();
      };
      utterance.onend = () => {
        if (voice.utterance !== utterance) return;
        voice.utterance = null;
        voice.speaking = false;
        voiceStatus("");
        updateVoiceControls();
      };
      utterance.onerror = (event) => {
        if (voice.utterance !== utterance) return;
        voice.utterance = null;
        voice.speaking = false;
        voiceStatus(
          t("rehearsal.speak_failed", { error: (event && event.error) || "error" }),
          "error",
        );
        updateVoiceControls();
      };
      voice.speaking = true;
      voiceStatus(t("rehearsal.speaking"));
      synth.speak(utterance);
      updateVoiceControls();
    } catch (error) {
      const failed = voice.utterance;
      voice.utterance = null;
      if (failed) {
        failed.onstart = null;
        failed.onend = null;
        failed.onerror = null;
      }
      voice.speaking = false;
      voiceStatus(
        t("rehearsal.speak_failed", { error: (error && error.message) || "error" }),
        "error",
      );
      updateVoiceControls();
    }
  }

  function startDictation() {
    const Recognition = SpeechRecognitionClass();
    if (!Recognition) {
      voiceStatus(t("rehearsal.voice_dictate_unsupported"), "error");
      updateVoiceControls();
      return;
    }
    if (voice.listening) {
      stopDictation();
      return;
    }
    stopSpeaking({ clear: true });
    stopDictation({ clear: true });
    const input = rehearsalContent.querySelector("#rehearsalAnswerInput");
    if (!input || input.disabled) return;
    let recognition;
    try {
      recognition = new Recognition();
    } catch (error) {
      voiceStatus(
        t("rehearsal.dictate_failed", { error: (error && error.message) || "error" }),
        "error",
      );
      updateVoiceControls();
      return;
    }
    const language = rehearsal && rehearsal.language === "en" ? "en" : "zh";
    recognition.lang = language === "en" ? "en-US" : "zh-CN";
    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;
    voice.baseText = input.value;
    voice.transcript = "";
    voice.joiner = language === "en" ? " " : "";
    recognition.onresult = (event) => {
      if (voice.recognition !== recognition) return;
      let finalText = "";
      let interimText = "";
      const results = event.results || [];
      for (let index = 0; index < results.length; index += 1) {
        const result = results[index];
        const text = (result && result[0] && result[0].transcript) || "";
        if (result && result.isFinal) finalText += text;
        else interimText += text;
      }
      voice.transcript = finalText;
      const target = rehearsalContent.querySelector("#rehearsalAnswerInput");
      if (!target) return;
      const base = voice.baseText;
      const joiner = base && !/\s$/.test(base) ? voice.joiner : "";
      target.value = `${base}${joiner}${finalText}${interimText}`;
    };
    recognition.onerror = (event) => {
      if (voice.recognition !== recognition) return;
      const code = (event && event.error) || "unknown";
      voice.recognition = null;
      voice.listening = false;
      if (code === "aborted") {
        voiceStatus("");
      } else if (code === "not-allowed" || code === "service-not-allowed") {
        voiceStatus(t("rehearsal.dictate_denied"), "error");
      } else {
        voiceStatus(t("rehearsal.dictate_failed", { error: code }), "error");
      }
      updateVoiceControls();
    };
    recognition.onend = () => {
      if (voice.recognition !== recognition) return;
      voice.recognition = null;
      voice.listening = false;
      if (voice.tone !== "error") voiceStatus("");
      updateVoiceControls();
      const target = rehearsalContent.querySelector("#rehearsalAnswerInput");
      if (target) target.focus();
    };
    voice.recognition = recognition;
    voice.listening = true;
    voiceStatus(t("rehearsal.listening"));
    try {
      recognition.start();
    } catch (error) {
      voice.recognition = null;
      voice.listening = false;
      voiceStatus(
        t("rehearsal.dictate_failed", { error: (error && error.message) || "error" }),
        "error",
      );
    }
    updateVoiceControls();
  }

  function rehearsalNotice(text = "", tone = "") {
    setText(rehearsalStatus, text);
    rehearsalStatus.dataset.tone = tone;
  }

  async function openRehearsal(detail) {
    stopVoice();
    rehearsal = {
      url: `/api/projects/${state.projectId}/slides/${detail.slide.slide_id}/rehearsal`,
      version: detail.version,
      attempt: null,
      busy: false,
    };
    setText($("rehearsalSlide"), `${detail.slide.slide_id} · ${detail.slide.title}`);
    rehearsalContent.replaceChildren();
    rehearsalDialog.showModal();
    await requestRehearsal();
  }

  async function requestRehearsal(suffix = "", body) {
    const active = rehearsal;
    if (!active || active.busy) return;
    stopVoice();
    const controls = [...rehearsalContent.querySelectorAll("button, textarea")];
    active.busy = true;
    controls.forEach(control => { control.disabled = true; });
    rehearsalNotice(suffix ? t("rehearsal.status_checking")
      : body ? t("rehearsal.status_preparing") : t("rehearsal.status_loading"));
    try {
      const response = await fetch(active.url + suffix, body ? {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      } : { cache: "no-store" });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      if (rehearsal !== active) return;
      active.attempt = data.attempt;
      if (data.version) active.version = data.version;
      active.language = data.language || data.attempt?.language || active.language;
      rehearsalNotice();
      renderRehearsal(active);
      // 练习记录变了，成稿页的覆盖度下次轮询会重新拉取。
      state.rehearsalKey = "";
    } catch (error) {
      if (rehearsal !== active) return;
      rehearsalNotice(error.message, "error");
      if (!rehearsalContent.firstChild) {
        rehearsalContent.innerHTML = html`<button class="btn" type="button" data-rehearsal="reload">${t("rehearsal.retry")}</button>`;
      }
    } finally {
      active.busy = false;
      if (rehearsal === active) controls.forEach(control => { control.disabled = false; });
    }
  }

  function renderRehearsal({ attempt, language }) {
    stopVoice();
    const english = language === "en";
    if (!attempt) {
      rehearsalContent.innerHTML = html`
        <p>${t("rehearsal.intro")}</p>
        ${english ? html`<p>${t("rehearsal.english_hint")}</p>` : ""}
        <p class="fineprint">${t("rehearsal.storage_hint")}</p>
        <button class="btn btn-primary" type="button" data-rehearsal="start">${t("rehearsal.start")}</button>
      `;
      return;
    }
    const turns = attempt.turns || [];
    const sources = attempt.sources || [];
    const synthReady = speechSynthesisAvailable();
    const recognitionReady = Boolean(SpeechRecognitionClass());
    rehearsalContent.innerHTML = html`
      ${turns.length ? html`<ol class="rehearsal-turns">${join(turns.map((turn, index) => html`
        <li class="rehearsal-turn">
          <h3>${t("rehearsal.round", { round: index + 1 })} <span lang="${language}">${turn.question}</span></h3>
          <p class="rehearsal-answer">${turn.answer}</p>
          <p class="detail-meta">${turn.mode === "model" ? t("rehearsal.feedback_model") : t("rehearsal.feedback_local")}</p>
          <p lang="${language}">${turn.feedback.observation}</p>
          <p><strong>${t("rehearsal.improvement")}</strong>　<span lang="${language}">${turn.feedback.improvement}</span></p>
          ${join(turn.feedback.evidence_ids.map(id => html`
            <button class="btn btn-quiet" type="button" data-rehearsal-source="${id}">${t("rehearsal.view_evidence", { id })}</button>
          `))}
        </li>
      `))}</ol>` : ""}
      ${attempt.question ? html`
        <form id="rehearsalAnswer">
          ${synthReady || recognitionReady ? html`
            <div class="rehearsal-voice" role="group" aria-label="${t("rehearsal.voice_aria")}">
              ${synthReady ? html`<button class="btn btn-quiet" type="button" data-rehearsal="speak" aria-pressed="false">${t("rehearsal.speak_question")}</button>` : ""}
              ${recognitionReady ? html`<button class="btn btn-quiet" type="button" data-rehearsal="dictate" aria-pressed="false">${t("rehearsal.dictate")}</button>` : ""}
              <span class="rehearsal-voice-status" id="rehearsalVoiceStatus" role="status" aria-live="polite"></span>
            </div>
            ${!synthReady ? html`<p class="field-hint">${t("rehearsal.voice_speak_unsupported")}</p>` : ""}
            ${!recognitionReady ? html`<p class="field-hint">${t("rehearsal.voice_dictate_unsupported")}</p>` : ""}
          ` : html`<p class="field-hint">${t("rehearsal.voice_both_unsupported")}</p>`}
          <label class="field">
            <span class="detail-meta">${t("rehearsal.round_progress", { current: turns.length + 1, total: attempt.round_count })}</span>
            <span class="field-label" id="rehearsalQuestion" lang="${language}">${attempt.question}</span>
            <textarea name="answer" id="rehearsalAnswerInput" rows="4" maxlength="2000" lang="${language}"
                      placeholder="${english ? t("rehearsal.answer_placeholder_en") : t("rehearsal.answer_placeholder")}" required></textarea>
          </label>
          <button class="btn btn-primary" type="submit">${t("rehearsal.submit")}</button>
        </form>
      ` : html`
        <div class="rehearsal-complete">
          <h3>${t("rehearsal.complete")}</h3>
          <p><strong>${t("rehearsal.suggest_again")}</strong></p>
          <ul>${join(attempt.practice.map(item => html`
            <li lang="${language}">${item.question}<br><span>${item.improvement}</span></li>
          `))}</ul>
          <button class="btn" type="button" data-rehearsal="restart">${t("rehearsal.restart")}</button>
        </div>
      `}
      ${sources.length ? html`
        <section class="rehearsal-evidence" aria-label="${t("rehearsal.evidence_aria")}">
          ${join(sources.map(source => html`<div data-source="${source.evidence_id}">${sourceMarkup(source)}</div>`))}
        </section>
      ` : ""}
    `;
    const answer = rehearsalContent.querySelector("textarea");
    if (answer) answer.focus();
    else rehearsalContent.querySelector('[data-rehearsal="restart"]')?.focus();
  }

  rehearsalDialog.addEventListener("close", () => {
    if (!rehearsalDialog.open) {
      stopVoice();
      rehearsal = null;
    }
  });
  rehearsalContent.addEventListener("submit", event => {
    event.preventDefault();
    if (!rehearsal?.attempt || rehearsal.busy) return;
    const input = event.target.elements.answer;
    const answer = input.value.trim();
    if (!answer) {
      rehearsalNotice(t("rehearsal.empty_answer"), "error");
      input.focus();
      return;
    }
    stopVoice();
    requestRehearsal("/answer", {
      attempt_id: rehearsal.attempt.attempt_id,
      round: rehearsal.attempt.turns.length + 1,
      answer,
    });
  });
  rehearsalContent.addEventListener("click", event => {
    const button = event.target.closest("button");
    if (!button || !rehearsal || rehearsal.busy) return;
    if (button.dataset.rehearsalSource) {
      const item = [...rehearsalContent.querySelectorAll("[data-source]")].find(
        element => element.dataset.source === button.dataset.rehearsalSource);
      if (item) {
        item.querySelector("details").open = true;
        item.querySelector("summary").focus();
        item.scrollIntoView({ block: "nearest" });
      }
    } else if (button.dataset.rehearsal === "speak") {
      speakQuestion();
    } else if (button.dataset.rehearsal === "dictate") {
      startDictation();
    } else if (button.dataset.rehearsal === "reload") {
      requestRehearsal();
    } else if (button.dataset.rehearsal === "start") {
      requestRehearsal("", { version: rehearsal.version });
    } else if (button.dataset.rehearsal === "restart" && window.confirm(t("rehearsal.confirm_restart"))) {
      requestRehearsal("", { version: rehearsal.version, replace_attempt_id: rehearsal.attempt.attempt_id });
    }
  });

  function questionMarkup(question) {
    const points = question.answer_points || [];
    const evidenceIds = question.evidence_ids || [];
    return html`
      <details class="item">
        <summary>
          <span class="summary-id">${question.question_id}</span>
          <span class="summary-text">${question.question}</span>
          <span class="difficulty" data-level="${question.difficulty}">${DIFFICULTY_LABELS[question.difficulty] || question.difficulty}</span>
        </summary>
        <div class="detail-body">
          ${question.rationale ? html`<p>${question.rationale}</p>` : ""}
          ${points.length ? join([html`<ul>${join(points.map((point) => html`<li>${point}</li>`))}</ul>`]) : ""}
          ${
            evidenceIds.length
              ? html`<p class="detail-meta">${t("question.evidence", { ids: evidenceIds.join(t("list.comma")) })}</p>`
              : ""
          }
        </div>
      </details>
    `;
  }

  function renderSlideInspector(detail) {
    const evidence = detail.evidence || [];
    setText(evidenceCount, t("evidence.count", { count: evidence.length }));
    evidenceBox.innerHTML = evidence.length
      ? evidence.map(sourceMarkup).join("")
      : html`<p class="review-empty">${t("evidence.none")}</p>`;

    const questions = detail.questions || [];
    const previousQuestions = detail.previous_questions || [];
    setText(questionCount, t("question.count", { count: questions.length }));
    const parts = [];
    if (questions.length) parts.push(questions.map(questionMarkup).join(""));
    else parts.push(html`<p class="review-empty">${t("question.none")}</p>`);
    if (previousQuestions.length) {
      parts.push(
        html`
          <p class="subhead">${t("history.compare_before")}</p>
          <div class="detail-body">
            <ul>
              ${join(
                previousQuestions.map(
                  (item) =>
                    html`<li>${item.question} · ${item.repeated ? t("history.repeated") : t("history.not_repeated")}</li>`,
                ),
              )}
            </ul>
          </div>
        `,
      );
    }
    questionBox.innerHTML = parts.join("");

    const previous = detail.previous;
    const previousImage = detail.previous_image_url || "";
    const currentImage = detail.image_url || "";
    historyBox.innerHTML = previous
      ? html`
          ${
            previousImage || currentImage
              ? html`<div class="version-compare">
                  <figure>
                    <img src="${previousImage || currentImage}" alt="${t("history.before_image_alt")}">
                    <figcaption>${t("history.before")}</figcaption>
                  </figure>
                  <figure>
                    <img src="${currentImage || previousImage}" alt="${t("history.after_image_alt")}">
                    <figcaption>${t("history.current")}</figcaption>
                  </figure>
                </div>`
              : ""
          }
          <div class="detail-body">
            <p><strong>${previous.title}</strong></p>
            <p>${previous.key_message}</p>
            ${
              (previous.bullets || []).length
                ? join([html`<ul>${join(previous.bullets.map((item) => html`<li>${item}</li>`))}</ul>`])
                : ""
            }
            ${previous.speaker_notes ? html`<p class="detail-meta">${t("history.notes", { notes: previous.speaker_notes })}</p>` : ""}
          </div>
          <div class="detail-body">
            <button class="btn" id="restoreSlideButton" type="button">${t("history.restore_button")}</button>
            <p class="fineprint">${t("history.restore_hint")}</p>
          </div>
        `
      : "";
    if (previous) {
      $("restoreSlideButton").addEventListener("click", () => restoreSlide(detail));
    }
  }

  function updateInspector() {
    const slideContext = state.tab === "slide" && Boolean(state.slideDetail);
    evidencePanel.hidden = !(slideContext && (state.slideDetail.evidence || []).length);
    questionPanel.hidden = !(
      slideContext &&
      ((state.slideDetail.questions || []).length ||
        (state.slideDetail.previous_questions || []).length)
    );
    historyPanel.hidden = !(slideContext && state.slideDetail.previous);
    inspectorEmpty.hidden =
      !jobCard.hidden ||
      !overviewPanel.hidden ||
      !qaPanel.hidden ||
      !evidencePanel.hidden ||
      !questionPanel.hidden ||
      !historyPanel.hidden;
  }

  /* ------------------------------------------------------------------ 画布标签页 */

  function tabAvailability(data) {
    const outline = data?.outline || [];
    const slides = data?.slides || [];
    const deck = Boolean(data?.has_pptx) || Boolean(data?.has_deck);
    return {
      outline: outline.length > 0,
      deck,
      slide: slides.length > 0,
      audit: outline.length > 0 || deck,
    };
  }

  function resolveTab(data) {
    const available = tabAvailability(data);
    if (state.tabTouched && available[state.tab]) return state.tab;
    const job = data.job;
    if (jobActive(job) && (job.kind === "outline" || job.kind === "outline_language")) return "outline";
    if (available.deck) return "deck";
    return "outline";
  }

  function applyTab(tab) {
    state.tab = tab;
    const hasProject = Boolean(state.projectId);
    tabList.hidden = !hasProject;
    TAB_ORDER.forEach((name) => {
      const selected = hasProject && name === tab && Boolean(state.available[name]);
      tabButtons[name].setAttribute("aria-selected", String(selected));
      tabButtons[name].tabIndex = selected ? 0 : -1;
      tabPanels[name].hidden = !selected;
    });
    if (hasProject && tab === "audit" && state.available.audit) renderAudit(state.data || {});
    updateInspector();
  }

  function renderTabs(data) {
    state.available = tabAvailability(data);
    TAB_ORDER.forEach((name) => {
      tabButtons[name].disabled = !state.available[name];
    });
    applyTab(resolveTab(data));
  }

  function handleTabKeydown(event) {
    const order = TAB_ORDER.filter((name) => !tabButtons[name].disabled);
    if (!order.length) return;
    const current = order.indexOf(document.activeElement?.dataset?.tab);
    let next = -1;
    if (event.key === "ArrowRight") next = order[(current + 1) % order.length];
    else if (event.key === "ArrowLeft") next = order[(current - 1 + order.length) % order.length];
    else if (event.key === "Home") next = order[0];
    else if (event.key === "End") next = order[order.length - 1];
    if (next === -1) return;
    event.preventDefault();
    state.tabTouched = true;
    tabButtons[next].focus();
    applyTab(next);
  }

  /* ------------------------------------------------------------------ 灯箱 */

  function openLightbox(index, trigger = null) {
    if (!state.gallery.length) return;
    state.lightboxIndex = (index + state.gallery.length) % state.gallery.length;
    const slide = state.gallery[state.lightboxIndex];
    lightboxImage.src = slide.screenshot_url;
    lightboxImage.alt = t("deck.image_alt", { number: slide.number, title: slide.title });
    lightboxCaption.textContent = t("lightbox.caption", { number: slide.number, title: slide.title });
    const single = state.gallery.length < 2;
    lightboxPrev.disabled = single;
    lightboxNext.disabled = single;
    if (!lightbox.open) {
      state.lightboxReturn = trigger || document.activeElement;
      if (typeof lightbox.showModal === "function") lightbox.showModal();
      else lightbox.setAttribute("open", "");
      lightboxClose.focus();
    }
  }

  function closeLightbox() {
    if (lightbox.open) lightbox.close();
  }

  function moveLightbox(delta) {
    if (state.gallery.length > 1) openLightbox(state.lightboxIndex + delta);
  }

  /* ------------------------------------------------------------------ 演讲模式（提词器） */

  function clockText(seconds) {
    const total = Math.max(0, Math.round(seconds));
    return `${pad2(Math.floor(total / 60))}:${pad2(total % 60)}`;
  }

  function presenterElapsedSeconds() {
    const running = state.presenterStartedAt === null ? 0 : (Date.now() - state.presenterStartedAt) / 1000;
    return state.presenterElapsed + running;
  }

  function presenterSuggestedSeconds() {
    const pages = state.presenter?.pages || [];
    return pages
      .slice(0, state.presenterIndex + 1)
      .reduce((sum, page) => sum + (page.duration_seconds || 0), 0);
  }

  function renderPresenterClock() {
    setText(presenterElapsed, clockText(presenterElapsedSeconds()));
    const suggested = presenterSuggestedSeconds();
    presenterElapsed.dataset.tone = suggested > 0 && presenterElapsedSeconds() > suggested ? "over" : "";
  }

  function renderPresenter() {
    const data = state.presenter;
    const pages = data?.pages || [];
    const total = pages.length;
    if (!total) return;
    state.presenterIndex = Math.min(Math.max(state.presenterIndex, 0), total - 1);
    const page = pages[state.presenterIndex];
    setText(presenterCount, `${state.presenterIndex + 1} / ${total}`);
    setText(presenterTitle, page.title);
    if (page.screenshot_url) {
      presenterImage.hidden = false;
      presenterMissing.hidden = true;
      if (presenterImage.dataset.src !== page.screenshot_url) {
        presenterImage.dataset.src = page.screenshot_url;
        presenterImage.src = page.screenshot_url;
      }
      presenterImage.alt = t("deck.image_alt", { number: page.number, title: page.title });
    } else {
      presenterImage.hidden = true;
      presenterMissing.hidden = false;
      presenterImage.removeAttribute("src");
      presenterImage.dataset.src = "";
      presenterImage.alt = "";
    }
    setText(presenterNotes, page.notes || t("presenter.missing_notes"));
    const target = data.target_duration_seconds;
    const parts = [];
    if (page.duration_seconds) parts.push(t("presenter.suggest", { page: clockText(page.duration_seconds) }));
    parts.push(t("presenter.total", { total: clockText(presenterSuggestedSeconds()) }));
    if (target) parts.push(t("presenter.target", { target: clockText(target) }));
    if (page.question_count) parts.push(t("presenter.questions", { count: page.question_count }));
    setText(presenterSuggest, parts.join(" · "));
    const next = pages[state.presenterIndex + 1];
    setText(presenterNextHint, next ? t("presenter.next", { title: next.title }) : t("presenter.last"));
    presenterPrev.disabled = state.presenterIndex === 0;
    presenterNextButton.disabled = state.presenterIndex === total - 1;
    renderPresenterClock();
  }

  function stopPresenterTimer() {
    if (state.presenterTimer) {
      clearInterval(state.presenterTimer);
      state.presenterTimer = null;
    }
    if (state.presenterStartedAt !== null) {
      state.presenterElapsed = presenterElapsedSeconds();
      state.presenterStartedAt = null;
    }
    setText(presenterToggle, t("presenter.start"));
  }

  function togglePresenterTimer() {
    if (state.presenterStartedAt !== null) {
      stopPresenterTimer();
      renderPresenterClock();
      return;
    }
    state.presenterStartedAt = Date.now();
    setText(presenterToggle, t("presenter.pause"));
    state.presenterTimer = setInterval(renderPresenterClock, 500);
    renderPresenterClock();
  }

  function resetPresenterTimer() {
    state.presenterElapsed = 0;
    state.presenterStartedAt = state.presenterStartedAt === null ? null : Date.now();
    renderPresenterClock();
  }

  async function openPresenter() {
    if (!state.projectId) return;
    let data;
    try {
      const response = await fetch(`/api/projects/${state.projectId}/presenter`, { cache: "no-store" });
      if (!response.ok) {
        const detail = await response.json().catch(() => ({}));
        throw new Error(detail.detail || t("presenter.open_error"));
      }
      data = await response.json();
    } catch (error) {
      showNotice(error.message || t("presenter.open_error"));
      return;
    }
    if (!data.pages || !data.pages.length) {
      showNotice(t("presenter.no_pages"));
      return;
    }
    state.presenter = data;
    state.presenterIndex = 0;
    state.presenterElapsed = 0;
    state.presenterStartedAt = null;
    state.presenterReturn = document.activeElement;
    setText(presenterToggle, t("presenter.start"));
    renderPresenter();
    if (!presenterDialog.open) {
      if (typeof presenterDialog.showModal === "function") presenterDialog.showModal();
      else presenterDialog.setAttribute("open", "");
    }
    presenterNextButton.focus();
  }

  function movePresenter(delta) {
    const total = state.presenter?.pages?.length || 0;
    if (total < 2) return;
    const next = Math.min(Math.max(state.presenterIndex + delta, 0), total - 1);
    if (next === state.presenterIndex) return;
    state.presenterIndex = next;
    renderPresenter();
  }

  function handlePresenterKeydown(event) {
    if (event.key === "ArrowRight" || event.key === "PageDown" || event.key === " ") {
      event.preventDefault();
      movePresenter(1);
    } else if (event.key === "ArrowLeft" || event.key === "PageUp") {
      event.preventDefault();
      movePresenter(-1);
    } else if (event.key === "t" || event.key === "T") {
      event.preventDefault();
      togglePresenterTimer();
    }
  }

  /* ------------------------------------------------------------------ 主渲染 */

  function render(data) {
    state.data = data;
    if (!state.langFollowed) {
      state.langFollowed = true;
      const projectLang = data && data.output_language;
      if (!savedLang() && (projectLang === "en" || projectLang === "zh") && projectLang !== state.lang) {
        setLang(projectLang, { persist: false });
        return;
      }
    }
    const job = data.job;
    const active = jobActive(job);
    const failed = job?.status === "failed";
    const outline = data.outline || [];
    const hasContent = outline.length > 0 || Boolean(data.has_pptx) || Boolean(data.has_deck);

    renderTopbar(data);
    renderStageRail(data);
    renderJob(job);
    renderOverview(data);
    renderQA(data);
    renderOutline(data);
    renderDeck(data);
    const reloaded = renderSlidePicker(data);
    renderAudit(data);
    renderTemplateLibrary();

    const showSkeleton =
      (Boolean(state.projectId) && !state.hydrated) || (active && !hasContent);
    loadingState.hidden = !showSkeleton;
    emptyState.hidden = Boolean(
      state.projectId && (showSkeleton || hasContent || failed || state.fetchError),
    );
    errorPanel.hidden = !(failed || state.fetchError);
    setText(globalError, state.fetchError || (failed ? job.error || t("error.failed") : ""));

    renderTabs(data);

    if (state.pendingSlideReload && !active) {
      state.pendingSlideReload = false;
      if (!reloaded) loadSlideReview();
      setReviewStatus(
        failed ? t("error.edit_incomplete", { error: job.error || t("error.failed") }) : t("error.updated"),
        failed ? "error" : "",
      );
    }

    state.hydrated = true;
    state.pollingJob = active;
    setBusy(active);
    updateInspector();
  }

  /* ------------------------------------------------------------------ 状态推送（SSE）与轮询降级 */

  function closeEvents() {
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    state.sse = false;
  }

  function connectEvents() {
    if (!state.projectId || !("EventSource" in window)) {
      schedulePoll();
      return;
    }
    closeEvents();
    const projectId = state.projectId;
    const source = new EventSource(`/api/projects/${projectId}/events?interval=1.5`);
    eventSource = source;
    state.sse = true;
    source.addEventListener("status", (event) => {
      if (projectId !== state.projectId) return;
      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        return;
      }
      state.fetchError = "";
      render(data);
    });
    source.addEventListener("gone", () => {
      if (projectId !== state.projectId) return;
      closeEvents();
      resetProject();
      showNotice(t("error.project_gone"));
    });
    source.addEventListener("error", () => {
      if (projectId !== state.projectId) return;
      closeEvents();
      // 推送断了就退回轮询，任务状态仍然能继续刷新。
      if (state.projectId) schedulePoll();
    });
  }

  function schedulePoll() {
    if (state.sse) return;
    clearTimeout(state.timer);
    state.timer = setTimeout(fetchProject, POLL_INTERVAL);
  }

  async function fetchProject() {
    if (!state.projectId) return;
    clearTimeout(state.timer);
    const projectId = state.projectId;
    const request = ++state.projectRequest;
    const isCurrent = () => request === state.projectRequest && projectId === state.projectId;
    try {
      const response = await fetch(`/api/projects/${projectId}`, { cache: "no-store" });
      if (!isCurrent()) return;
      if (response.status === 404) {
        resetProject();
        showNotice(t("error.project_gone"));
        return;
      }
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      if (!isCurrent()) return;
      state.fetchError = "";
      render(data);
      if (!state.sse && !eventSource) connectEvents();
      if (!state.sse && jobActive(data.job)) schedulePoll();
    } catch (error) {
      if (!isCurrent()) return;
      state.fetchError = error.message;
      loadingState.hidden = true;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
      if (/登录|401|sign in/i.test(error.message)) showLogin();
      if (state.pollingJob) schedulePoll();
      else setBusy(false);
    }
  }

  function resetProject() {
    clearTimeout(state.timer);
    closeEvents();
    state.projectId = "";
    state.data = null;
    state.hydrated = false;
    state.fetchError = "";
    state.tab = "outline";
    state.tabTouched = false;
    state.slideId = "";
    state.slidePart = 1;
    state.loadedSlideId = "";
    state.slideListKey = "";
    state.galleryKey = "";
    state.outlineKey = "";
    state.outlineLanguageKey = "";
    state.qaKey = "";
    state.overviewKey = "";
    state.gallery = [];
    state.pendingSlideReload = false;
    state.pollingJob = false;
    state.projectRequest += 1;
    state.slideRequest += 1;
    state.auditKey = "";
    state.auditStructureReady = false;
    state.auditLoading = false;
    state.timeline = null;
    state.auditRuns = [];
    state.diffFrom = "__auto__";
    state.diffTo = "";
    state.diffSlide = "";
    state.diffData = null;
    state.diffRequest += 1;
    state.comments = null;
    state.commentsSlideId = "";
    state.commentsProject = "";
    state.commentsRequest += 1;
    state.templateLibraryKey = "";
    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch {
      /* 忽略存储失败 */
    }
    history.replaceState({}, "", window.location.pathname);
    closeLightbox();
    clearSlideReview();
    showNotice("");
    render({ stage: "draft" });
    setSourceCollapsed(false);
    setView("canvas");
  }

  /* ------------------------------------------------------------------ 事件 */

  function activateProject(projectId, job) {
    state.projectId = projectId;
    state.hydrated = false;
    state.fetchError = "";
    state.tab = "outline";
    state.tabTouched = false;
    state.slideId = "";
    state.slidePart = 1;
    state.loadedSlideId = "";
    state.slideListKey = "";
    state.galleryKey = "";
    state.outlineKey = "";
    state.qaKey = "";
    state.overviewKey = "";
    state.gallery = [];
    state.slideDetail = null;
    state.pendingSlideReload = false;
    state.auditKey = "";
    state.auditStructureReady = false;
    state.auditLoading = false;
    state.timeline = null;
    state.auditRuns = [];
    state.diffFrom = "__auto__";
    state.diffTo = "";
    state.diffSlide = "";
    state.diffData = null;
    state.diffRequest += 1;
    state.comments = null;
    state.commentsSlideId = "";
    state.commentsProject = "";
    state.commentsRequest += 1;
    state.templateLibraryKey = "";
    clearSlideReview();
    showNotice("");
    try {
      localStorage.setItem(STORAGE_KEY, state.projectId);
    } catch {
      /* 忽略存储失败 */
    }
    history.replaceState({}, "", `?project=${state.projectId}`);
    setSourceCollapsed(true);
    setView("canvas");
    render({ project_id: state.projectId, job, stage: "draft", outline: [] });
    schedulePoll();
  }

  function batchNotice(created, errors) {
    if (!errors.length) return t("batch.created", { count: created });
    const details = errors.slice(0, 3)
      .map((item) => `${item.filename || "?"}: ${item.error || t("error.failed")}`)
      .join(t("list.separator"));
    return t("batch.partial", { created, failed: errors.length, details });
  }

  projectForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const files = fileInput.files ? [...fileInput.files] : [];
    if (!files.length) {
      paperError.textContent = t("upload.need_file");
      paperError.hidden = false;
      return;
    }
    const problem = files.map(paperProblem).find(Boolean) || "";
    if (problem) {
      paperError.textContent = problem;
      paperError.hidden = false;
      return;
    }
    if (!projectForm.reportValidity() || state.busy) return;

    beginAction();
    errorPanel.hidden = true;
    const batch = files.length > 1;
    const body = new FormData();
    if (batch) files.forEach((file) => body.append("papers", file));
    else body.append("paper", files[0]);
    body.append("audience", $("audience").value.trim() || t("audience.default"));
    body.append("duration_seconds", $("duration").value);
    body.append("writer_mode", writerMode.value);
    body.append("style", $("stylePreset").value);
    body.append("theme", $("themePreset").value);
    body.append("focus_prompt", $("focusPrompt").value.trim());
    body.append("writer_workers", $("workers").value);
    body.append("table_ocr", String(tableOcr.checked));
    body.append("generate_images", String(generateImages.checked));
    body.append("revision_rounds", $("revisionRounds").value);
    body.append("offline", String(offlineBox.checked));
    if (templateSelect.value) body.append("template_id", templateSelect.value);

    try {
      const response = await fetch(batch ? "/api/projects/batch" : "/api/projects", {
        method: "POST",
        body,
      });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();

      if (batch) {
        const created = Array.isArray(data.projects) ? data.projects : [];
        const errors = Array.isArray(data.errors) ? data.errors : [];
        if (!created.length) {
          const details = errors.slice(0, 3)
            .map((item) => `${item.filename || "?"}: ${item.error || t("error.failed")}`)
            .join(t("list.separator"));
          throw new Error(details
            ? t("batch.all_failed", { details })
            : t("batch.all_failed_generic"));
        }
        activateProject(created[0].project_id, created[0].job);
        showNotice(batchNotice(created.length, errors));
        loadRecent();
      } else {
        activateProject(data.project_id, data.job);
      }
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
      loadingState.hidden = true;
      setBusy(false);
    }
  });

  outlineLanguage.addEventListener("change", () => {
    outlineLanguageModel.checked = false;
    renderOutlineLanguage(state.data);
  });
  outlineLanguageModel.addEventListener("change", () => renderOutlineLanguage(state.data));
  outlineLanguageForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (!state.projectId || changeOutlineLanguage.disabled) return;
    const request = {
      language: outlineLanguage.value,
      version: state.data.outline_version,
      use_online_model: !outlineLanguageModelOption.hidden && outlineLanguageModel.checked,
    };
    beginAction();
    try {
      const response = await fetch(`/api/projects/${state.projectId}/outline/language`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
      });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      state.pollingJob = true;
      renderJob(data.job);
      await fetchProject();
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      setText(globalError, error.message);
      setBusy(false);
    }
  });

  approveOutlineButton.addEventListener("click", async () => {
    if (!state.projectId) return;
    beginAction();
    try {
      const response = await fetch(`/api/projects/${state.projectId}/approve-outline`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ version: state.data.outline_version }),
      });
      if (!response.ok) throw new Error(await readError(response));
      await fetchProject();
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
      setBusy(false);
    }
  });

  async function generateDeck() {
    if (!state.projectId) return;
    beginAction();
    try {
      const response = await fetch(`/api/projects/${state.projectId}/generate`, { method: "POST" });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      state.pollingJob = true;
      renderJob(data.job);
      await fetchProject();
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
      setBusy(false);
    }
  }

  generateButton.addEventListener("click", generateDeck);
  retryRenderButton.addEventListener("click", generateDeck);

  claimAuditButton.addEventListener("click", async () => {
    if (!state.projectId || claimAuditButton.disabled) return;
    beginAction();
    try {
      const response = await fetch(`/api/projects/${state.projectId}/claim-audit`, { method: "POST" });
      if (!response.ok) throw new Error(await readError(response));
      const audit = await response.json();
      const counts = audit.summary.counts;
      showNotice(
        `证据审计完成：共 ${audit.summary.total_claims} 条，支持 ${counts.supported}、部分支持 ${counts.partial}、` +
        `不支持 ${counts.unsupported + counts.contradicted}、待核验 ${counts.unverified}。` +
        (audit.summary.complete ? "" : " 非数值语义未完全核验，结论仅供参考。")
      );
      await fetchProject();
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
      setBusy(false);
    }
  });

  cancelJobButton.addEventListener("click", async () => {
    if (!state.projectId || cancelJobButton.disabled) return;
    if (!window.confirm(t("job.confirm_cancel"))) return;
    cancelJobButton.disabled = true;
    try {
      const response = await fetch(`/api/projects/${state.projectId}/cancel`, { method: "POST" });
      if (!response.ok) throw new Error(await readError(response));
      showNotice(t("job.cancelled"));
      await fetchProject();
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
    } finally {
      cancelJobButton.disabled = false;
    }
  });

  approveExportButton.addEventListener("click", async () => {
    if (!state.projectId) return;
    beginAction();
    try {
      const url = `/api/projects/${state.projectId}/approve-export`;
      let response = await fetch(url, { method: "POST" });
      if (response.status === 428) {
        const detail = await readError(response);
        if (!window.confirm(detail)) {
          setBusy(false);
          return;
        }
        response = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ acknowledge_unverified: true }),
        });
      }
      if (!response.ok) throw new Error(await readError(response));
      await fetchProject();
    } catch (error) {
      state.fetchError = error.message;
      errorPanel.hidden = false;
      globalError.textContent = error.message;
      setBusy(false);
    }
  });

  refreshButton.addEventListener("click", () => {
    if (!state.projectId) return;
    state.fetchError = "";
    showNotice("");
    fetchProject();
  });

  retryButton.addEventListener("click", () => {
    state.fetchError = "";
    errorPanel.hidden = true;
    showNotice("");
    fetchProject();
  });

  rehearsalSummaryList.addEventListener("click", (event) => {
    const button = event.target.closest("[data-practice-slide]");
    if (button) practiceSlideFromSummary(button);
  });

  recentList.addEventListener("click", (event) => {
    const open = event.target.closest("[data-open-project]");
    if (open) {
      openRecent(open);
      return;
    }
    const remove = event.target.closest("[data-delete-project]");
    if (remove) deleteRecent(remove);
  });

  loginForm.addEventListener("submit", submitLogin);
  logoutButton.addEventListener("click", doLogout);

  langButton.addEventListener("click", () => {
    setLang(state.lang === "zh" ? "en" : "zh");
  });

  newProjectButton.addEventListener("click", resetProject);
  sourceToggle.addEventListener("click", () => {
    setSourceCollapsed(sourcePanel.dataset.collapsed === "true" ? false : true);
  });

  fileInput.addEventListener("change", updatePaperSelection);
  offlineBox.addEventListener("change", syncWriterCapabilities);
  writerMode.addEventListener("change", syncWriterCapabilities);
  templateUploadButton.addEventListener("click", () => {
    if (!state.templateBusy) templateInput.click();
  });
  templateInput.addEventListener("change", () => {
    if (templateInput.files && templateInput.files.length) uploadTemplate();
  });
  templateSelect.addEventListener("change", () => {
    state.templateSelect = templateSelect.value;
  });
  templateList.addEventListener("click", (event) => {
    const use = event.target.closest("[data-use-template]");
    if (use) {
      applyProjectTemplate(use.dataset.useTemplate);
      return;
    }
    const remove = event.target.closest("[data-delete-template]");
    if (remove) deleteTemplate(remove);
  });
  clearTemplateButton.addEventListener("click", () => applyProjectTemplate(""));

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
    const files = [...(event.dataTransfer?.files || [])];
    if (!files.length || state.busy) return;
    const selection = new DataTransfer();
    files.forEach((file) => selection.items.add(file));
    fileInput.files = selection.files;
    updatePaperSelection();
  });

  tabList.addEventListener("click", (event) => {
    const button = event.target.closest("[data-tab]");
    if (!button || button.disabled) return;
    state.tabTouched = true;
    applyTab(button.dataset.tab);
  });
  tabList.addEventListener("keydown", handleTabKeydown);

  slidePicker.addEventListener("change", () => {
    state.slideId = slidePicker.value;
    state.slidePart = 1;
    state.tabTouched = true;
    loadSlideReview();
  });
  slidePrevButton.addEventListener("click", () => stepSlide(-1));
  slideNextButton.addEventListener("click", () => stepSlide(1));

  screenshotGallery.addEventListener("click", (event) => {
    const trigger = event.target.closest(".gallery-trigger");
    if (trigger) {
      openLightbox(Number(trigger.dataset.index), trigger);
      return;
    }
    const review = event.target.closest("[data-review]");
    if (review) selectSlide(review.dataset.review, { part: Number(review.dataset.part) || 1 });
  });

  lightboxClose.addEventListener("click", closeLightbox);
  lightboxPrev.addEventListener("click", () => moveLightbox(-1));
  lightboxNext.addEventListener("click", () => moveLightbox(1));
  lightbox.addEventListener("click", (event) => {
    if (event.target === lightbox) closeLightbox();
  });
  lightbox.addEventListener("keydown", (event) => {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      moveLightbox(-1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      moveLightbox(1);
    }
  });
  lightbox.addEventListener("close", () => {
    lightboxImage.removeAttribute("src");
    const target =
      state.lightboxReturn && state.lightboxReturn.isConnected
        ? state.lightboxReturn
        : screenshotGallery;
    state.lightboxReturn = null;
    if (target && typeof target.focus === "function") target.focus();
  });

  viewSwitch.addEventListener("click", (event) => {
    const button = event.target.closest("[data-view-btn]");
    if (!button) return;
    setView(button.dataset.viewBtn);
  });

  presenterButton.addEventListener("click", openPresenter);
  visionQaButton.addEventListener("click", runVisionQA);
  compareButton.addEventListener("click", openCompare);
  exportPdfButton.addEventListener("click", exportPdf);
  compareRunSelect.addEventListener("change", () => {
    state.compareRunId = compareRunSelect.value;
    state.compareIndex = 0;
    renderCompare();
  });
  comparePrev.addEventListener("click", () => stepCompare(-1));
  compareNext.addEventListener("click", () => stepCompare(1));
  compareClose.addEventListener("click", () => compareDialog.close());
  compareDialog.addEventListener("keydown", (event) => {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      stepCompare(-1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      stepCompare(1);
    }
  });
  presenterToggle.addEventListener("click", togglePresenterTimer);
  presenterReset.addEventListener("click", resetPresenterTimer);
  presenterClose.addEventListener("click", () => presenterDialog.close());
  presenterPrev.addEventListener("click", () => movePresenter(-1));
  presenterNextButton.addEventListener("click", () => movePresenter(1));
  presenterDialog.addEventListener("keydown", handlePresenterKeydown);
  presenterDialog.addEventListener("close", () => {
    stopPresenterTimer();
    state.presenter = null;
    const target = state.presenterReturn;
    state.presenterReturn = null;
    if (target && target.isConnected && typeof target.focus === "function") target.focus();
  });

  /* ------------------------------------------------------------------ 登录 */

  function showLogin() {
    loginOverlay.hidden = false;
    loginError.hidden = true;
    loginError.textContent = "";
    window.setTimeout(() => loginUser.focus(), 30);
  }

  function hideLogin() {
    loginOverlay.hidden = true;
  }

  async function checkSession() {
    try {
      const response = await fetch("/api/session", { cache: "no-store" });
      if (!response.ok) return null;
      const data = await response.json();
      state.auth = Boolean(data.auth);
      state.user = data.user || null;
      logoutButton.hidden = !(state.auth && state.user);
      if (state.auth && !state.user) showLogin();
      else hideLogin();
      return data;
    } catch {
      return null;
    }
  }

  async function submitLogin(event) {
    event.preventDefault();
    const username = loginUser.value.trim();
    const password = loginPass.value;
    if (!username || !password) {
      loginError.textContent = t("login.empty");
      loginError.hidden = false;
      return;
    }
    loginButton.disabled = true;
    loginError.hidden = true;
    try {
      const response = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (!response.ok) throw new Error(await readError(response));
      const data = await response.json();
      state.auth = Boolean(data.auth);
      state.user = data.user || null;
      logoutButton.hidden = !state.user;
      loginPass.value = "";
      hideLogin();
      if (state.projectId) await fetchProject();
      loadRecent();
    } catch (error) {
      loginError.textContent = error.message || t("login.failed");
      loginError.hidden = false;
    } finally {
      loginButton.disabled = false;
    }
  }

  async function doLogout() {
    try {
      await fetch("/api/logout", { method: "POST" });
    } catch {
      /* 网络失败也要退到登录页 */
    }
    state.auth = true;
    state.user = null;
    logoutButton.hidden = true;
    state.recentKey = "";
    recentList.innerHTML = "";
    recentPanel.hidden = true;
    resetProject();
    showLogin();
  }

  /* ------------------------------------------------------------------ 启动 */

  (async () => {
    // 先把词条读进来再渲染，避免首屏闪出未翻译的键名。
    await setLang(preferredLang(), { persist: false });
    const session = await checkSession();
    if (session && session.auth && !session.user) {
      syncWriterCapabilities();
      render({ stage: "draft" });
      return;
    }
    syncWriterCapabilities();
    updatePaperSelection();
    setSourceCollapsed(Boolean(state.projectId));
    loadRecent();
    loadTemplates();
    render({ stage: "draft" });
    if (queryProject && !PROJECT_PATTERN.test(queryProject)) {
      // 链接里的项目编号不合法：改用本地记住的项目，并把地址栏改回可用状态。
      showNotice(
        state.projectId
          ? t("error.invalid_project_with_recent")
          : t("error.invalid_project"),
      );
      history.replaceState(
        {},
        "",
        state.projectId ? `?project=${state.projectId}` : window.location.pathname,
      );
    }
    if (state.projectId) fetchProject();
  })();
})();
