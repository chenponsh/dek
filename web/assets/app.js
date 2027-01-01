(() => {
  // Column widths a user drags to: 48px at least, and whatever was stored must still be sane.
  const MIN_COLUMN_WIDTH = 48;
  const MAX_COLUMN_WIDTH = 2000;
  const clampColumnWidth = value => Math.min(MAX_COLUMN_WIDTH, Math.max(MIN_COLUMN_WIDTH, Math.round(Number(value)) || MIN_COLUMN_WIDTH));
  function readStoredWidths(text, count) {
    try {
      const widths = JSON.parse(text);
      if (Array.isArray(widths) && widths.length === count && widths.every(n => Number.isFinite(n) && n >= MIN_COLUMN_WIDTH && n <= MAX_COLUMN_WIDTH)) return widths;
    } catch (error) { /* nothing usable stored */ }
    return null;
  }
  if (typeof document === "undefined") {
    if (typeof module === "object") module.exports = { clampColumnWidth, readStoredWidths, MIN_COLUMN_WIDTH, MAX_COLUMN_WIDTH };
    return;
  }

  const root = document.documentElement;
  const savedTheme = localStorage.getItem("dek-theme");
  if (savedTheme) root.dataset.theme = savedTheme;

  document.querySelector("#theme-toggle")?.addEventListener("click", () => {
    root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    localStorage.setItem("dek-theme", root.dataset.theme);
  });

  if (document.querySelector(".recent-filters, #home-app")) document.querySelector("main.document")?.classList.add("home-page");

  const sidebar = document.querySelector(".sidebar");
  document.querySelector("#menu-toggle")?.addEventListener("click", () => sidebar?.classList.toggle("open"));

  // Keep the candidate note's number and tags in step with the chosen path, the
  // way the server builds them for a suggested one (only those three keys change).
  function syncCandidateToPath(box, path) {
    const parts = /^wiki\/(.+)\/([^/]+)\.md$/.exec(path);
    if (!box || !parts) return;
    const segments = parts[1].split("/");
    const digits = (/-(\d+)$/.exec(parts[2]) || ["", ""])[1];
    const number = digits.replace(/^0+/, "") || digits;
    const tags = segments.map((_, index) => segments.slice(0, index + 1).join("/"));
    const tagPages = tags.map(tag => `  - "[[${tag.split("/").pop()}]]"`);
    const tagList = tags.map(tag => `  - "${tag}"`);
    const text = box.value.replace(/\r\n/g, "\n");
    const front = /^---\n([\s\S]*?)\n---(\n|$)/.exec(text);
    if (!front) return;
    const lines = front[1].split("\n");
    const out = [];
    for (let i = 0; i < lines.length;) {
      if (/^no:/.test(lines[i])) { out.push(`no: ${number}`); i += 1; }
      else if (/^(tag_pages|tags):/.test(lines[i])) {
        out.push(lines[i].startsWith("tag_pages") ? "tag_pages:" : "tags:", ...(lines[i].startsWith("tag_pages") ? tagPages : tagList));
        i += 1;
        while (i < lines.length && /^\s+- /.test(lines[i])) i += 1;
      } else { out.push(lines[i]); i += 1; }
    }
    box.value = "---\n" + out.join("\n") + "\n---" + front[2] + text.slice(front[0].length);
  }

  document.querySelectorAll(".wiki-path-input").forEach(input => {
    const list = input.nextElementSibling;
    if (!list) return;
    let options = [];
    try { options = JSON.parse(input.dataset.options || "[]"); } catch (_) { options = []; }
    let existingCategories = [];
    try { existingCategories = JSON.parse(input.dataset.existingCategories || "[]"); } catch (_) { existingCategories = []; }
    const knownCategories = new Set(existingCategories);
    const form = input.closest("form");
    const preview = form?.querySelector(".category-create-preview");
    const pathInfo = path => {
      const match = /^wiki\/(.+)\/([^/]+)\.md$/.exec(path.trim());
      if (!match) return null;
      const category = "wiki/" + match[1];
      return { category, name: match[1].split("/").pop() };
    };
    const updatePreview = () => {
      const target = pathInfo(input.value);
      const source = pathInfo(input.dataset.sourcePath || "");
      let message = "";
      if (target && source) {
        message = knownCategories.has(target.category)
          ? `将把该知识从“${source.name}”移动到“${target.name}”。发布后生效。`
          : `将新建分类“${target.name}”，并把该知识从“${source.name}”移动到新分类。发布后生效。`;
      } else if (target && !knownCategories.has(target.category)) {
        message = `将新建分类“${target.name}”，并在发布时创建第一条知识。`;
      }
      input.dataset.confirmMessage = message;
      if (preview) {
        preview.textContent = message;
        preview.hidden = !message;
      }
    };
    let active = -1;
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    const items = () => [...list.querySelectorAll(".combo-option")];
    const setActive = index => {
      const rows = items();
      active = rows.length ? (index + rows.length) % rows.length : -1;
      rows.forEach((row, i) => row.classList.toggle("active", i === active));
      if (active >= 0) {
        rows[active].scrollIntoView({ block: "nearest" });
        input.setAttribute("aria-activedescendant", rows[active].id);
      } else input.removeAttribute("aria-activedescendant");
    };
    const close = () => {
      list.classList.remove("open");
      input.setAttribute("aria-expanded", "false");
      setActive(-1);
    };
    const candidateBox = () => input.closest("form")?.querySelector('[name="candidate_markdown"]');
    const choose = row => { input.value = row.dataset.path; syncCandidateToPath(candidateBox(), input.value); updatePreview(); close(); };
    const render = () => {
      // Matching is by folder name only; each row shows the full suggested path.
      const query = input.value.trim().toLowerCase();
      const matches = query ? options.filter(([label]) => label.toLowerCase().includes(query)) : options;
      list.innerHTML = matches.slice(0, 30).map(([label, path], i) =>
        `<div class="combo-option" role="option" id="combo-opt-${i}" data-path="${escapeHtml(path)}" title="${escapeHtml(path)}"><span class="combo-path">${escapeHtml(path)}</span></div>`
      ).join("");
      list.classList.toggle("open", matches.length > 0);
      input.setAttribute("aria-expanded", matches.length > 0 ? "true" : "false");
      setActive(-1);
    };
    input.addEventListener("focus", render);
    // Typing a full path (say, changing the number at its end) updates the candidate too;
    // half-typed text that is not a wiki path leaves it alone.
    input.addEventListener("input", () => { render(); syncCandidateToPath(candidateBox(), input.value.trim()); updatePreview(); });
    input.addEventListener("change", () => { syncCandidateToPath(candidateBox(), input.value.trim()); updatePreview(); });
    input.addEventListener("blur", () => setTimeout(close, 150));
    input.addEventListener("keydown", event => {
      const open = list.classList.contains("open");
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (!open) render();
        setActive(active + (event.key === "ArrowDown" ? 1 : -1));
      } else if (event.key === "Enter") {
        // Never let Enter fall through to the form's default button (批准).
        event.preventDefault();
        const rows = items();
        if (open && active >= 0 && rows[active]) choose(rows[active]);
      } else if (event.key === "Escape" && open) {
        event.preventDefault();
        close();
      }
    });
    list.addEventListener("mousedown", event => {
      const option = event.target.closest(".combo-option");
      if (!option) return;
      event.preventDefault();
      choose(option);
    });
    // The system's suggested folders sit under the box as buttons.
    input.closest("form")?.addEventListener("click", event => {
      const chip = event.target.closest(".suggestion-chip");
      if (!chip) return;
      input.value = chip.dataset.path;
      syncCandidateToPath(candidateBox(), chip.dataset.path);
      updatePreview();
    });
    // A rough with no wiki_target suggestion of its own prefills this blank;
    // clicking 批准 without picking a folder first used to 400 server-side
    // with no visible reason (the response body deliberately never carries
    // the real one). Catch it here instead, before the round trip.
    if (form) {
      form.addEventListener("submit", event => {
        const moving = form.action.endsWith("/move-decision");
        if (event.submitter?.value !== "approve" && !moving) return;
        const approving = event.submitter?.value === "approve";
        const candidate = form.querySelector('[name="candidate_markdown"]');
        if (!input.value.trim() || (approving && !candidate?.value.trim())) {
          event.preventDefault();
          alert(moving ? "请先选择要移动到的分类。" : "批准前请先在“知识库分类”栏搜索并选择一个具体分类。");
          input.focus();
          return;
        }
        const message = input.dataset.confirmMessage;
        if (message && !window.confirm(message + "\n\n确认提交审核决定吗？")) {
          event.preventDefault();
        }
      });
    }
    updatePreview();
  });

  document.querySelectorAll("tr[data-href]").forEach(row => {
    row.addEventListener("click", event => {
      if (event.target.closest("a, button, input, textarea, select")) return;
      const target = row.dataset.href;
      if (target) location.href = target;
    });
  });

  // Rows-per-page box on the review list: clamp to 5-100 (empty means 15) and
  // reload the list when the value changes.
  document.querySelectorAll("form.page-size").forEach(form => {
    const input = form.querySelector('input[name="page_size"]');
    if (!input) return;
    const normalise = () => {
      const parsed = parseInt(input.value, 10);
      input.value = Number.isFinite(parsed) ? Math.min(100, Math.max(5, parsed)) : 15;
    };
    form.addEventListener("submit", normalise);
    input.addEventListener("change", () => {
      normalise();
      if (input.value !== input.defaultValue) form.requestSubmit();
    });
  });

  const SIDEBAR_KEY = "dek-sidebar-width";
  const DEFAULT_SIDEBAR_W = 280;
  const MIN_SIDEBAR_W = 200;
  const drawerMode = window.matchMedia("(max-width: 760px)");
  const maxSidebarW = () => Math.max(MIN_SIDEBAR_W, Math.floor(window.innerWidth * 0.5));
  const clampSidebarW = value => Math.min(maxSidebarW(), Math.max(MIN_SIDEBAR_W, Math.round(value)));
  const storedSidebarW = () => {
    try { return Number(localStorage.getItem(SIDEBAR_KEY)); } catch (error) { return 0; }
  };
  const showSidebarW = () => {
    // The drawer layout on narrow screens always uses the default width.
    const saved = storedSidebarW();
    if (!drawerMode.matches && saved >= MIN_SIDEBAR_W) root.style.setProperty("--sidebar-w", clampSidebarW(saved) + "px");
    else root.style.removeProperty("--sidebar-w");
  };
  showSidebarW();
  window.addEventListener("resize", showSidebarW);

  if (sidebar) {
    // Earlier pages carry a handle inside the scrolling sidebar, where the
    // scrollbar covered it and it scrolled out of view; use one fixed handle instead.
    document.querySelectorAll(".sidebar .sidebar-resize-handle").forEach(old => old.remove());
    const handle = document.createElement("div");
    handle.className = "sidebar-resize-handle";
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "vertical");
    handle.setAttribute("aria-label", "调整目录宽度（双击恢复默认）");
    document.body.appendChild(handle);
    handle.addEventListener("pointerdown", event => {
      if (event.button !== undefined && event.button !== 0) return;
      event.preventDefault();
      handle.classList.add("dragging");
      handle.setPointerCapture?.(event.pointerId);
      document.body.style.userSelect = "none";
      document.body.style.cursor = "col-resize";
      let width = clampSidebarW(event.clientX);
      const onMove = moveEvent => {
        width = clampSidebarW(moveEvent.clientX);
        root.style.setProperty("--sidebar-w", width + "px");
      };
      const onUp = () => {
        handle.classList.remove("dragging");
        document.body.style.userSelect = "";
        document.body.style.cursor = "";
        try { localStorage.setItem(SIDEBAR_KEY, String(width)); } catch (error) { /* storage unavailable */ }
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", onUp);
        document.removeEventListener("pointercancel", onUp);
      };
      document.addEventListener("pointermove", onMove);
      document.addEventListener("pointerup", onUp);
      document.addEventListener("pointercancel", onUp);
    });
    handle.addEventListener("dblclick", () => {
      try { localStorage.removeItem(SIDEBAR_KEY); } catch (error) { /* storage unavailable */ }
      showSidebarW();
    });
  }

  // A posting form (the review page's decision and trigger buttons): once submitted, grey the
  // buttons out with a spinner and ignore further clicks, so a slow answer is never asked for twice.
  document.querySelectorAll("form[method=post]").forEach(form => {
    form.addEventListener("submit", event => {
      if (form.dataset.busy === "1") { event.preventDefault(); return; }
      form.dataset.busy = "1";
      const buttons = [...form.querySelectorAll("button[type=submit]")];
      buttons.forEach(button => { button.classList.add("is-busy"); button.setAttribute("aria-busy", "true"); });
      const label = event.submitter?.dataset.busyLabel;
      if (label) event.submitter.textContent = label;
      // disabled only after the browser has read the form: a disabled button is not submitted
      setTimeout(() => buttons.forEach(button => { button.disabled = true; }), 0);
    });
  });
  window.addEventListener("pageshow", event => { if (event.persisted && document.querySelector("form[data-busy='1']")) location.reload(); });

  const userMenu = document.querySelector(".user-menu");
  const businessCapabilities = fetch("/review/capabilities", { credentials: "same-origin", cache: "no-store" })
    .then(response => response.ok ? response.json() : {})
    .catch(() => ({}));
  const showBusinessEntries = (root) => businessCapabilities.then(capabilities => {
    root.querySelectorAll("[data-business-capability]").forEach(entry => {
      entry.hidden = capabilities[entry.dataset.businessCapability] !== true;
    });
  });
  if (userMenu) {
    showBusinessEntries(userMenu);
    fetch(userMenu.dataset.authMe, { credentials: "same-origin", cache: "no-store" })
      .then(response => response.ok ? response.json() : Promise.reject())
      .then(data => { document.querySelector("#user-name").textContent = data.display_name || "登录信息不可用"; })
      .catch(() => { document.querySelector("#user-name").textContent = "登录信息不可用"; });
  }

  const chatLauncher = document.querySelector("#chat-launcher");
  const chatPanel = document.querySelector("#chat-panel");
  const chatForm = document.querySelector("#chat-form");
  const chatInput = document.querySelector("#chat-input");
  const chatMessages = document.querySelector("#chat-messages");
  const chatSend = document.querySelector("#chat-send");
  const chatUpload = document.querySelector("#chat-upload");
  const chatFile = document.querySelector("#chat-file");
  const chatDocuments = document.querySelector("#chat-documents");
  const chatDocumentList = document.querySelector("#chat-document-list");
  const chatHint = document.querySelector("#chat-input-hint");
  let personalDocuments = [];
  let canManageDocuments = false;
  const setChatOpen = open => {
    if (!chatPanel || !chatLauncher) return;
    chatPanel.hidden = !open;
    chatLauncher.hidden = open;
    chatLauncher.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) chatInput?.focus();
  };
  chatLauncher?.addEventListener("click", () => setChatOpen(chatPanel?.hidden !== false));
  document.querySelector("#chat-close")?.addEventListener("click", () => setChatOpen(false));
  const formatDocumentSize = bytes => bytes < 1024 * 1024 ? Math.max(1, Math.round(bytes / 1024)) + " KB" : (bytes / 1024 / 1024).toFixed(1) + " MB";
  const renderDocuments = () => {
    if (!chatDocumentList || !chatDocuments) return;
    chatDocumentList.replaceChildren();
    chatDocuments.hidden = personalDocuments.length === 0;
    personalDocuments.forEach(documentValue => {
      const row = document.createElement("div"); row.className = "chat-document";
      const label = document.createElement("div"); label.className = "chat-document-name";
      const name = document.createElement("span"); name.textContent = documentValue.name;
      const size = document.createElement("small"); size.textContent = formatDocumentSize(documentValue.size);
      label.append(name, size);
      const view = document.createElement("a"); view.textContent = "查看"; view.target = "_blank"; view.rel = "noreferrer";
      view.href = "/api/documents/" + encodeURIComponent(documentValue.id) + "/download";
      const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "移除"; remove.setAttribute("aria-label", "移除 " + documentValue.name);
      remove.addEventListener("click", async () => {
        remove.disabled = true;
        try {
          const response = await fetch("/api/documents/" + encodeURIComponent(documentValue.id), { method: "DELETE", credentials: "same-origin", headers: { "X-Requested-With": "DEK" } });
          if (!response.ok) throw new Error((await response.text()).trim() || "移除失败");
          personalDocuments = personalDocuments.filter(item => item.id !== documentValue.id); renderDocuments();
        } catch (error) { chatHint.textContent = error.message || "移除失败，请稍后重试。"; remove.disabled = false; }
      });
      row.append(label, view); if (canManageDocuments) row.append(remove); chatDocumentList.append(row);
    });
  };
  fetch("/api/documents", { credentials: "same-origin", cache: "no-store" })
    .then(response => response.ok ? response.json() : Promise.reject())
    .then(data => { if (data.enabled) { canManageDocuments = Boolean(data.can_upload); chatUpload.hidden = !canManageDocuments; personalDocuments = data.documents || []; renderDocuments(); } })
    .catch(() => {});
  chatUpload?.addEventListener("click", () => chatFile?.click());
  chatFile?.addEventListener("change", async () => {
    const file = chatFile.files?.[0]; if (!file) return;
    chatUpload.disabled = true; chatHint.textContent = "正在上传并解析…";
    try {
      const response = await fetch("/api/documents", { method: "POST", credentials: "same-origin", body: file,
        headers: { "Content-Type": file.type || "application/octet-stream", "X-DEK-Filename": encodeURIComponent(file.name) } });
      if (!response.ok) throw new Error((await response.text()).trim() || "上传失败");
      const item = await response.json(); personalDocuments.push(item); renderDocuments();
      chatHint.textContent = "已上传“" + item.name + "” · 将自动参与 AI 问答";
    } catch (error) { chatHint.textContent = error.message || "上传失败，请稍后重试。"; }
    finally { chatUpload.disabled = false; chatFile.value = ""; }
  });

  const resourceApp = document.querySelector("#shared-resource-app");
  const resourceToolbar = document.querySelector("#shared-resource-toolbar");
  const resourceUpload = document.querySelector("#shared-resource-upload");
  const resourceFile = document.querySelector("#shared-resource-file");
  const resourceStatus = document.querySelector("#shared-resource-status");
  const resourceList = document.querySelector("#shared-resource-list");
  let sharedResources = [];
  let canUploadResources = false;
  const resourceDate = value => {
    if (!Number.isFinite(Number(value))) return "—";
    return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(Number(value) * 1000));
  };
  const resourceType = name => {
    const match = /\.([^.]+)$/.exec(String(name || ""));
    return match ? match[1].toUpperCase() : "文件";
  };
  const renderSharedResources = () => {
    if (!resourceApp || !resourceList || !resourceStatus) return;
    const query = (document.querySelector("#global-search")?.value || "").trim().toLocaleLowerCase();
    const visible = sharedResources.filter(item => !query || String(item.name || "").toLocaleLowerCase().includes(query));
    resourceList.replaceChildren();
    if (!visible.length) {
      const empty = document.createElement("div"); empty.className = "shared-resource-empty";
      empty.textContent = sharedResources.length ? "没有匹配的共享资源。" : "暂时还没有共享资源。";
      resourceList.append(empty);
    }
    visible.forEach(item => {
      const row = document.createElement("div"); row.className = "shared-resource-row";
      const file = document.createElement("div"); file.className = "shared-resource-file";
      const icon = document.createElement("span"); icon.className = "shared-resource-file-icon"; icon.textContent = resourceType(item.name);
      const details = document.createElement("div");
      const name = document.createElement("strong"); name.textContent = item.name;
      const meta = document.createElement("small"); meta.textContent = resourceType(item.name) + " · " + formatDocumentSize(item.size);
      details.append(name, meta); file.append(icon, details);
      const date = document.createElement("div"); date.className = "shared-resource-date"; date.textContent = resourceDate(item.created_at);
      const ai = document.createElement("div"); ai.className = "shared-resource-ai"; ai.textContent = "可用于 AI 问答";
      const actions = document.createElement("div"); actions.className = "shared-resource-actions";
      const href = "/api/documents/" + encodeURIComponent(item.id) + "/download";
      const view = document.createElement("a"); view.href = href; view.target = "_blank"; view.rel = "noreferrer"; view.textContent = "查看";
      const download = document.createElement("a"); download.href = href; download.download = item.name; download.textContent = "下载";
      actions.append(view, download);
      if (canUploadResources) {
        const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "删除";
        remove.addEventListener("click", async () => {
          if (!confirm("确定删除“" + item.name + "”吗？删除后将不再参与 AI 问答。")) return;
          remove.disabled = true;
          try {
            const response = await fetch("/api/documents/" + encodeURIComponent(item.id), { method: "DELETE", credentials: "same-origin", headers: { "X-Requested-With": "DEK" } });
            if (!response.ok) throw new Error((await response.text()).trim() || "删除失败");
            sharedResources = sharedResources.filter(value => value.id !== item.id);
            personalDocuments = personalDocuments.filter(value => value.id !== item.id);
            renderSharedResources(); renderDocuments();
          } catch (error) { resourceStatus.textContent = error.message || "删除失败，请稍后重试。"; remove.disabled = false; }
        });
        actions.append(remove);
      }
      row.append(file, date, ai, actions); resourceList.append(row);
    });
    resourceStatus.textContent = query ? `共 ${sharedResources.length} 个资源，当前显示 ${visible.length} 个` : `共 ${sharedResources.length} 个资源`;
  };
  const loadSharedResources = async () => {
    if (!resourceApp) return;
    try {
      const response = await fetch("/api/documents", { credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw new Error("共享资源暂时无法加载");
      const data = await response.json();
      sharedResources = Array.isArray(data.documents) ? data.documents : [];
      canUploadResources = Boolean(data.can_upload);
      if (resourceToolbar) resourceToolbar.hidden = !canUploadResources;
      renderSharedResources();
    } catch (error) { resourceStatus.textContent = error.message || "共享资源暂时无法加载。"; }
  };
  resourceUpload?.addEventListener("click", () => resourceFile?.click());
  resourceFile?.addEventListener("change", async () => {
    const file = resourceFile.files?.[0]; if (!file) return;
    resourceUpload.disabled = true; resourceStatus.textContent = "正在上传并解析“" + file.name + "”…";
    try {
      const response = await fetch("/api/documents", { method: "POST", credentials: "same-origin", body: file,
        headers: { "Content-Type": file.type || "application/octet-stream", "X-DEK-Filename": encodeURIComponent(file.name) } });
      if (!response.ok) throw new Error((await response.text()).trim() || "上传失败");
      const item = await response.json(); sharedResources.push(item); personalDocuments.push(item);
      renderSharedResources(); renderDocuments(); resourceStatus.textContent = "已上传“" + item.name + "”，将自动参与 AI 问答。";
    } catch (error) { resourceStatus.textContent = error.message || "上传失败，请稍后重试。"; }
    finally { resourceUpload.disabled = false; resourceFile.value = ""; }
  });
  loadSharedResources();
  const appendChatInline = (parent, text) => {
    const pattern = /(\*\*[^*]+\*\*|\[[^\]]+\]\(https?:\/\/[^)\s]+\)|https?:\/\/[^\s（）()。，；]+)/g;
    let offset = 0;
    for (const match of text.matchAll(pattern)) {
      if (match.index > offset) parent.append(document.createTextNode(text.slice(offset, match.index)));
      const token = match[0];
      if (token.startsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = token.slice(2, -2);
        parent.append(strong);
      } else {
        const markdown = /^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/.exec(token);
        const anchor = document.createElement("a");
        anchor.href = markdown ? markdown[2] : token;
        anchor.textContent = markdown ? markdown[1] : token;
        anchor.target = "_blank";
        anchor.rel = "noreferrer";
        parent.append(anchor);
      }
      offset = match.index + token.length;
    }
    if (offset < text.length) parent.append(document.createTextNode(text.slice(offset)));
  };
  const renderAssistantContent = (node, text) => {
    node.replaceChildren();
    String(text || "").replace(/\r\n/g, "\n").split("\n").forEach(line => {
      const trimmed = line.trim();
      if (!trimmed) return;
      if (/^共享资源[：:]/.test(trimmed)) {
        const item = document.createElement("div");
        item.className = "chat-source";
        item.textContent = "补充参考 · " + trimmed;
        node.append(item);
        return;
      }
      const source = /^来源[：:]\s*(https?:\/\/[^\s（）()。，；]+)(.*)$/.exec(trimmed);
      if (source) {
        const item = document.createElement("div");
        item.className = "chat-source";
        const anchor = document.createElement("a");
        anchor.href = source[1]; anchor.target = "_blank"; anchor.rel = "noreferrer";
        const sourceName = source[2].trim().replace(/^[（(]\s*/, "").replace(/\s*[）)]$/, "");
        try { anchor.textContent = "来源：" + (sourceName || new URL(source[1]).hostname) + " ↗"; }
        catch (error) { anchor.textContent = "查看来源 ↗"; }
        item.append(anchor); node.append(item); return;
      }
      const heading = /^(#{2,4})\s+(.+)$/.exec(trimmed);
      if (heading) {
        const title = document.createElement(heading[1].length === 2 ? "h3" : "h4");
        appendChatInline(title, heading[2]); node.append(title); return;
      }
      const list = /^(\d+[.、]|[（(]\d+[）)]|[-*])\s*(.+)$/.exec(trimmed);
      if (list) {
        const item = document.createElement("div"); item.className = "chat-list-item";
        const marker = document.createElement("span"); marker.className = "chat-list-marker";
        marker.textContent = list[1].startsWith("-") || list[1] === "*" ? "•" : list[1];
        const content = document.createElement("div"); appendChatInline(content, list[2]);
        item.append(marker, content); node.append(item); return;
      }
      if (trimmed.startsWith(">")) {
        const quote = document.createElement("blockquote"); appendChatInline(quote, trimmed.slice(1).trim()); node.append(quote); return;
      }
      const paragraph = document.createElement("p"); appendChatInline(paragraph, trimmed); node.append(paragraph);
    });
  };
  const appendChatMessage = (role, text) => {
    const node = document.createElement("div");
    node.className = "chat-message " + role;
    if (role.includes("assistant") && !role.includes("pending") && !role.includes("error")) renderAssistantContent(node, text);
    else node.textContent = text;
    chatMessages.appendChild(node);
    chatMessages.scrollTop = chatMessages.scrollHeight;
    return node;
  };
  const loadChatHistory = async () => {
    if (!chatMessages || !chatInput) return;
    chatInput.disabled = true;
    if (chatHint) chatHint.textContent = "正在恢复聊天记录…";
    try {
      const response = await fetch("/api/chat/history", { credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw new Error("history unavailable");
      const data = await response.json();
      const messages = Array.isArray(data.messages) ? data.messages : [];
      if (messages.length) {
        chatMessages.replaceChildren();
        messages.forEach(item => {
          if ((item.role === "user" || item.role === "assistant") && typeof item.content === "string") {
            appendChatMessage(item.role, item.content);
          }
        });
      }
      if (chatHint) chatHint.textContent = "Enter 发送 · Shift+Enter 换行";
    } catch (error) {
      if (chatHint) chatHint.textContent = "历史记录暂时无法加载，仍可继续提问";
    } finally {
      chatInput.disabled = false;
      syncChatSend();
    }
  };
  const syncChatSend = () => { if (chatSend) chatSend.disabled = chatForm?.dataset.busy === "1" || !chatInput?.value.trim(); };
  const resizeChatInput = () => {
    if (!chatInput) return;
    chatInput.style.height = "auto";
    chatInput.style.height = Math.min(chatInput.scrollHeight, 120) + "px";
  };
  chatInput?.addEventListener("input", () => { syncChatSend(); resizeChatInput(); });
  syncChatSend();
  loadChatHistory();
  const submitChat = async () => {
    const message = chatInput?.value.trim();
    if (!message || chatForm?.dataset.busy === "1") return;
    appendChatMessage("user", message);
    chatInput.value = "";
    resizeChatInput();
    chatForm.dataset.busy = "1";
    chatInput.disabled = true;
    chatSend.disabled = true;
    const waiting = appendChatMessage("assistant pending", personalDocuments.length ? "正在查询已审核知识库和共享资源…" : "正在查询已审核知识库…");
    try {
      const response = await fetch("/api/chat", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message }),
      });
      if (!response.ok) {
        const plainText = (response.headers.get("Content-Type") || "").startsWith("text/plain");
        const detail = plainText ? (await response.text()).trim() : "";
        throw new Error(detail || "Kbot 暂时无法回答，请稍后重试。");
      }
      const data = await response.json();
      renderAssistantContent(waiting, data.answer || "Kbot 暂时没有返回内容。");
      waiting.classList.remove("pending");
    } catch (error) {
      waiting.textContent = error.message || "机器人暂时无法回答，请稍后重试。";
      waiting.classList.remove("pending");
      waiting.classList.add("error");
    } finally {
      chatForm.dataset.busy = "0";
      chatInput.disabled = false;
      syncChatSend();
      chatInput.focus();
    }
  };
  chatForm?.addEventListener("submit", event => { event.preventDefault(); submitChat(); });
  chatInput?.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); submitChat(); }
  });

  const sharedIndexCache = new Map();
  function loadSharedIndex(url) {
    const key = url.href;
    if (!sharedIndexCache.has(key)) {
      sharedIndexCache.set(key, fetch(url, { credentials: "same-origin", cache: "no-store" })
        .then(response => response.ok ? response.json() : Promise.reject())
        .catch(error => { sharedIndexCache.delete(key); throw error; }));
    }
    return sharedIndexCache.get(key);
  }

  const input = document.querySelector("#global-search");
  const searchButton = document.querySelector("#search-button");
  const searchStatus = document.querySelector("#search-status");
  const results = document.querySelector("#search-results");
  let docs = [];
  let indexReady = false;
  if (input) {
    if (resourceApp) {
      input.placeholder = "搜索共享资源…";
      searchButton.disabled = false;
      searchButton.textContent = "搜索";
      searchStatus.textContent = "";
      results.classList.remove("open");
      const runResourceSearch = () => {
        results.classList.remove("open");
        results.innerHTML = "";
        renderSharedResources();
      };
      input.addEventListener("input", runResourceSearch);
      searchButton?.addEventListener("click", runResourceSearch);
      input.addEventListener("keydown", event => {
        if (event.key === "Enter") { event.preventDefault(); runResourceSearch(); }
      });
    } else {
    const indexUrl = new URL(input.dataset.index, location.href);
    const loadIndex = () => {
      indexReady = false;
      searchButton.disabled = true;
      searchButton.textContent = "加载中…";
      searchStatus.textContent = "正在加载搜索索引…";
      return loadSharedIndex(indexUrl)
        .then(data => {
          docs = data;
          indexReady = true;
          searchButton.disabled = false;
          searchButton.textContent = "搜索";
          searchStatus.textContent = "";
          results.classList.remove("open");
        })
        .catch(() => {
          docs = [];
          searchButton.disabled = false;
          searchButton.textContent = "重试";
          searchStatus.textContent = "搜索索引加载失败";
          results.innerHTML = '<div class="result empty-result">搜索索引加载失败，请点击“重试”</div>';
          results.classList.add("open");
        });
    };
    loadIndex();
    const runSearch = () => {
      if (!indexReady) {
        loadIndex();
        return;
      }
      const query = input.value.trim();
      if (!query) {
        results.classList.remove("open");
        results.innerHTML = "";
        searchStatus.textContent = "请输入关键词";
        return;
      }
      searchStatus.textContent = "正在搜索…";
      const hits = DEKSearch.searchDocuments(docs, query, 30);
      results.innerHTML = hits.length
        ? `<div class="result-count">找到 ${hits.length} 条相关结果</div>${hits.map(doc => `<a class="result" href="${DEKSearch.resultUrl(doc, indexUrl)}"><strong>${DEKSearch.highlight(doc.title, query)}</strong><small>${doc.kind.toUpperCase()} · ${escapeHtml(doc.path)}</small><span class="result-snippet">${DEKSearch.highlight(DEKSearch.resultSnippet(doc, query), query)}</span></a>`).join("")}`
        : '<div class="result empty-result">没有找到相关内容，请尝试缩短关键词</div>';
      searchStatus.textContent = hits.length ? `搜索完成，共 ${hits.length} 条结果` : "搜索完成，没有结果";
      results.classList.add("open");
    };
    searchButton?.addEventListener("click", runSearch);
    input.addEventListener("keydown", event => {
      if (event.key === "Enter") {
        event.preventDefault();
        runSearch();
      }
    });
    }
  }

  const nav = document.querySelector("#nav-tree");
  if (nav) {
    const manifestUrl = new URL(nav.dataset.manifest, location.href);
    const current = nav.dataset.current || "";
    let savedOpen = [];
    try { savedOpen = JSON.parse(localStorage.getItem("dek-tree-open") || "[]"); } catch (_) { savedOpen = []; }
    const openPaths = new Set(savedOpen);

    function renderNode(node) {
      if (node.type === "document") {
        const active = node.path === current ? " active" : "";
        const href = new URL(node.url, manifestUrl).href;
        return `<a role="treeitem" class="tree-link${active}" href="${href}" title="${escapeHtml(node.name)}"><span class="tree-file-icon">◇</span><span class="tree-label">${escapeHtml(node.name)}</span></a>`;
      }
      const isRoot = node.path === "wiki" || node.path === "source";
      const isCurrentAncestor = current === node.path || current.startsWith(node.path + "/");
      const open = isRoot || isCurrentAncestor || openPaths.has(node.path);
      const label = node.path === "wiki" ? "正式知识" : node.path === "source" ? "来源材料" : node.name;
      return `<details class="tree-folder${isRoot ? " tree-root" : ""}" data-path="${escapeHtml(node.path)}" ${open ? "open" : ""}><summary role="treeitem"><span class="tree-chevron">›</span><span class="tree-folder-icon">▱</span><span class="tree-label">${escapeHtml(label)}</span><span class="tree-count">${node.count}</span></summary><div role="group">${node.children.map(child => renderNode(child)).join("")}</div></details>`;
    }

    fetch(manifestUrl).then(response => response.json()).then(({ tree }) => {
      const homeActive = current === "首页.md" ? " active" : "";
      const homeHref = new URL("index.html", manifestUrl).href;
      const homeLink = `<a role="treeitem" class="tree-link home-link${homeActive}" href="${homeHref}"><span class="tree-file-icon">⌂</span><span class="tree-label">首页</span></a>`;
      // Reviewer-only entries (the server refuses anyone else) follow the home link.
      const sourcesLink = `<a hidden data-business-capability="sources" role="treeitem" class="tree-link sources-link${current === "review:sources" ? " active" : ""}" href="/review/sources"><span class="tree-file-icon">▦</span><span class="tree-label">来源列表</span></a>`;
      const sourceRequestsLink = `<a hidden data-business-capability="add_source" role="treeitem" class="tree-link source-requests-link" href="/review/source-requests"><span class="tree-file-icon">＋</span><span class="tree-label">新增来源</span></a>`;
      const resourcesLink = `<a role="treeitem" class="tree-link resources-link${current === "shared-resources" ? " active" : ""}" href="/shared-resources"><span class="tree-file-icon">▤</span><span class="tree-label">共享资源</span></a>`;
      nav.innerHTML = homeLink + sourcesLink + sourceRequestsLink + `<div role="tree" aria-label="知识库目录">${tree.map(node => renderNode(node)).join("")}</div>` + resourcesLink;
      showBusinessEntries(nav);
      nav.querySelectorAll("details[data-path]").forEach(folder => {
        folder.addEventListener("toggle", () => {
          const path = folder.dataset.path;
          if (folder.open) openPaths.add(path); else openPaths.delete(path);
          localStorage.setItem("dek-tree-open", JSON.stringify([...openPaths]));
        });
      });
      nav.querySelector(".tree-link.active")?.scrollIntoView({ block: "center" });
    });
  }

  // ---- Resizable columns ----------------------------------------------------
  // Every table with a header row gets a drag handle on each header cell's right edge;
  // the home list (a grid, not a <table>) gets one on its 日期 and 内容 headers. Widths
  // are remembered per page and table; double-click a handle to go back to automatic.
  const storedWidths = key => { try { return localStorage.getItem(key); } catch (error) { return null; } };
  const storeWidths = (key, widths) => { try { localStorage.setItem(key, JSON.stringify(widths)); } catch (error) { /* storage unavailable */ } };
  const forgetWidths = key => { try { localStorage.removeItem(key); } catch (error) { /* storage unavailable */ } };

  function addHandle(cell, label, onDrag, onKey, onReset, onEnd) {
    const handle = document.createElement("span");
    handle.className = "col-resizer";
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "vertical");
    handle.setAttribute("aria-label", label);
    handle.title = label;
    handle.tabIndex = 0;
    handle.addEventListener("pointerdown", event => {
      if (event.button !== undefined && event.button !== 0) return;
      event.preventDefault();
      event.stopPropagation();
      const startX = event.clientX;
      const begin = onDrag();
      handle.classList.add("dragging");
      handle.setPointerCapture?.(event.pointerId);
      document.body.style.userSelect = "none";
      document.body.style.cursor = "col-resize";
      const move = moveEvent => begin(moveEvent.clientX - startX);
      const up = () => {
        handle.classList.remove("dragging");
        document.body.style.userSelect = "";
        document.body.style.cursor = "";
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        onEnd();
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", up);
    });
    handle.addEventListener("click", event => event.stopPropagation());
    handle.addEventListener("dblclick", event => { event.stopPropagation(); onReset(); });
    handle.addEventListener("keydown", event => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      onKey((event.key === "ArrowRight" ? 1 : -1) * (event.shiftKey ? 48 : 16));
    });
    cell.appendChild(handle);
  }

  function makeTableResizable(table, index) {
    const headRow = table.querySelector("thead tr");
    const heads = headRow ? [...headRow.children].filter(cell => cell.tagName === "TH") : [];
    if (heads.length < 2 || heads.some(cell => cell.colSpan > 1) || table.dataset.resizable) return;
    table.dataset.resizable = "1";
    if (!table.closest(".table-wrap, .table-scroll")) {
      const wrap = document.createElement("div");
      wrap.className = "table-scroll";
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table);
    }
    table.classList.add("resizable");
    let group = table.querySelector("colgroup");
    if (!group || group.children.length !== heads.length) {
      group?.remove();
      group = document.createElement("colgroup");
      heads.forEach(() => group.appendChild(document.createElement("col")));
      table.insertBefore(group, table.firstChild);
    }
    const cols = [...group.children];
    const key = `dek-cols:${location.pathname}:${index}:${heads.map(cell => cell.textContent.trim()).join("|")}`;
    let fixed = false;
    const widths = () => cols.map(col => parseFloat(col.style.width));
    const apply = list => {
      cols.forEach((col, i) => { col.style.width = list[i] + "px"; });
      table.style.tableLayout = "fixed";
      table.style.width = list.reduce((sum, width) => sum + width, 0) + "px";
      table.classList.add("fixed");
      fixed = true;
    };
    const freeze = () => { if (!fixed) apply(heads.map(cell => clampColumnWidth(cell.getBoundingClientRect().width))); };
    const setWidth = (i, width) => { const list = widths(); list[i] = clampColumnWidth(width); apply(list); };
    const saved = readStoredWidths(storedWidths(key), heads.length);
    if (saved) apply(saved);
    heads.forEach((cell, i) => addHandle(
      cell, "拖拽调整列宽（双击恢复自动）",
      () => { freeze(); const start = widths()[i]; return dx => setWidth(i, start + dx); },
      delta => { freeze(); setWidth(i, widths()[i] + delta); storeWidths(key, widths()); },
      () => {
        cols.forEach(col => { col.style.width = ""; });
        table.style.tableLayout = "";
        table.style.width = "";
        table.classList.remove("fixed");
        fixed = false;
        forgetWidths(key);
      },
      () => storeWidths(key, widths())
    ));
  }

  // The home list: 序号 is a fixed narrow column; 日期 and 路径 can be dragged; 内容 takes the rest.
  const HOME_INDEX_WIDTH = 52;
  function makeGridResizable(box) {
    const head = box?.querySelector(".recent-head");
    if (!head || head.dataset.resizable) return;
    head.dataset.resizable = "1";
    const spans = [...head.children];                    // 序号, 日期, 内容, 路径
    const key = "dek-cols:home-list";
    const setColumns = (first, last) => box.style.setProperty("--recent-cols", `${HOME_INDEX_WIDTH}px ${first}px minmax(0,1fr) ${last}px`);
    const current = () => [spans[1], spans[3]].map(cell => clampColumnWidth(cell.getBoundingClientRect().width));
    const room = (first, last) => head.clientWidth - HOME_INDEX_WIDTH - first - last >= 240;   // keep 内容 readable
    const saved = readStoredWidths(storedWidths(key), 2);
    if (saved && room(...saved)) setColumns(...saved);
    const move = (i, start, dx) => {
      const next = i === 0 ? [clampColumnWidth(start[0] + dx), start[1]] : [start[0], clampColumnWidth(start[1] - dx)];
      if (room(...next)) setColumns(...next);
    };
    spans.slice(1, 3).forEach((span, i) => addHandle(
      span, "拖拽调整列宽（双击恢复自动）",
      () => { const start = current(); return dx => move(i, start, dx); },
      delta => { move(i, current(), delta); storeWidths(key, current()); },
      () => { box.style.removeProperty("--recent-cols"); forgetWidths(key); },
      () => storeWidths(key, current())
    ));
  }

  document.querySelectorAll("table").forEach((table, index) => makeTableResizable(table, index));

  const homeApp = document.querySelector("#home-app");
  function initRecent(recentList) {
    const indexUrl = new URL(recentList.dataset.index, location.href);
    // Scripts are served from the installed code, but the page is only rebuilt by a
    // release: a page built before the nested sub-folder lists were dropped still
    // carries them, so drop them here rather than let them skew the counts.
    document.querySelectorAll(".card-subs").forEach(list => list.remove());
    const tabs = [...document.querySelectorAll(".recent-tab[data-days]")];
    const startInput = document.querySelector("#recent-start");
    const endInput = document.querySelector("#recent-end");
    let recentDocs = [];

    function isoDay(value) {
      const year = value.getFullYear();
      const month = String(value.getMonth() + 1).padStart(2, "0");
      const day = String(value.getDate()).padStart(2, "0");
      return `${year}-${month}-${day}`;
    }

    // The 无日期 tab lists the documents that carry no date; every other choice is a date range.
    let undatedOnly = false;

    // The list shows one page of `listDocs` at a time; choosing a filter starts again at page 1.
    const footer = document.querySelector("#recent-footer");
    let listDocs = [];
    let page = 1;
    let pageSize = DEKSearch.PAGE_SIZE;
    let mode = "0";   // what the list is of: "7" / "30" / "90" days, "0" for 全部, "undated", or "custom"
    let category = "";   // "" for every category, else the chosen card's path (say "wiki/03_药品核查")
    const cards = [...document.querySelectorAll(".folder-card-link")];
    const cardName = path => cards.find(card => card.dataset.path === path)?.querySelector("strong")?.textContent || path;

    // The page, and what it is a page of, live in the address bar (?page=3&range=90&size=40):
    // a refresh, the back button or a shared link lands on the same rows.
    const currentState = () => ({ range: mode, start: startInput?.value || "", end: endInput?.value || "", category, page, size: pageSize });
    function syncUrl(replace) {
      const url = location.pathname + DEKSearch.listStateToQuery(currentState()) + location.hash;
      if (url === location.pathname + location.search + location.hash) return;
      history[replace ? "replaceState" : "pushState"](null, "", url);
    }
    function goToPage(number) {
      page = number;
      renderPage();
      syncUrl();
      const table = document.querySelector(".recent-table");
      if (table && table.getBoundingClientRect().top < 0) table.scrollIntoView({ block: "start" });
    }

    function renderPage() {
      const pages = Math.max(1, Math.ceil(listDocs.length / pageSize));
      page = Math.min(Math.max(1, page), pages);
      if (!listDocs.length) {
        recentList.innerHTML = `<div class="muted">${undatedOnly ? "没有无日期的内容" : "该时间段内没有内容"}</div>`;
        if (footer) footer.hidden = true;
        return;
      }
      const firstNumber = (page - 1) * pageSize + 1;      // 序号 keeps counting across pages
      recentList.innerHTML = listDocs.slice((page - 1) * pageSize, page * pageSize).map((doc, offset) => {
        const href = DEKSearch.resultUrl(doc, indexUrl);
        // The whole path, wrapping at its slashes rather than cut off.
        const location = `${doc.kind.toUpperCase()} · ${doc.path}`;
        return `<a class="recent-item" href="${href}"><span class="recent-index">${firstNumber + offset}</span><span class="recent-date">${escapeHtml(doc.date || "")}</span><strong>${escapeHtml(doc.title)}</strong><small title="${escapeHtml(location)}">${escapeHtml(location).replace(/\//g, "/<wbr>")}</small></a>`;
      }).join("");
      if (footer) {
        footer.innerHTML = DEKSearch.pagerHtml(page, pages) + `<div class="list-tools">${DEKSearch.pageJumpHtml(pages)}${DEKSearch.pageSizeHtml(pageSize)}</div>`;
        footer.hidden = false;
      }
    }

    function renderRecentList(docs) {
      listDocs = docs;
      page = 1;
      renderPage();
    }

    footer?.addEventListener("click", event => {
      const link = event.target.closest("a[data-page]");
      if (!link) return;
      event.preventDefault();
      goToPage(Number(link.dataset.page));
    });
    footer?.addEventListener("change", event => {
      if (event.target.name !== "page_size") return;
      pageSize = DEKSearch.clampPageSize(event.target.value);
      page = 1;
      renderPage();
      syncUrl();
    });
    footer?.addEventListener("submit", event => {
      event.preventDefault();
      if (!event.target.classList.contains("page-jump")) return;
      const number = parseInt(event.target.elements.page_jump.value, 10);
      if (Number.isFinite(number)) goToPage(number);   // beyond either end lands on the first / last page
    });

    const customButton = document.querySelector("#recent-custom");
    const rangeBox = document.querySelector("#recent-range");
    const summary = document.querySelector("#recent-summary");

    function setCustomOpen(open) {
      if (rangeBox) rangeBox.hidden = !open;
      customButton?.classList.toggle("active", open);
      customButton?.setAttribute("aria-expanded", String(open));
    }

    // "全部" shows every card with its total. A chosen period, or 无日期, shows only
    // the categories that have something in it, with that count alone, and a
    // section with nothing says so. Documents without a date are outside any period.
    function updateCounts(start, end) {
      const filtered = Boolean(start || end || undatedOnly);
      document.querySelectorAll("[data-count-path]").forEach(element => {
        const total = Number(element.dataset.total);
        const path = element.dataset.countPath;
        const shown = undatedOnly ? DEKSearch.countUndated(recentDocs, path)
          : (filtered ? DEKSearch.countInRange(recentDocs, path, start, end) : total);
        const isSection = element.classList.contains("section-count");
        element.textContent = isSection ? String(shown) : (filtered ? `${shown} 篇` : `共 ${total} 篇`);
        const box = element.closest(".folder-card");
        // A chosen card stays even with nothing in the range, so it can be chosen off again.
        if (box) box.hidden = filtered && shown === 0 && box.querySelector(".folder-card-link")?.dataset.path !== category;
      });
      document.querySelectorAll(".home-section").forEach(section => {
        const anyCard = Boolean(section.querySelector(".folder-card:not([hidden])"));
        const grid = section.querySelector(".folder-grid");
        const empty = section.querySelector(".section-empty");
        if (grid) grid.hidden = !anyCard;
        if (empty) empty.hidden = anyCard;
      });
    }

    // Choosing a card selects that category as a filter on the list; choosing it again clears it.
    function markCategory() {
      cards.forEach(card => {
        const on = card.dataset.path === category;
        card.setAttribute("aria-pressed", String(on));
        card.closest(".folder-card")?.classList.toggle("selected", on);
      });
    }
    function chooseCategory(path) {
      category = category === path ? "" : path;
      renderRange();
      syncUrl();
    }
    cards.forEach(card => card.addEventListener("click", () => chooseCategory(card.dataset.path)));

    function renderRange() {
      const start = undatedOnly ? "" : (startInput?.value || "");
      const end = undatedOnly ? "" : (endInput?.value || "");
      // 全部 is everything: the dated ones newest first, then the ones with no date.
      const docs = undatedOnly ? DEKSearch.undatedDocuments(recentDocs)
        : (start || end) ? DEKSearch.recentDocumentsInRange(recentDocs, start, end)
        : [...DEKSearch.recentDocumentsInRange(recentDocs, "", ""), ...DEKSearch.undatedDocuments(recentDocs)];
      const shownDocs = category ? docs.filter(doc => DEKSearch.inCategory(doc, category)) : docs;
      renderRecentList(shownDocs);
      updateCounts(start, end);
      markCategory();
      if (summary) {
        const undated = recentDocs.filter(doc => !doc.date).length;
        if (category) {
          const scope = undatedOnly ? "无日期" : (start || end) ? `${start || "最早"} 至 ${end || "今天"}` : "全部";
          summary.textContent = `${category.startsWith("wiki") ? "Wiki" : "Source"} · ${cardName(category)}（${scope}）：共 ${shownDocs.length} 篇。 `;
          const clear = document.createElement("button");
          clear.type = "button";
          clear.className = "link-button";
          clear.textContent = "取消选择分类";
          clear.addEventListener("click", () => chooseCategory(category));
          summary.appendChild(clear);
          return;
        }
        summary.textContent = undatedOnly
          ? `无日期的内容共 ${docs.length} 篇。上方只显示含有无日期内容的分类，数字为无日期的篇数。`
          : (start || end)
            ? `${start || "最早"} 至 ${end || "今天"}：共 ${docs.length} 篇。上方只显示该时段内有内容的分类，数字为该时段的篇数。`
            : `全部 ${recentDocs.length} 篇` + (undated ? `，其中 ${undated} 篇无日期，排在列表最后；也可点“无日期”单独查看。` : "。");
      }
    }

    // `days` is a number of days, 0 for 全部, or "undated" for 无日期.
    function applyDays(days) {
      setCustomOpen(false);
      undatedOnly = days === "undated";
      mode = String(days);
      tabs.forEach(tab => tab.classList.toggle("active", tab.dataset.days === String(days)));
      if (!startInput || !endInput) return;
      if (undatedOnly || Number(days) === 0) {
        startInput.value = "";
        endInput.value = "";
      } else {
        const end = new Date();
        const start = new Date(end.getTime() - (Number(days) - 1) * 86400000);
        endInput.value = isoDay(end);
        startInput.value = isoDay(start);
      }
      renderRange();
    }

    // Show what the address bar says: the range, the page size and the page (clamped to what exists).
    function restoreFromUrl(initial) {
      const state = DEKSearch.listStateFromQuery(location.search);
      pageSize = state.size;
      category = cards.some(card => card.dataset.path === state.category) ? state.category : "";
      if (state.range === "custom") {
        undatedOnly = false;
        mode = "custom";
        tabs.forEach(tab => tab.classList.remove("active"));
        setCustomOpen(true);
        if (startInput) startInput.value = state.start;
        if (endInput) endInput.value = state.end;
        renderRange();
      } else {
        applyDays(state.range === "undated" ? "undated" : Number(state.range));
      }
      page = state.page;
      renderPage();
      if (initial) syncUrl(true);   // tidy an out-of-range page number without adding a history entry
    }
    window.addEventListener("popstate", () => { if (recentDocs.length) restoreFromUrl(false); });

    function loadRecent() {
      recentList.innerHTML = '<div class="muted">正在加载信息速览…</div>';
      loadSharedIndex(indexUrl)
        .then(data => { recentDocs = data; restoreFromUrl(true); })
        .catch(() => {
          recentList.innerHTML = '<div class="muted">信息速览加载失败，<button type="button" id="recent-retry">点击重试</button></div>';
          document.querySelector("#recent-retry")?.addEventListener("click", loadRecent);
        });
    }
    loadRecent();

    tabs.forEach(tab => tab.addEventListener("click", () => {
      applyDays(tab.dataset.days === "undated" ? "undated" : Number(tab.dataset.days));
      syncUrl();
    }));
    customButton?.addEventListener("click", () => {
      const open = rangeBox?.hidden !== false;
      undatedOnly = false;
      tabs.forEach(tab => tab.classList.remove("active"));
      setCustomOpen(open);
      if (open) mode = "custom"; else applyDays(0);
      syncUrl();
    });
    [startInput, endInput].forEach(field => field?.addEventListener("change", () => {
      undatedOnly = false;
      mode = "custom";
      tabs.forEach(tab => tab.classList.remove("active"));
      setCustomOpen(true);
      renderRange();
      syncUrl();
    }));
  }

  if (homeApp) {
    // The page comes from installed code; the release supplies only manifest.json.
    const manifestUrl = new URL(homeApp.dataset.manifest, location.href);
    const loadHome = () => {
      homeApp.textContent = "正在加载首页…";
      fetch(manifestUrl, { credentials: "same-origin", cache: "no-store" })
        .then(response => response.ok ? response.json() : Promise.reject())
        .then(({ tree }) => {
          homeApp.innerHTML = DEKSearch.homeHtml(tree, { indexPath: homeApp.dataset.index });
          initRecent(document.querySelector("#recent-list"));
          makeGridResizable(document.querySelector(".recent-table"));
        })
        .catch(() => {
          homeApp.innerHTML = '<div class="muted">首页加载失败，<button type="button" id="home-retry">点击重试</button></div>';
          document.querySelector("#home-retry")?.addEventListener("click", loadHome);
        });
    };
    loadHome();
  } else {
    // A page built by an older release still carries its own home markup.
    const legacyRecent = document.querySelector("#recent-list");
    if (legacyRecent) initRecent(legacyRecent);
  }

  document.addEventListener("click", event => {
    if (!event.target.closest(".search-wrap")) results?.classList.remove("open");
  });

  // The review list exposes these markers only while a background job is
  // running. Reloading the list keeps server-owned progress current and
  // automatically shows the result, without disturbing an open detail form.
  if (document.querySelector("[data-ingest-progress], [data-publish-progress]")) {
    window.setTimeout(() => window.location.reload(), 3000);
  }

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, character => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    })[character]);
  }
})();
