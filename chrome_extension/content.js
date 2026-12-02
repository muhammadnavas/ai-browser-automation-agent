/**
 * chrome_extension/content.js
 * ----------------------------
 * Content script injected into web pages by the AI Browser Automation Extension.
 * Handles:
 *  1. Structured DOM Inspection & Form Discovery (compatible with AIAgentPlanner)
 *  2. Visual element badge overlays
 *  3. Action Execution (click, fill, type, select, check, radio, scroll, extract, wait, press, focus)
 */

(function () {
  // Only treat the script as initialized after its message listener is
  // registered. Marking this at the top can permanently block recovery if a
  // page-specific error interrupts initialization before the listener exists.
  if (window.__AI_AGENT_CONTENT_SCRIPT_READY__) {
    return;
  }
  window.__AI_AGENT_CONTENT_SCRIPT_INITIALIZED__ = true;

  // Re-establish content script readiness when thawed from BFCache
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      window.__AI_AGENT_CONTENT_SCRIPT_READY__ = true;
    }
  });

  // ---------------------------------------------------------------------------
  // Helper: Label Resolution & CSS Selector Generation
  // ---------------------------------------------------------------------------

  function inferLabel(el) {
    if (!el) return "";

    // Accessible names can reference multiple nodes, not just one ID.
    const labelledBy = String(el.getAttribute("aria-labelledby") || "")
      .split(/\s+/).filter(Boolean)
      .map((id) => document.getElementById(id))
      .filter(Boolean)
      .map((node) => (node.innerText || node.textContent || "").trim())
      .filter(Boolean);
    if (labelledBy.length) return labelledBy.join(" ").replace(/\s+/g, " ").trim();

    const ariaLabel = el.getAttribute("aria-label");
    if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim();

    if (el.labels && el.labels.length) {
      const labels = Array.from(el.labels)
        .map((label) => (label.innerText || label.textContent || "").trim())
        .filter(Boolean);
      if (labels.length) return labels.join(" ").replace(/\s+/g, " ").trim();
    }

    const parentLabel = el.closest("label");
    if (parentLabel) {
      const clone = parentLabel.cloneNode(true);
      clone.querySelectorAll("input, select, textarea, button").forEach((child) => child.remove());
      const text = (clone.innerText || clone.textContent || "").trim();
      if (text) return text.replace(/\s+/g, " ");
    }

    const placeholder = el.getAttribute("placeholder");
    if (placeholder && placeholder.trim()) return placeholder.trim();

    const title = el.getAttribute("title");
    if (title && title.trim()) return title.trim();

    // Google Forms and similar custom forms often expose the question only
    // through a nearby card heading.
    const questionCard = el.closest('.Qr7Oae,[role="listitem"],[data-params]');
    if (questionCard) {
      const titleNode = questionCard.querySelector(
        '[role="heading"],.M7eMe,[class*="ItemTitle"],[class*="QuestionTitle"]'
      );
      const titleText = String(titleNode?.innerText || titleNode?.textContent || "")
        .replace(/\s+/g, " ").replace(/\s*\\*\s*$/, "").trim();
      if (titleText) return titleText;
    }

    if (el.tagName === "BUTTON" || el.tagName === "A" ||
        el.getAttribute("role") === "button" || el.getAttribute("role") === "link") {
      return String(el.innerText || el.textContent || el.value || "").replace(/\s+/g, " ").trim();
    }
    return "";
  }

  function uniqueSelector(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return "";
    if (el.id) {
      try {
        return `#${CSS.escape(el.id)}`;
      } catch (e) {
        return `#${el.id}`;
      }
    }
    const name = el.getAttribute("name");
    if (name) {
      try {
        return `${el.tagName.toLowerCase()}[name="${CSS.escape(name)}"]`;
      } catch (e) {}
    }

    // Prefer stable accessible attributes over long nth-of-type DOM paths.
    // Gmail and other SPAs frequently rerender containers, invalidating those paths.
    for (const attr of ["aria-label", "data-tooltip", "title", "data-testid", "data-test"]) {
      const value = el.getAttribute(attr);
      if (!value || !value.trim()) continue;
      const escaped = value.replace(/\\\\/g, "\\\\\\\\").replace(/"/g, '\\"');
      const stableSelector = `[${attr}="${escaped}"]`;
      try {
        if (document.querySelectorAll(stableSelector).length === 1) return stableSelector;
      } catch (e) {}
    }

    const testId = el.getAttribute("data-testid") || el.getAttribute("data-test");
    if (testId) {
      try {
        return `[data-testid="${CSS.escape(testId)}"]`;
      } catch (e) {}
    }

    let path = [];
    let cur = el;
    while (cur && cur.nodeType === Node.ELEMENT_NODE && cur.tagName !== "BODY" && cur.tagName !== "HTML") {
      let selector = cur.tagName.toLowerCase();
      if (cur.id) {
        try {
          selector += `#${CSS.escape(cur.id)}`;
          path.unshift(selector);
          break;
        } catch (e) {}
      }
      if (cur.className && typeof cur.className === "string") {
        const classes = cur.className
          .trim()
          .split(/\s+/)
          .filter((c) => c && !c.startsWith("ai-agent-") && !c.includes(":"));
        if (classes.length > 0) {
          try {
            selector += "." + classes.slice(0, 2).map(CSS.escape).join(".");
          } catch (e) {}
        }
      }
      let sibling = cur;
      let nth = 1;
      while ((sibling = sibling.previousElementSibling)) {
        if (sibling.tagName === cur.tagName) nth++;
      }
      if (nth > 1) selector += `:nth-of-type(${nth})`;
      path.unshift(selector);
      cur = cur.parentElement;
    }
    return path.length > 0 ? path.join(" > ") : el.tagName.toLowerCase();
  }

  // ---------------------------------------------------------------------------
  // DOM Inspection & Element Collection
  // ---------------------------------------------------------------------------

  function inspectPageDOM(showBadges) {
    // Keep this function synchronous so the chrome.runtime.onMessage port
    // does not need to stay open across microtask boundaries.
    // SPA stabilisation is handled by background.js post-navigate delay instead.
    return withLockShieldBypassed(() => _inspectPageDOMInternal(showBadges));
  }

  function _inspectPageDOMInternal(showBadges) {
    // 1. Remove old overlays
    document.querySelectorAll(".ai-agent-badge").forEach((e) => e.remove());

    const interactiveSelectors =
      "button, a, input, textarea, select, li, summary, " +
      '[role="button"], [role="link"], [role="checkbox"], [role="radio"], [role="switch"], ' +
      '[role="combobox"], [role="searchbox"], [role="menuitem"], [role="menuitemcheckbox"], ' +
      '[role="menuitemradio"], [role="tab"], [role="row"], [role="gridcell"], ' +
      '[role="treeitem"], [role="option"], [data-target="item"], c-wiz[data-target], [data-id], ' +
      '[contenteditable="true"], [tabindex]:not([tabindex="-1"])';

    const rawElements = Array.from(document.querySelectorAll(interactiveSelectors));

    // Sort interactive candidates once using cached geometry/menu metadata
    // to avoid O(N log N) repeated closest() and getBoundingClientRect() calls.
    const rankedElements = rawElements.map((el) => {
      const rect = el.getBoundingClientRect();
      const inMenu = el.closest?.('[role="menu"], [role="dialog"], [aria-modal="true"], .modal, ul.aqdrmf-E, [role="listbox"]') ? 1 : 0;
      const inView = rect.bottom > 0 && rect.top < window.innerHeight ? 1 : 0;
      return { el, rect, inMenu, inView };
    });
    rankedElements.sort((a, b) => {
      if (a.inMenu !== b.inMenu) return b.inMenu - a.inMenu;
      if (a.inView !== b.inView) return b.inView - a.inView;
      return Math.abs(a.rect.top) - Math.abs(b.rect.top);
    });
    // Bound work on pages with thousands of generic tabindex/data-id nodes.
    // A fresh inspection after scrolling promotes newly visible controls.
    if (rankedElements.length > 800) rankedElements.length = 800;

    const results = [];
    const pendingBadges = [];
    let index = 1;

    rankedElements.forEach(({ el, rect }) => {
      // Do not discard controls merely because they are below the fold or
      // above the current viewport. Scrollable pages are part of the same task.
      if (rect.width <= 0 || rect.height <= 0) return;
      const cs = window.getComputedStyle(el);
      if (cs.visibility === "hidden" || cs.display === "none" || cs.opacity === "0") {
        return;
      }

      const tag = el.tagName.toLowerCase();
      const text = (
        el.innerText ||
        el.textContent ||
        el.value ||
        el.placeholder ||
        el.alt ||
        el.getAttribute("aria-label") ||
        ""
      )
        .trim()
        .replace(/\s+/g, " ");

      const type = el.getAttribute("type") || tag;
      const elId = el.id ? "#" + el.id : "";
      const name = el.getAttribute("name") ? `[name="${el.getAttribute("name")}"]` : "";
      const labelText = inferLabel(el);
      const sel = uniqueSelector(el);

      if (showBadges) {
        const badge = document.createElement("div");
        badge.className = "ai-agent-badge";
        badge.innerText = index.toString();
        Object.assign(badge.style, {
          position: "absolute",
          left: `${window.scrollX + rect.left}px`,
          top: `${window.scrollY + rect.top}px`,
          backgroundColor: "#ff3366",
          color: "#ffffff",
          fontSize: "12px",
          fontWeight: "bold",
          padding: "2px 6px",
          borderRadius: "10px",
          zIndex: "2147483647",
          pointerEvents: "none",
          boxShadow: "0 2px 5px rgba(0,0,0,0.3)",
        });
        pendingBadges.push(badge);
      }

      // Store element index reference on DOM node
      el.dataset.aiElementIndex = index.toString();

      const midX = Math.round(rect.left + rect.width / 2);
      const midY = Math.round(rect.top + rect.height / 2);
      const inViewport = rect.bottom > 0 && rect.top < window.innerHeight &&
        rect.right > 0 && rect.left < window.innerWidth;
      const centerElement = inViewport ? document.elementFromPoint(
        Math.min(Math.max(midX, 0), Math.max(0, window.innerWidth - 1)),
        Math.min(Math.max(midY, 0), Math.max(0, window.innerHeight - 1))
      ) : null;
      const centerHit = Boolean(
        centerElement && (
          centerElement === el ||
          el.contains(centerElement) ||
          centerElement.id === "ai-agent-running-border" ||
          centerElement.id === "ai-agent-ui-lock" ||
          centerElement.classList?.contains("ai-agent-badge")
        )
      );
      const role = el.getAttribute("role") || (
        tag === "a" ? "link" :
        tag === "button" || (tag === "input" && ["button", "submit"].includes(type)) ? "button" :
        ["input", "textarea", "select"].includes(tag) ? "input" : null
      );
      const dpr = window.devicePixelRatio || 1;
      const borderX = Math.max(0, (window.outerWidth - window.innerWidth) / 2);
      const headerY = Math.max(0, window.outerHeight - window.innerHeight);
      const scrX = Math.round((window.screenX + borderX + midX) * dpr);
      const scrY = Math.round((window.screenY + headerY + midY) * dpr);

      results.push({
        index: index,
        tag: tag,
        type: type,
        role: role,
        text: text.substring(0, 160),
        label: labelText.substring(0, 160),
        accessible_name: getAccessibleName(el).substring(0, 200),
        aria_label: el.getAttribute("aria-label") || "",
        title: el.getAttribute("title") || "",
        in_viewport: inViewport,
        alt: el.getAttribute("alt") || "",
        id: elId,
        name: el.getAttribute("name") || "",
        selector: sel,
        checked: el.checked !== undefined ? el.checked : null,
        disabled: el.disabled || el.getAttribute("aria-disabled") === "true",
        visible: true,
        center_hit: centerHit,
        placeholder: el.placeholder || "",
        accept: el.getAttribute("accept") || "",
        href: el.href || "",
        value: (tag === "input" && (el.type === "password" || (el.getAttribute("autocomplete") || "").includes("password")))
          ? ""
          : (tag === "select" ? el.options[el.selectedIndex]?.value || "" : el.value || ""),
        rect: {
          x: Math.round(rect.left),
          y: Math.round(rect.top),
          width: Math.round(rect.width),
          height: Math.round(rect.height),
        },
        screen_x: scrX,
        screen_y: scrY,
      });

      index++;
    });

    if (showBadges && pendingBadges.length) {
      const frag = document.createDocumentFragment();
      pendingBadges.forEach((badge) => frag.appendChild(badge));
      document.body.appendChild(frag);
    }

    // 2. Collect visible page text for context (prioritizing toasts, alerts, and live regions)
    const pageTextParts = [];
    const seen = new Set();
    const addText = (el) => {
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) return;
      const t = (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ");
      if (t && t.length > 2 && t.length < 300 && !seen.has(t)) {
        seen.add(t);
        pageTextParts.push(t);
      }
    };

    // First scan toasts, notifications, status banners, alerts, and upload regions
    document
      .querySelectorAll('[role="alert"], [role="status"], [aria-live], .toast, .notification, .alert, [role="region"][aria-label*="upload" i], [class*="upload" i], [data-tooltip], [role="gridcell"]')
      .forEach(addText);

    // Then scan headings, labels, and structured text
    document
      .querySelectorAll("h1,h2,h3,h4,h5,h6,label,legend,p,[role=\"heading\"],[aria-label],[data-params]")
      .forEach(addText);

    // 3. Collect Google Forms or specific questionnaire items
    const formQuestions = [];
    document.querySelectorAll("[jsmodel],[data-params],[role=\"listitem\"]").forEach((container) => {
      const qEl = container.querySelector(
        '[role="heading"],[class*="freebirdFormviewerViewItemsItemItemTitle"],[class*="M7eMe"]'
      );
      if (qEl) {
        const qText = qEl.innerText?.trim();
        if (qText && !formQuestions.includes(qText)) formQuestions.push(qText);
      }
    });

    // 4. Form Fields structured collection
    function isFormFieldVisible(inp) {
      if (!inp || !inp.isConnected) return false;
      if (inp.hidden || String(inp.getAttribute("type") || "").toLowerCase() === "hidden") return false;
      if (inp.closest('[hidden], [aria-hidden="true"]')) return false;
      const st = window.getComputedStyle(inp);
      if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") <= 0) {
        return false;
      }
      const r = inp.getBoundingClientRect();
      if (r.width <= 1 || r.height <= 1) return false;
      // Exclude off-screen parked helper inputs (e.g. left: -9999px) while keeping below-the-fold controls.
      if (r.right <= -100 || r.bottom <= -100) return false;
      return true;
    }

    const formFields = [];
    const formInputs = Array.from(document.querySelectorAll("input, select, textarea"));
    formInputs.forEach((inp) => {
      const tag = inp.tagName.toLowerCase();
      let ftype = "text";
      if (tag === "select") ftype = "dropdown";
      else if (tag === "textarea") ftype = "textarea";
      else {
        const t = (inp.getAttribute("type") || "text").toLowerCase();
        if (["email", "password", "number", "tel", "checkbox", "radio", "file", "date", "search", "url", "hidden", "submit"].includes(t)) {
          ftype = t === "dropdown" ? "dropdown" : t;
        }
      }

      const options = [];
      if (tag === "select") {
        Array.from(inp.options || []).forEach((opt) => {
          options.push({
            value: opt.value,
            label: opt.text || opt.value,
            selected: opt.selected,
          });
        });
      }

      formFields.push({
        field_type: ftype,
        selector: uniqueSelector(inp),
        label: inferLabel(inp),
        name: inp.getAttribute("name") || null,
        field_id: inp.id || null,
        placeholder: inp.getAttribute("placeholder") || null,
        autocomplete: inp.getAttribute("autocomplete") || null,
        required: inp.required || inp.getAttribute("aria-required") === "true",
        disabled: inp.disabled || false,
        readonly: inp.readOnly || false,
        current_value: (ftype === "password" || (inp.getAttribute("autocomplete") || "").includes("password"))
          ? ""
          : (tag === "select" ? inp.options[inp.selectedIndex]?.value || "" : inp.value || (inp.checked ? "checked" : "")),
        options: options,
        visible: isFormFieldVisible(inp),
        aria_label: inp.getAttribute("aria-label") || null,
      });
    });

    const compactForms = {
      form_count: document.forms.length,
      fields: formFields
        .filter((f) => f.visible && !f.disabled)
        .map((f) => ({
          type: f.field_type,
          label: f.label,
          name: f.name,
          id: f.field_id,
          placeholder: f.placeholder,
          selector: f.selector,
          value: f.current_value,
        })),
    };

    // Preserve question-to-control relationships for custom form widgets
    // (notably Google Forms, which often renders radio/checkbox controls as
    // div[role=radio|checkbox] instead of native input elements).
    const formGroups = [];
    // Google Forms renders one question card per .Qr7Oae. Avoid walking
    // nested [data-params]/[role=listitem] wrappers: doing so duplicated
    // the same question and made parent group containers look like options.
    const questionCards = Array.from(document.querySelectorAll(".Qr7Oae"));
    questionCards.forEach((card) => {
      const controls = Array.from(card.querySelectorAll(
        'input[type="radio"],input[type="checkbox"],[role="radio"],[role="checkbox"]'
      )).filter((control) => {
        const rect = control.getBoundingClientRect();
        const style = window.getComputedStyle(control);
        return rect.width > 0 && rect.height > 0 &&
          style.display !== "none" && style.visibility !== "hidden";
      });
      if (!controls.length) return;

      const titleNode = card.querySelector(
        '[role="heading"],.M7eMe,[class*="ItemTitle"],[class*="QuestionTitle"]'
      );
      const question = String(
        titleNode?.innerText || titleNode?.textContent || ""
      ).trim().replace(/\s+/g, " ") ||
        String(card.innerText || "").trim().split("\n")[0].slice(0, 300);

      const mappedOptions = controls.map((control) => {
        const aria = String(control.getAttribute("aria-label") || "").trim();
        const responseMatch = aria.match(/^(.+?),\s*response for\s+(.+)$/i);
        const optionLabel = String(
          responseMatch?.[1]
          || control.getAttribute("data-value")
          || control.closest("label")?.innerText
          || control.innerText
          || control.textContent
          || getAccessibleName(control)
          || ""
        ).trim().replace(/\s+/g, " ");
        const rowLabel = responseMatch?.[2]?.trim() || "";
        return {
          label: optionLabel.slice(0, 180),
          row: rowLabel.slice(0, 180),
          value: control.getAttribute("data-value") || control.value || optionLabel,
          selected: control.getAttribute("aria-checked") === "true"
            || control.getAttribute("aria-selected") === "true"
            || Boolean(control.checked),
          selector: uniqueSelector(control),
          role: control.getAttribute("role") || control.type || "custom",
        };
      }).filter((option) => option.label);

      if (!mappedOptions.length) return;
      const type = controls.some((control) =>
        control.matches('input[type="checkbox"],[role="checkbox"]')
      ) ? "checkbox_group" : "radio_group";
      const rowGroups = new Map();
      mappedOptions.forEach((option) => {
        const key = option.row || question;
        if (!rowGroups.has(key)) rowGroups.set(key, []);
        rowGroups.get(key).push({
          label: option.label,
          value: option.value,
          selected: option.selected,
          selector: option.selector,
          role: option.role,
        });
      });

      for (const [row, options] of rowGroups.entries()) {
        // For grid questions, emit one independent radio group per row.
        // For ordinary radio/checkbox questions, retain the question label.
        const isGridRow = row !== question;
        formGroups.push({
          question: question.slice(0, 400),
          row: isGridRow ? row : "",
          type,
          required: card.querySelector('[aria-required="true"],[required]') !== null
            || /\*\s*$/.test(question),
          options,
        });
      }
    });

    return {
      title: document.title,
      url: window.location.href,
      elements: results.slice(0, 400),
      page_text: pageTextParts.slice(0, 150).join(" | "),
      form_questions: formQuestions,
      form_groups: formGroups.slice(0, 80),
      headings: Array.from(document.querySelectorAll("h1,h2,h3,[role=\"heading\"]"))
        .map((h) => h.innerText?.trim())
        .filter(Boolean)
        .slice(0, 10),
      viewport: {
        width: window.innerWidth,
        height: window.innerHeight,
        device_pixel_ratio: window.devicePixelRatio || 1,
        scroll_x: Math.round(window.scrollX),
        scroll_y: Math.round(window.scrollY),
      },
      visual_context: {
        active_dialogs: Array.from(document.querySelectorAll('[role="dialog"],[aria-modal="true"]'))
          .filter((el) => {
            const r = el.getBoundingClientRect();
            const st = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 && st.visibility !== "hidden" && st.display !== "none";
          })
          .slice(0, 8)
          .map((el) => ({
            role: el.getAttribute("role") || "dialog",
            label: el.getAttribute("aria-label") || el.innerText?.trim().slice(0, 160) || "",
            rect: (() => {
              const r = el.getBoundingClientRect();
              return { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) };
            })(),
          })),
        fixed_or_sticky_overlays: Array.from(document.querySelectorAll("body *")).slice(0, 2500)
          .filter((el) => {
            const st = window.getComputedStyle(el);
            if (st.position !== "fixed" && st.position !== "sticky") return false;
            const r = el.getBoundingClientRect();
            return r.width > 40 && r.height > 24 && r.bottom > 0 && r.top < window.innerHeight;
          })
          .slice(0, 12)
          .map((el) => ({
            tag: el.tagName.toLowerCase(),
            label: (el.getAttribute("aria-label") || el.innerText || "").trim().replace(/\s+/g, " ").slice(0, 90),
            z_index: window.getComputedStyle(el).zIndex,
          })),
      },
      // Include hidden file inputs separately: they are intentionally omitted
      // from the visible-element list, but their accept rules determine which
      // file the backend must select for the corresponding upload question.
      file_inputs: Array.from(document.querySelectorAll('input[type="file"]')).map((input) => {
        const question = input.closest('[role="listitem"], .Qr7Oae, [data-params], form, [role="dialog"]');
        return {
          accept: input.getAttribute("accept") || "",
          question_text: String(question?.innerText || question?.textContent || "").trim().replace(/\s+/g, " ").slice(0, 500),
          name: input.getAttribute("name") || "",
          multiple: Boolean(input.multiple),
        };
      }),
      form_fields: formFields,
      compact_forms: compactForms,
    };
  }

  function clearBadges() {
    document.querySelectorAll(".ai-agent-badge").forEach((e) => e.remove());
  }

  // ---------------------------------------------------------------------------
  // Action Execution Engine
  // ---------------------------------------------------------------------------

  function isVisibleActionTarget(el) {
    if (!el || !el.isConnected) return false;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 &&
      style.display !== "none" && style.visibility !== "hidden" &&
      style.opacity !== "0" && !el.disabled &&
      el.getAttribute("aria-disabled") !== "true";
  }

  function isCenterHitTarget(el) {
    if (!isVisibleActionTarget(el)) return false;
    return withLockShieldBypassed(() => {
      const rect = el.getBoundingClientRect();
      const x = Math.min(Math.max(rect.left + rect.width / 2, 0), Math.max(0, window.innerWidth - 1));
      const y = Math.min(Math.max(rect.top + rect.height / 2, 0), Math.max(0, window.innerHeight - 1));
      const hit = document.elementFromPoint(x, y);
      if (Boolean(hit && (hit === el || el.contains(hit) || hit.contains(el) || hit.id === "ai-agent-running-border" || hit.id === "ai-agent-ui-lock"))) return true;

      // Check additional hit points (e.g. left-center, right-center) in case center is overlayed by an icon or pseudo-element
      const points = [
        [rect.left + Math.min(20, rect.width / 4), rect.top + rect.height / 2],
        [rect.left + rect.width * 0.25, rect.top + rect.height / 2],
        [rect.left + rect.width * 0.75, rect.top + rect.height / 2],
      ];
      for (const [px, py] of points) {
        if (px >= 0 && px < window.innerWidth && py >= 0 && py < window.innerHeight) {
          const h = document.elementFromPoint(px, py);
          if (h && (h === el || el.contains(h) || h.contains(el) || h.id === "ai-agent-running-border" || h.id === "ai-agent-ui-lock")) return true;
        }
      }
      return false;
    });
  }

  function findGmailTarget(action) {
    if (location.hostname !== "mail.google.com") return null;
    const kind = String(action.action || "").toLowerCase();
    const context = [
      action.reasoning, action.label, action.field_label,
      action.text, action.selector
    ].filter(Boolean).join(" ").toLowerCase();

    if (kind === "click" && /compose/.test(context)) {
      // Gmail re-renders its toolbar frequently. Resolve Compose from the live
      // page instead of trusting an index/selector captured by an earlier scan.
      const candidates = [
        '[role="button"][gh="cm"]',
        '[gh="cm"]',
        '[role="button"][data-tooltip="Compose"]',
        '[data-tooltip="Compose"]',
        '[role="button"][aria-label="Compose"]',
        '[aria-label="Compose"]',
        'button[aria-label="Compose"]',
        '[role="button"][aria-label^="Compose "]',
        '[data-testid="compose"]'
      ];
      for (const selector of candidates) {
        const el = Array.from(document.querySelectorAll(selector)).find(isVisibleActionTarget);
        if (el) return el.closest('[role="button"],button') || el;
      }
      const byText = Array.from(document.querySelectorAll('button,[role="button"],[gh="cm"],.T-I'))
        .find((el) => isVisibleActionTarget(el) &&
          (el.innerText || el.getAttribute("aria-label") || el.getAttribute("data-tooltip") || "")
            .trim().toLowerCase() === "compose");
      if (byText) return byText;
      // Critical: do not fall through to a stale numeric element index. A
      // failed semantic lookup must fail safely rather than click another control.
      return null;
    }

    if (["fill", "type_text", "fill_field"].includes(kind)) {
      const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .M9'))
        .filter(isVisibleActionTarget);
      const dialog = dialogs[dialogs.length - 1] || document;
      const editable = (selectors) => {
        for (const selector of selectors) {
          const el = Array.from(dialog.querySelectorAll(selector)).find(isVisibleActionTarget);
          if (el) return el;
        }
        return null;
      };

      if (/recipient|\bto\b|email address/.test(context) || /[^\s@]+@[^\s@]+\.[^\s@]+/.test(String(action.text || ""))) {
        const recipient = editable([
          'input[name="to"]',
          'input[aria-label="To recipients"]',
          'input[aria-label^="To "]',
          'input[placeholder="Recipients"]',
          'input[peoplekit-id]'
        ]);
        if (recipient) return recipient;
      }
      if (/subject/.test(context)) {
        const subject = editable(['input[name="subjectbox"]', 'input[aria-label="Subject"]']);
        if (subject) return subject;
      }
      if (/message body|email body|body text|message content/.test(context)) {
        const body = editable([
          '[contenteditable="true"][aria-label*="Message Body"]',
          '[contenteditable="true"][g_editable="true"]',
          '[role="textbox"][contenteditable="true"]'
        ]);
        if (body) return body;
      }
    }
    return null;
  }

  function normalizeTargetText(value) {
    return String(value || "")
      .normalize("NFKC")
      .toLowerCase()
      .replace(/[＊*]/g, "")
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
  }

  function getAccessibleName(el) {
    if (!el) return "";
    const labelledBy = String(el.getAttribute("aria-labelledby") || "")
      .split(/\s+/).filter(Boolean)
      .map((id) => document.getElementById(id))
      .filter(Boolean)
      .map((node) => node.innerText || node.textContent || "")
      .join(" ");
    const labelText = el.labels
      ? Array.from(el.labels).map((label) => label.innerText || label.textContent || "").join(" ")
      : "";
    const questionCard = el.closest?.('.Qr7Oae,[role="listitem"],[data-params],[role="row"],[data-target="item"]') || null;
    const cardHeading = questionCard?.querySelector?.('[role="heading"],.M7eMe,[class*="ItemTitle"],[class*="QuestionTitle"]');
    const isGenericItemMenuBtn = /^(more actions|more info|more options)$/i.test(
      (el.getAttribute("aria-label") || el.innerText || "").trim()
    );
    const gridItem = isGenericItemMenuBtn
      ? (el.closest?.('[role="gridcell"][aria-label], [role="row"][data-id], [data-target="item"]') || null)
      : null;
    const driveItemLabel = (el !== gridItem && gridItem)
      ? (
          gridItem.querySelector?.('[data-tooltip]')?.getAttribute("data-tooltip")
          || gridItem.getAttribute("aria-label")
          || ""
        ).replace(/\s+Loading….*$/i, "").replace(/\s+More info.*$/i, "").trim()
      : "";
    return [
      el.getAttribute("aria-label"),
      isGenericItemMenuBtn && driveItemLabel ? `for ${driveItemLabel}` : "",
      labelledBy,
      labelText,
      inferLabel(el),
      cardHeading?.innerText || cardHeading?.textContent || "",
      el.getAttribute("placeholder"),
      el.getAttribute("title"),
      el.getAttribute("name"),
      el.getAttribute("data-tooltip"),
    ].filter(Boolean).join(" ").replace(/\s+/g, " ").trim();
  }

  function isVisibleActionTarget(el) {
    if (!el || !el.isConnected) return false;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 &&
      style.display !== "none" && style.visibility !== "hidden" &&
      style.opacity !== "0" && !el.disabled &&
      el.getAttribute("aria-disabled") !== "true";
  }

  function getActionableElement(el, actionKind) {
    if (!el) return null;
    const kind = String(actionKind || "").toLowerCase();
    if (["fill", "fill_field", "type_text", "select", "select_option", "check", "check_box", "uncheck", "radio_button"].includes(kind)) {
      const control = el.matches('input:not([type="hidden"]),textarea,select,[contenteditable="true"],[role="textbox"],[role="combobox"],[role="checkbox"],[role="radio"]')
        ? el
        : el.querySelector('input:not([type="hidden"]),textarea,select,[contenteditable="true"],[role="textbox"],[role="combobox"],[role="checkbox"],[role="radio"]');
      return control || el;
    }

    const actionableSelector = 'button,a,input[type="button"],input[type="submit"],[role="button"],[role="link"],[role="menuitem"],[role="option"],[role="gridcell"],[role="treeitem"],[data-target="item"],[role="row"],[tabindex]:not([tabindex="-1"])';
    if (el.matches(actionableSelector)) return el;
    const parent = el.closest(actionableSelector);
    if (parent) return parent;
    return el;
  }

  function getElementVisualCenter(element) {
    if (!element) return { x: 0, y: 0 };
    const rect = element.getBoundingClientRect();

    // Check if element has an inner visible text span, icon, or labeled child
    // that represents the actual visible core of the button/control.
    const textOrIcon = element.querySelector('span, svg, [class*="text" i], [class*="label" i], div');
    if (textOrIcon && isVisibleActionTarget(textOrIcon)) {
      const childRect = textOrIcon.getBoundingClientRect();
      if (childRect.width > 0 && childRect.height > 0 && childRect.width <= rect.width) {
        return {
          x: Math.round(childRect.left + childRect.width / 2),
          y: Math.round(childRect.top + childRect.height / 2),
        };
      }
    }

    return {
      x: Math.round(rect.left + rect.width / 2),
      y: Math.round(rect.top + rect.height / 2),
    };
  }

  function findBestSemanticMatch(candidates, wantedText, actionKind, fieldMode) {
    const wanted = normalizeTargetText(wantedText);
    if (!wanted) return { element: null, ambiguous: false, score: 0 };
    const wantedWords = wanted.split(" ").filter((word) => word.length > 1);
    const scored = [];
    const seen = new Set();

    for (const candidate of candidates) {
      if (!isVisibleActionTarget(candidate)) continue;
      const target = getActionableElement(candidate, actionKind);
      if (!target || !isVisibleActionTarget(target) || seen.has(target)) continue;
      seen.add(target);

      const name = normalizeTargetText(getAccessibleName(candidate));
      const targetName = normalizeTargetText(getAccessibleName(target));
      const visibleText = normalizeTargetText(candidate.innerText || candidate.textContent || "");
      const targetText = normalizeTargetText(target.innerText || target.textContent || "");
      const combined = [name, targetName, visibleText, targetText].filter(Boolean);
      let score = 0;

      if (combined.includes(wanted)) score = 100;
      else if (combined.some((value) => value.startsWith(wanted + " ") || value.startsWith(wanted + ","))) score = 92;
      else if (fieldMode && combined.some((value) => value.includes(wanted) || wanted.includes(value))) score = 84;
      else if (!fieldMode && combined.some((value) => value === wanted)) score = 100;
      else if (fieldMode && wantedWords.length > 0) {
        const bestOverlap = Math.max(0, ...combined.map((value) =>
          wantedWords.filter((word) => value.includes(word)).length / wantedWords.length
        ));
        if (bestOverlap === 1) score = 80;
      }

      if (score > 0) scored.push({ element: target, score });
    }

    if (!scored.length) return { element: null, ambiguous: false, score: 0 };
    const bestScore = Math.max(...scored.map((item) => item.score));
    const best = scored.filter((item) => item.score === bestScore);
    if (best.length !== 1) return { element: null, ambiguous: true, score: bestScore };
    return { element: best[0].element, ambiguous: false, score: bestScore };
  }

  // Google Drive uses a virtualized grid. The visible filename is often a
  // nested span inside a row, while the actual click target is the row itself.
  // Resolve by the live folder card/gridcell or row and collapse nested text matches.
  // Never resolve to a container row that holds multiple folders/files!
  function findGoogleDriveTarget(action, actionKind, wantedText) {
    if (!/drive\.google\.com$/i.test(location.hostname) || !wantedText) return null;

    const wanted = normalizeTargetText(wantedText);
    if (!wanted) return null;
    const selectors = [
      '[role="gridcell"]', '[role="treeitem"]', '[role="row"]',
      '[data-id]', '[data-tooltip]', '[aria-label]', '[title]',
      'button', 'a', '[role="button"]', '[role="link"]', 'span', 'div'
    ].join(",");
    const candidates = Array.from(document.querySelectorAll(selectors));
    const matches = new Map();

    for (const candidate of candidates) {
      if (!isVisibleActionTarget(candidate)) continue;
      const labelParts = [
        getAccessibleName(candidate),
        candidate.getAttribute("aria-label"),
        candidate.getAttribute("data-tooltip"),
        candidate.getAttribute("title"),
        candidate.innerText || candidate.textContent || ""
      ].filter(Boolean);
      const labels = labelParts.map(normalizeTargetText).filter(Boolean);

      // Exclude 3-dots "More actions" / "More info" / "Alt +" buttons when searching for folder/file
      const isMoreActionBtn = labels.some((l) =>
        l.includes("more action") || l.includes("more info") || l.includes("alt +")
      );
      if (isMoreActionBtn && !wanted.includes("more action") && !wanted.includes("more info")) {
        continue;
      }

      const exact = labels.some((label) =>
        label === wanted ||
        label === wanted + " folder" ||
        label.startsWith(wanted + " ")
      );
      if (!exact) continue;

      // In Google Drive, find the specific item card/cell, NOT a multi-item container row!
      let item = candidate.closest('[role="gridcell"],[role="treeitem"],[data-target="item"]');
      if (!item) {
        const potentialRow = candidate.closest('[role="row"]');
        if (potentialRow) {
          // If this row contains multiple gridcells, it is a container row (like Suggested folders on Home), NOT a single item!
          const cells = potentialRow.querySelectorAll('[role="gridcell"]');
          if (cells.length <= 1) {
            item = potentialRow;
          }
        }
      }
      if (!item) {
        item = candidate.closest('[data-id]') || candidate;
      }
      if (!isVisibleActionTarget(item)) continue;
      const actionable = getActionableElement(item, actionKind) || item;
      if (!isVisibleActionTarget(actionable)) continue;

      const key = item.getAttribute("data-id") ||
        item.getAttribute("data-row-id") ||
        item.getAttribute("aria-label") ||
        item.getAttribute("data-tooltip") ||
        normalizeTargetText(item.innerText || item.textContent || "");
      if (!key) continue;
      if (!matches.has(key)) matches.set(key, actionable);
    }

    if (matches.size === 1) return matches.values().next().value;
    if (matches.size > 1) {
      console.warn("AI Agent: multiple Google Drive rows match target", wanted, Array.from(matches.keys()).slice(0, 5));
      // Disambiguate:
      // 1. If one of them matches action.element_id, pick that
      if (action.element_id !== undefined && action.element_id !== null) {
        for (const el of matches.values()) {
          if (el.getAttribute("data-ai-element-index") === String(action.element_id) || el.closest(`[data-ai-element-index="${action.element_id}"]`) || el.querySelector(`[data-ai-element-index="${action.element_id}"]`)) {
            return el;
          }
        }
      }
      // 2. Prefer explicit folder cards/rows over generic text matches
      const folderCandidate = Array.from(matches.values()).find((el) => {
        const desc = ((el.getAttribute("aria-label") || "") + " " + (el.getAttribute("data-tooltip") || "")).toLowerCase();
        return desc.includes("folder");
      });
      if (folderCandidate) return folderCandidate;
      // 3. Return the first visible match from the main drive area
      return matches.values().next().value;
    }
    return null;
  }

  function findTargetElement(action) {
    const actionKind = String(action.action || "").toLowerCase();
    const isFieldAction = ["fill", "fill_field", "type_text", "select", "select_option"].includes(actionKind);
    const reasoning = String(action.reasoning || "");
    const quotedField = reasoning.match(/(?:the\s+)?['"“]([^'"”]+)['"”]\s+(?:field|question|input)/i);
    const describedField = reasoning.match(/(?:fill|enter|type|populate|update)\s+(?:in\s+)?(?:the\s+)?["'“]?([^"'”]+?)["'”]?\s+(?:field|question|input)\b/i);
    const fieldLabel = String(
      action.field_label || action.label ||
      (quotedField && quotedField[1]) ||
      (describedField && describedField[1]) || ""
    ).trim();

    // Form controls are grounded by their accessible name and nearest question
    // heading before any snapshot index or CSS selector is considered.
    if (isFieldAction && fieldLabel) {
      const controls = Array.from(document.querySelectorAll(
        'input:not([type="hidden"]),textarea,select,[contenteditable="true"],[role="textbox"],[role="combobox"]'
      )).filter(isVisibleActionTarget);
      const matches = findBestSemanticMatch(
        controls, fieldLabel, actionKind, true
      );
      if (matches.ambiguous) {
        console.warn("AI Agent: refusing ambiguous form-field match", { fieldLabel, score: matches.score });
        return null;
      }
      if (matches.element && matches.score >= 80) return matches.element;
    }

    // Preserve the Gmail-specific resolver for its virtualized compose controls.
    const gmailTarget = findGmailTarget(action);
    if (gmailTarget) return gmailTarget;

    const gmailClickContext = [
      action.reasoning, action.label, action.field_label, action.text,
      action.selector, action.goal
    ].filter(Boolean).join(" ").toLowerCase();
    if (
      location.hostname === "mail.google.com" &&
      actionKind === "click" &&
      /compose/.test(gmailClickContext)
    ) return null;

    // For text-targeted actions, rank semantic candidates and reject ties.
    // Never choose an arbitrary first match from a list of similarly named items.
    const textTarget = isFieldAction ? "" : String(action.text || action.select_label || "").trim();
    if (textTarget && ["click", "double_click", "right_click", "scroll_to", "focus"].includes(actionKind)) {
      // Google Drive virtualizes rows and nests the filename inside multiple
      // presentation elements. Resolve the unique live row before generic matching.
      const driveTarget = findGoogleDriveTarget(action, actionKind, textTarget);
      if (driveTarget) return driveTarget;

      const candidates = Array.from(document.querySelectorAll(
        'button,a,[role="button"],[role="link"],[role="menuitem"],[role="option"],[role="row"],[role="treeitem"],[data-target="item"],[data-id],[tabindex]:not([tabindex="-1"]),li,span,div'
      ));
      const match = findBestSemanticMatch(candidates, textTarget, actionKind, false);
      if (match.element && !match.ambiguous && match.score >= 92) return match.element;

      // A unique, explicit selector from the same live DOM snapshot is stronger
      // evidence than a broad text match. For example, "Submit" can be ambiguous
      // on a long form, while [aria-label="Submit"] uniquely identifies the
      // intended control. Verify the accessible name before accepting it.
      if (action.selector) {
        try {
          const selectorMatches = document.querySelectorAll(action.selector);
          if (selectorMatches.length === 1 && isVisibleActionTarget(selectorMatches[0])) {
            const candidate = getActionableElement(selectorMatches[0], actionKind);
            const candidateName = getAccessibleName(candidate) || candidate.innerText || candidate.textContent || "";
            if (!textTarget || String(candidateName).trim().toLowerCase() === textTarget.toLowerCase()) {
              return candidate;
            }
          }
        } catch (e) {}
      }

      if (match.ambiguous) {
        console.warn("AI Agent: refusing ambiguous text target without a unique explicit selector", { textTarget, score: match.score });
        return null;
      }
      // If text matching did not produce a unique >= 92 score match,
      // allow fallback to the planner's explicit element_id or selector if provided.
      if (action.element_id !== undefined && action.element_id !== null) {
        const byIndex = document.querySelector(`[data-ai-element-index="${action.element_id}"]`);
        if (isVisibleActionTarget(byIndex)) return getActionableElement(byIndex, actionKind);
      }
      if (action.selector) {
        try {
          const selMatches = document.querySelectorAll(action.selector);
          if (selMatches.length === 1 && isVisibleActionTarget(selMatches[0])) {
            return getActionableElement(selMatches[0], actionKind);
          }
        } catch (e) {}
      }
      return null;
    }

    // If the planner supplied a field label but it did not match a unique live
    // control, allow only a unique stable form-control locator. Never fall back
    // to a snapshot index for an unresolved semantic field intent.
    if (isFieldAction && fieldLabel) {
      const selector = String(action.selector || "");
      const stableSelector = selector.startsWith("#") ||
        /\[(?:name|data-testid|data-test|aria-label|placeholder)=/.test(selector);
      if (stableSelector) {
        try {
          const matches = document.querySelectorAll(selector);
          if (matches.length === 1 && isVisibleActionTarget(matches[0]) &&
              matches[0].matches('input:not([type="hidden"]),textarea,select,[contenteditable="true"],[role="textbox"],[role="combobox"]')) {
            return matches[0];
          }
        } catch (error) {}
      }
      return null;
    }

    // Numeric selectors are supported for planner compatibility, but are only
    // accepted when the current snapshot marker still points to a live element.
    const numericSelector = (typeof action.selector === "string" && /^\d+$/.test(action.selector.trim()))
      ? action.selector.trim()
      : (typeof action.selector === "number" ? String(action.selector) : null);
    if (numericSelector !== null) {
      const indexed = document.querySelector(`[data-ai-element-index="${numericSelector}"]`);
      if (isVisibleActionTarget(indexed)) return indexed;
    }

    if (action.element_id !== undefined && action.element_id !== null) {
      const byIndex = document.querySelector(`[data-ai-element-index="${action.element_id}"]`);
      if (isVisibleActionTarget(byIndex)) return byIndex;
    }

    // A CSS locator must resolve to exactly one live, visible element. querySelector
    // alone silently picks the first duplicate and can interact with the wrong row.
    if (action.selector && numericSelector === null) {
      try {
        const matches = document.querySelectorAll(action.selector);
        if (matches.length === 1 && isVisibleActionTarget(matches[0])) {
          return getActionableElement(matches[0], actionKind);
        }
        if (matches.length > 1) {
          console.warn("AI Agent: refusing non-unique CSS locator", action.selector, matches.length);
          return null;
        }
      } catch (error) {
        console.debug("AI Agent: invalid CSS locator", error);
      }

      // Google Forms card recovery is allowed only when the requested card
      // resolves to a single visible editable control.
      if (action.selector.includes(".Qr7Oae")) {
        const nthMatch = action.selector.match(/\.Qr7Oae(?::nth-of-type\((\d+)\))?/);
        if (nthMatch) {
          const cards = Array.from(document.querySelectorAll(".Qr7Oae"));
          const idx = nthMatch[1] ? parseInt(nthMatch[1], 10) - 1 : 0;
          if (cards[idx]) {
            const inputs = Array.from(cards[idx].querySelectorAll(
              'input:not([type="hidden"]),textarea,select,[contenteditable="true"]'
            )).filter(isVisibleActionTarget);
            if (inputs.length === 1) return inputs[0];
          }
        }
      }
    }

    if (action.target_selector) {
      try {
        const targets = document.querySelectorAll(action.target_selector);
        if (targets.length === 1 && isVisibleActionTarget(targets[0])) return targets[0];
      } catch (error) {}
    }

    if (action.radio_name) {
      try {
        const valSel = action.value ? `[value="${CSS.escape(String(action.value))}"]` : "";
        const radios = document.querySelectorAll(
          `input[type="radio"][name="${CSS.escape(String(action.radio_name))}"]${valSel}`
        );
        if (radios.length === 1 && isVisibleActionTarget(radios[0])) return radios[0];
      } catch (error) {}
    }

    return null;
  }

  function animateVirtualCursor(el) {
    if (!el) return;
    try {
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) return;
      const targetX = rect.left + rect.width / 2;
      const targetY = rect.top + rect.height / 2;

      document.querySelectorAll(".ai-virtual-cursor").forEach((c) => c.remove());

      const pointer = document.createElement("div");
      pointer.className = "ai-virtual-cursor";
      Object.assign(pointer.style, {
        position: "fixed",
        width: "22px",
        height: "22px",
        borderRadius: "50%",
        border: "2px solid #ffffff",
        backgroundColor: "rgba(66, 133, 244, 0.9)",
        boxShadow: "0 0 12px 2px rgba(66, 133, 244, 0.8)",
        zIndex: "2147483647",
        pointerEvents: "none",
        transform: "translate(-50%, -50%) scale(1)",
        transition: "all 0.35s cubic-bezier(0.25, 1, 0.5, 1)",
        left: (targetX - 35) + "px",
        top: (targetY - 35) + "px",
      });
      document.body.appendChild(pointer);

      requestAnimationFrame(() => {
        pointer.style.left = targetX + "px";
        pointer.style.top = targetY + "px";
        pointer.style.transform = "translate(-50%, -50%) scale(1.3)";
        setTimeout(() => {
          pointer.style.transform = "translate(-50%, -50%) scale(0.95)";
          setTimeout(() => {
            pointer.style.opacity = "0";
            setTimeout(() => pointer.remove(), 300);
          }, 350);
        }, 250);
      });
    } catch (e) {}
  }

  // ---------------------------------------------------------------------------
  // Upload Catalog Modal & File Injection
  // ---------------------------------------------------------------------------

  function matchesAcceptRule(fileName, fileType, acceptAttr) {
    if (!acceptAttr) return true;
    const ext = "." + fileName.split(".").pop().toLowerCase();
    const lowerType = (fileType || "").toLowerCase();
    return acceptAttr.split(",").map((s) => s.trim().toLowerCase()).some((rule) => {
      if (!rule) return true;
      if (rule.startsWith(".")) return ext === rule;
      if (rule.endsWith("/*")) return lowerType.startsWith(rule.slice(0, -1));
      return lowerType === rule;
    });
  }

  function attemptFileInjectionOnDocument(doc, bytes, fileName, fileType) {
    if (!doc || !bytes || bytes.length === 0) return null;
    try {
      const win = doc.defaultView || window;
      const winDT = win.DataTransfer || DataTransfer;
      const winFile = win.File || File;
      const winBlob = win.Blob || Blob;

      const fileInputs = Array.from(doc.querySelectorAll('input[type="file"]'));
      try {
        doc.querySelectorAll("*").forEach((el) => {
          if (el.shadowRoot) {
            el.shadowRoot.querySelectorAll('input[type="file"]').forEach((i) => fileInputs.push(i));
          }
        });
      } catch (e) {}

      // Scan accessible iframes for nested file inputs (e.g. Google Picker nested upload frames)
      try {
        doc.querySelectorAll("iframe").forEach((ifr) => {
          try {
            const ifrDoc = ifr.contentDocument;
            if (ifrDoc) {
              ifrDoc.querySelectorAll('input[type="file"]').forEach((i) => fileInputs.push(i));
            }
          } catch (_) {}
        });
      } catch (_) {}

      const uniqueInputs = Array.from(new Set(fileInputs));
      let compatibleInputs = uniqueInputs;
      if (uniqueInputs.length > 1) {
        const filtered = uniqueInputs.filter((inp) => matchesAcceptRule(fileName, fileType, inp.getAttribute("accept")));
        if (filtered.length > 0) compatibleInputs = filtered;
      }

      let selectedInput = null;
      for (const inp of compatibleInputs) {
        try {
          const localBlob = new winBlob([bytes], { type: fileType });
          const localFile = new winFile([localBlob], fileName, { type: fileType, lastModified: Date.now() });
          const localDt = new winDT();
          localDt.items.add(localFile);

          try {
            const nativeSetter = Object.getOwnPropertyDescriptor(
              (win.HTMLInputElement || HTMLInputElement).prototype, "files"
            )?.set;
            if (nativeSetter) {
              nativeSetter.call(inp, localDt.files);
            } else {
              inp.files = localDt.files;
            }
          } catch (_sErr) {
            inp.files = localDt.files;
          }

          inp.dispatchEvent(new Event("input", { bubbles: true, cancelable: true, composed: true }));
          inp.dispatchEvent(new Event("change", { bubbles: true, cancelable: true, composed: true }));

          if (inp.files && inp.files.length === 1 && inp.files[0].name === fileName) {
            selectedInput = inp;
            break;
          }
        } catch (e) {}
      }

      // Drag & Drop dispatch on dialog / body dropzones
      const dropTargets = [
        doc.querySelector('.picker-dialog'),
        doc.querySelector('[role="dialog"]'),
        doc.querySelector('[role="region"]'),
        doc.querySelector('.picker-content'),
        doc.querySelector('[role="main"]'),
        doc.querySelector("#drive-main-page"),
        doc.querySelector(".a-ec-Gd-V-s"),
        doc.querySelector(".a-b-r-a"),
        doc.querySelector(".picker-frame"),
        doc.querySelector("c-wiz"),
        doc.querySelector('[aria-label*="drag" i]'),
        doc.querySelector('[aria-label*="drop" i]'),
        doc.querySelector('[aria-label*="upload" i]'),
      ];

      // Also target any element inside the dialog containing "drag a file" or "browse"
      try {
        const candidateContainers = Array.from(doc.querySelectorAll('div, section, main'));
        const dragZone = candidateContainers.find((c) => /drag a file|or drag/i.test(c.innerText || ""));
        if (dragZone) {
          dropTargets.push(dragZone);
          if (dragZone.parentElement) dropTargets.push(dragZone.parentElement);
        }
      } catch (_) {}

      dropTargets.push(doc.body, doc.documentElement, win);
      const filteredDropTargets = Array.from(new Set(dropTargets.filter(Boolean)));

      for (const target of filteredDropTargets) {
        try {
          const targetDT = new winDT();
          const targetBlob = new winBlob([bytes], { type: fileType });
          const targetFile = new winFile([targetBlob], fileName, { type: fileType, lastModified: Date.now() });
          targetDT.items.add(targetFile);
          try {
            targetDT.dropEffect = "copy";
            targetDT.effectAllowed = "all";
          } catch (_) {}

          const rect = target.getBoundingClientRect ? target.getBoundingClientRect() : { left: 100, top: 100, width: 300, height: 200 };
          const cx = rect.left + rect.width / 2;
          const cy = rect.top + rect.height / 2;

          const dragOpts = {
            bubbles: true,
            cancelable: true,
            composed: true,
            view: win,
            clientX: cx,
            clientY: cy,
            screenX: cx,
            screenY: cy,
            dataTransfer: targetDT,
          };

          ["dragenter", "dragover", "drop"].forEach((type) => {
            const ev = new win.DragEvent(type, dragOpts);
            if (!ev.dataTransfer || ev.dataTransfer !== targetDT) {
              try {
                Object.defineProperty(ev, "dataTransfer", {
                  get: () => targetDT,
                  configurable: true,
                });
              } catch (_) {}
            }
            target.dispatchEvent(ev);
          });
        } catch (e) {}
      }

      // Click any upload/insert/select button if visible
      try {
        const dialogBtns = Array.from(doc.querySelectorAll('button, [role="button"], div[role="button"], input[type="submit"]'));
        const submitBtn = dialogBtns.find((b) => /^(upload|insert|select)$/i.test((b.innerText || b.getAttribute("aria-label") || "").trim()));
        if (submitBtn) submitBtn.click();
      } catch (e) {}

      // If no file input accepted the file directly, click the UI dialog's "Browse" button once so the native OS file dialog can appear
      if (!selectedInput && !window.__browseBtnClickedForUpload) {
        try {
          const browseBtns = Array.from(doc.querySelectorAll('button, [role="button"], div[role="button"]'));
          const browseBtn = browseBtns.find((b) => /browse|select files|choose file/i.test((b.innerText || b.getAttribute("aria-label") || "").trim()));
          if (browseBtn) {
            window.__browseBtnClickedForUpload = true;
            browseBtn.click();
          }
        } catch (e) {}
      }

      return selectedInput;
    } catch (err) {
      return null;
    }
  }

  let _activeUploadTargetCard = null;

  function toSerializableUploadAction(action) {
    if (!action) return null;
    return {
      action: action.action,
      file_name: action.file_name,
      file_type: action.file_type || action._fileType || "",
      file_base64: action.file_base64,
      text: action.text || "",
      selector: action.selector || "",
      element_id: action.element_id,
      field_label: action.field_label || action.label || "",
    };
  }

  function broadcastUploadToFrames(action) {
    const payload = toSerializableUploadAction(action);
    if (!payload) return;

    function sendToWindow(win) {
      if (!win) return;
      try {
        win.postMessage({
          __aiAgentUploadCommand: true,
          action: payload,
        }, "*");
      } catch (e) {}
      try {
        for (let i = 0; i < win.frames.length; i++) {
          sendToWindow(win.frames[i]);
        }
      } catch (e) {}
    }

    sendToWindow(window);
  }

  async function waitForUploadCompletion(input, fileName, timeoutMs = 90000, action = null) {
    const startedAt = Date.now();
    const normalize = (value) => String(value || "").replace(/\s+/g, " ").trim().toLowerCase();
    const targetName = normalize(fileName);
    const targetBaseName = normalize(fileName.replace(/\.[^/.]+$/, ""));

    let childInjected = false;
    let childComplete = false;
    const msgListener = (e) => {
      const messageFile = normalize(e.data?.fileName || "");
      const matchesCurrentFile = !messageFile || messageFile === targetName;
      if (e.data?.__aiAgentUploadInjected && matchesCurrentFile) childInjected = true;
      if (e.data?.__aiAgentUploadComplete && messageFile === targetName) childComplete = true;
    };
    window.addEventListener("message", msgListener);

    try {
      function isAnyDialogOpen() {
        const dialogs = Array.from(document.querySelectorAll('.picker-dialog, [role="dialog"], iframe[src*="picker"]'));
        return dialogs.some((d) => {
          if (!d.isConnected) return false;
          const rect = d.getBoundingClientRect();
          const st = window.getComputedStyle(d);
          const isAriaHidden = d.getAttribute("aria-hidden") === "true";
          const isHiddenClass = d.classList.contains("picker-dialog-hidden");
          return !isAriaHidden && !isHiddenClass && st.display !== "none" && st.visibility !== "hidden" && rect.width > 20 && rect.height > 20;
        });
      }
      const initialDialogOpen = isAnyDialogOpen();
      let lastBroadcastAt = 0;

      while (Date.now() - startedAt < timeoutMs) {
        // Continuous broadcast & re-attempt while waiting
        if (action && Date.now() - lastBroadcastAt >= 400) {
          lastBroadcastAt = Date.now();
          broadcastUploadToFrames(action);
          // Do not re-inject a file that the browser already retains. Re-dispatching
          // input/change every polling cycle can restart uploads or reset the picker.
          const retainedByCurrentInput = Boolean(
            input?.files?.length === 1 &&
            normalize(input.files[0].name) === targetName
          );
          if (action._bytes && !retainedByCurrentInput) {
            const localInp = attemptFileInjectionOnDocument(
              document, action._bytes, action.file_name, action._fileType
            );
            if (localInp) input = localInp;
          }
        }

        let question = _activeUploadTargetCard || input?.closest?.('[role="listitem"], .Qr7Oae, [data-params], form') || null;
        if (!question && action?.selector) {
          try {
            const target = document.querySelector(action.selector);
            question = target?.closest?.('[role="listitem"], .Qr7Oae, [data-params], form') || null;
          } catch (e) {}
        }
        if (!question && action?.element_id != null) {
          const target = document.querySelector(
            '[data-ai-element-index="' + String(action.element_id).replace(/"/g, '\\"') + '"]'
          );
          question = target?.closest?.('[role="listitem"], .Qr7Oae, [data-params], form') || null;
        }
        if (!question) {
          const cards = Array.from(document.querySelectorAll(
            '[role="listitem"], .Qr7Oae, [data-params]'
          ));
          const hint = normalize([
            action?.field_label, action?.label, action?.text, action?.reasoning
          ].filter(Boolean).join(" "));
          const hintWords = hint.split(/[ /_\-,.;:]+/).filter(word =>
            word.length >= 4 && !["upload", "file", "attach", "button", "click", "choose", "browse"].includes(word)
          );
          if (hintWords.length) {
            question = cards.find(card => {
              const text = normalize(card.innerText || card.textContent || "");
              return hintWords.some(word => text.includes(word));
            }) || null;
          }
          if (!question) {
            question = cards.find(card => /add file|upload|browse|choose file/i.test(card.innerText || "")) || null;
          }
          if (!question) {
            const fileCards = cards.filter(card => card.querySelector('input[type="file"]'));
            if (fileCards.length === 1) question = fileCards[0];
          }
        }
        const questionText = normalize(question?.innerText || question?.textContent || "");
        const pageText = normalize(document.body?.innerText || document.documentElement?.innerText || "");
        const targetPrefix = targetBaseName && targetBaseName.length >= 8 ? targetBaseName.slice(0, 10) : targetBaseName;

        const filenameVisible = (
          (targetName && (questionText.includes(targetName) || pageText.includes(targetName))) ||
          (targetBaseName && targetBaseName.length >= 3 && (questionText.includes(targetBaseName) || pageText.includes(targetBaseName))) ||
          (targetPrefix && targetPrefix.length >= 8 && (questionText.includes(targetPrefix) || pageText.includes(targetPrefix)))
        );

        let hasAttrMatch = false;
        try {
          const matchingElements = Array.from(document.querySelectorAll(
            '[aria-label], [title], [data-tooltip], [role="gridcell"], [role="row"], [role="listitem"], [role="status"], [role="alert"], div[aria-live]'
          ));
          hasAttrMatch = matchingElements.some((el) => {
            const aria = normalize(el.getAttribute("aria-label") || "");
            const title = normalize(el.getAttribute("title") || "");
            const tip = normalize(el.getAttribute("data-tooltip") || "");
            const txt = normalize(el.innerText || "");
            const combined = `${aria} ${title} ${tip} ${txt}`;
            return (targetBaseName && combined.includes(targetBaseName)) ||
                   (targetPrefix && targetPrefix.length >= 8 && combined.includes(targetPrefix));
          });
        } catch (_) {}

        const allInputs = Array.from(document.querySelectorAll('input[type="file"]'));
        document.querySelectorAll("iframe").forEach((ifr) => {
          try { ifr.contentDocument?.querySelectorAll('input[type="file"]').forEach((i) => allInputs.push(i)); } catch (e) {}
        });
        const inputRetained = allInputs.some((inp) => inp.files && inp.files.length === 1 && (normalize(inp.files[0].name) === targetName || normalize(inp.files[0].name) === targetBaseName));

        const progressIndicators = Array.from(document.querySelectorAll(
          '[role="progressbar"],[aria-busy="true"],[data-uploading="true"],.uploading,.is-uploading'
        )).filter((node) => {
          const style = window.getComputedStyle(node);
          const rect = node.getBoundingClientRect();
          if (style.display === "none" || style.visibility === "hidden" || rect.width <= 0 || rect.height <= 0) {
            return false;
          }
          const valNow = node.getAttribute("aria-valuenow");
          const valMax = node.getAttribute("aria-valuemax") || "100";
          if (valNow !== null && Number(valNow) >= Number(valMax)) {
            return false;
          }
          const container = node.closest('[role="dialog"], [role="region"], .upload-dialog, [class*="upload" i], div');
          if (container && /complete|done|success|finish/i.test(container.innerText || "")) {
            return false;
          }
          return true;
        });

        const currentDialogOpen = isAnyDialogOpen();
        const cardHasFileEvidence = Boolean(
          question && (
            question.querySelector('[aria-label*="Remove" i], [aria-label*="Delete" i], [aria-label*="Clear" i], .doc-icon, [data-chip], [data-item-id], .exportItemFileWrapper, .freebirdFormviewerViewItemsEmbeddedFileRow') ||
            (targetBaseName && targetBaseName.length >= 3 && normalize(question.innerText).includes(targetBaseName))
          )
        );
        const dialogClosedAfterAction = initialDialogOpen && !currentDialogOpen && (childInjected || filenameVisible || hasAttrMatch || inputRetained || childComplete || cardHasFileEvidence);
        const explicitDone = /upload[s]?\s+complete|uploaded\s+successfully|file[s]?\s+uploaded|\d+\s+uploads?\s+complete/i.test(questionText + " " + pageText);

        const isConfirmed = explicitDone || (
          (filenameVisible || hasAttrMatch || dialogClosedAfterAction || childComplete || cardHasFileEvidence)
          && progressIndicators.length === 0
        );

        if (isConfirmed) {
          return {
            success: true,
            elapsed_ms: Date.now() - startedAt,
            confirmation: explicitDone
              ? "upload-complete-message"
              : (filenameVisible || hasAttrMatch
                ? "filename-visible"
                : (cardHasFileEvidence ? "card-file-chip-evidence" : (dialogClosedAfterAction ? "dialog-closed-with-upload-evidence" : "child-complete")))
          };
        }
        await new Promise((resolve) => setTimeout(resolve, 300));
      }

      return {
        success: false,
        error: `The file '${fileName}' was sent to the upload dialog, but upload confirmation was not observed before the timeout.`,
        retained: Boolean(input?.files?.length === 1 && input.files[0].name === fileName),
      };
    } finally {
      window.removeEventListener("message", msgListener);
    }
  }

  async function triggerFileUploadInjection(action) {
    try {
      window.__browseBtnClickedForUpload = false;
      const fileName = action.file_name;
      if (!fileName) {
        return { success: false, error: "No file provided for upload." };
      }

      let fileType = action.file_type || "";
      const lowerName = fileName.toLowerCase();
      if (!fileType || fileType === "application/octet-stream") {
        if (lowerName.endsWith(".jpg") || lowerName.endsWith(".jpeg")) fileType = "image/jpeg";
        else if (lowerName.endsWith(".png")) fileType = "image/png";
        else if (lowerName.endsWith(".webp")) fileType = "image/webp";
        else if (lowerName.endsWith(".pdf")) fileType = "application/pdf";
        else if (lowerName.endsWith(".csv")) fileType = "text/csv";
        else if (lowerName.endsWith(".xlsx")) fileType = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
        else if (lowerName.endsWith(".docx")) fileType = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
        else if (lowerName.endsWith(".zip")) fileType = "application/zip";
        else fileType = "application/octet-stream";
      }

      let bytes;
      if (action.file_base64 && action.file_base64.length > 0) {
        try {
          const binaryString = atob(action.file_base64);
          const len = binaryString.length;
          bytes = new Uint8Array(len);
          for (let i = 0; i < len; i++) {
            bytes[i] = binaryString.charCodeAt(i);
          }
        } catch (e) {
          bytes = new Uint8Array(0);
        }
      } else {
        return { success: false, error: "Upload payload is empty; refusing to inject an empty file." };
      }
      if (!bytes || bytes.length === 0) {
        return { success: false, error: "Upload payload decoded to zero bytes." };
      }

      action._bytes = bytes;
      action._fileType = fileType;
      window.__activeUploadAction = action;

      // 1. Wait for modal/iframe to be attached if it is opening
      let hasOpenDialog = Boolean(document.querySelector('[role="dialog"], .picker-dialog, iframe[src*="picker"]'));
      if (!hasOpenDialog) {
        const deadline = Date.now() + 3000;
        while (Date.now() < deadline) {
          hasOpenDialog = Boolean(document.querySelector('[role="dialog"], .picker-dialog, iframe[src*="picker"]'));
          if (hasOpenDialog) break;
          await new Promise((r) => setTimeout(r, 100));
        }
      }

      // 2. Broadcast upload command to child iframes
      broadcastUploadToFrames(action);

      // 3. Attempt local injection in top window
      const selectedInput = attemptFileInjectionOnDocument(document, bytes, fileName, fileType);

      // 4. Wait for upload completion evidence with continuous re-broadcast
      const uploadStatus = await waitForUploadCompletion(selectedInput, fileName, 45000, action);
      if (!uploadStatus.success) {
        if (!selectedInput && !hasOpenDialog) {
          return { success: false, error: "The browser did not retain the selected file in a compatible file input." };
        }
        return { success: false, ...uploadStatus };
      }

      return {
        success: true,
        description: `Upload of '${fileName}' completed using the page upload dialog.`,
        upload_status: uploadStatus,
      };
    } catch (err) {
      console.warn("AI Agent: triggerFileUploadInjection error:", err);
      return { success: false, error: err.message };
    }
  }

  async function showUploadCatalogModalAndUpload(action) {
    // Directly use the UI opened dialog box (e.g. Google Drive/Forms picker) instead of opening a custom modal overlay
    return await triggerFileUploadInjection(action);
  }

  async function executeAction(action) {
    return await _executeActionInternal(action);
  }

  async function _executeActionInternal(action) {
    const actType = (action.action || "").toLowerCase();
    const val = action.value || action.text || "";

    // ── 1. Navigate ──
    if (actType === "navigate") {
      const targetUrl = action.url || action.text || "";
      if (targetUrl) {
        window.location.href = targetUrl;
        return { success: true, description: `Navigated to ${targetUrl}` };
      }
      return { success: false, error: "No URL provided for navigate" };
    }

    // ── 2. Scroll ──
    if (actType === "scroll") {
      const dir = (action.scroll_direction || "down").toLowerCase();
      const amount = action.scroll_amount || 500;
      const dy = dir === "up" ? -amount : amount;
      await withScrollUnlockedForAgent(async () => {
        window.scrollBy({ top: dy, left: 0, behavior: "smooth" });
        await new Promise((r) => setTimeout(r, 400));
      });
      return { success: true, description: `Scrolled ${dir} ${amount}px` };
    }

    if (actType === "scroll_to") {
      const resolvedElement = findTargetElement(action);
      const el = resolvedElement ? getActionableElement(resolvedElement, actType) : null;
      if (el) {
        await withScrollUnlockedForAgent(async () => {
          el.scrollIntoView({ behavior: "smooth", block: "center" });
          await new Promise((r) => setTimeout(r, 400));
        });
        return { success: true, description: `Scrolled to element [${action.selector}]` };
      }
      return { success: false, error: `Element not found for scroll_to: ${action.selector}` };
    }

    // ── 3. Wait ──
    if (actType === "wait") {
      const waitTime = action.scroll_amount || action.wait_timeout || 1000;
      if (action.wait_selector) {
        const startTime = Date.now();
        while (Date.now() - startTime < waitTime) {
          try {
            const el = document.querySelector(action.wait_selector);
            if (el && el.offsetParent !== null) {
              return { success: true, description: `Waited and found selector [${action.wait_selector}]` };
            }
          } catch (e) {}
          await new Promise((r) => setTimeout(r, 200));
        }
      } else {
        await new Promise((r) => setTimeout(r, Math.min(waitTime, 10000)));
      }
      return { success: true, description: `Waited for ${waitTime}ms` };
    }

    // ── 4. Extract ──
    if (actType === "extract") {
      const isExtractVisible = (el) => {
        if (!el) return false;
        if (el.isConnected === false) return false;
        if (el.hidden === true) return false;
        if (typeof el.closest === "function" && el.closest('[hidden], [aria-hidden="true"]')) {
          return false;
        }
        if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
          let cur = el;
          while (cur && cur.nodeType === 1) {
            try {
              const cs = window.getComputedStyle(cur);
              if (cs && (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0")) {
                return false;
              }
            } catch (_) {
              break;
            }
            cur = cur.parentElement;
          }
        }
        if (typeof el.getBoundingClientRect === "function") {
          const rect = el.getBoundingClientRect();
          if (rect && (rect.width <= 0 || rect.height <= 0)) {
            return false;
          }
        }
        return true;
      };

      const readNodeText = (el) => {
        if (!el) return "";
        const inner = typeof el.innerText === "string" ? el.innerText.trim() : "";
        if (inner) return inner;
        return typeof el.textContent === "string" ? el.textContent.trim().replace(/\s+/g, " ") : "";
      };

      const readLeafAttrOrText = (el, attrs) => {
        if (!el) return "";
        if (typeof el.getAttribute === "function") {
          for (const attr of attrs) {
            const val = el.getAttribute(attr);
            if (val && String(val).trim()) return String(val).trim();
          }
        }
        return readNodeText(el);
      };

      const headings = Array.from(document.querySelectorAll("h1, h2, h3"))
        .filter(isExtractVisible)
        .map((h) => readNodeText(h))
        .filter(Boolean);
      const paragraphs = Array.from(document.querySelectorAll("p"))
        .filter(isExtractVisible)
        .map((p) => readNodeText(p))
        .filter(Boolean)
        .slice(0, 30);
      const tables = Array.from(document.querySelectorAll("table, [role='table'], [role='grid']"))
        .filter(isExtractVisible)
        .map((t, tIdx) => {
          const rows = Array.from(t.querySelectorAll("tr, [role='row']"))
            .filter(isExtractVisible)
            .map((tr) =>
              Array.from(tr.querySelectorAll("th, td, [role='gridcell'], [role='cell']")).map((c) => readNodeText(c))
            )
            .filter((cells) => cells.some(Boolean));
          return { table_index: tIdx, rows: rows.slice(0, 25) };
        });

      // ── Email / Webmail row extraction ──
      const candidateEmailRows = Array.from(document.querySelectorAll(
        'tr.zA, [role="row"].zA, table[role="grid"] tr[role="row"], [role="main"] [role="row"], div[role="row"], [data-convid], [role="main"] [role="option"]'
      ));
      const visibleCandidateRows = candidateEmailRows.filter(isExtractVisible);
      const rowPool = visibleCandidateRows.length > 0 ? visibleCandidateRows : candidateEmailRows;

      const emailRows = rowPool.filter((r) => {
        const hasSender = Boolean(r.querySelector('span.zF, span.yP, span.bA4, span[email], span[name], .yX, [email], [data-testid*="sender" i], [class*="sender" i], [class*="from" i]'));
        const hasSubject = Boolean(r.querySelector('span.bog, span.bqe, .y6, [data-thread-id], [data-testid*="subject" i], [class*="subject" i]'));
        return hasSender || hasSubject;
      });

      const emails = emailRows
        .map((row) => {
          // Prefer leaf sender elements carrying explicit name/email attributes before wrapper spans (like .bA4)
          const emailAttrEl = row.querySelector('span.zF[email], span.yP[email], span[email], [email], [data-hovercard-id]');
          const senderLeafEl = row.querySelector(
            'span.zF, span.yP, span[name]:not(.afn), span[email], [data-hovercard-id], [data-testid*="sender" i], [class*="sender" i], [class*="from" i]'
          ) || row.querySelector('span.bA4, .yX span:not(.afn), .yX, [role="gridcell"]:nth-child(4)');

          let senderName = readLeafAttrOrText(senderLeafEl, ["name", "aria-label"]);
          if (!senderName && senderLeafEl !== emailAttrEl) {
            senderName = readLeafAttrOrText(emailAttrEl, ["name", "aria-label"]);
          }
          if (!senderName) {
            const fallbackSenderCell = row.querySelector('span.bA4, .yX span:not(.afn)');
            senderName = readLeafAttrOrText(fallbackSenderCell, ["name", "aria-label"]);
          }
          if (!senderName) {
            const fallbackCell = row.querySelector('.yX, [role="gridcell"]:nth-child(4)');
            if (fallbackCell) {
              senderName = (typeof fallbackCell.getAttribute === "function" && (fallbackCell.getAttribute("name") || fallbackCell.getAttribute("aria-label")))
                || (typeof fallbackCell.innerText === "string" ? fallbackCell.innerText.trim() : "");
            }
          }
          const senderEmail = (
            (emailAttrEl && typeof emailAttrEl.getAttribute === "function"
              ? (emailAttrEl.getAttribute("email") || emailAttrEl.getAttribute("data-hovercard-id") || "")
              : "")
            || (senderLeafEl && typeof senderLeafEl.getAttribute === "function"
              ? (senderLeafEl.getAttribute("email") || senderLeafEl.getAttribute("data-hovercard-id") || "")
              : "")
          ).trim();

          const subjectEl = row.querySelector(
            'span.bog, span.bqe, .y6 span[data-thread-id], .y6 span, .y6, [data-testid*="subject" i], [class*="subject" i]'
          );
          const subjectText = readNodeText(subjectEl);

          const snippetEl = row.querySelector('span.y2, [data-testid*="snippet" i], [class*="snippet" i]');
          const snippetText = readNodeText(snippetEl).replace(/^[-–—\s]+/, "");

          let dateEl = row.querySelector(
            'td.xW span, [role="gridcell"].xW span, td.xW, [role="gridcell"].xW, time[datetime], time, [data-testid*="date" i], [data-testid*="time" i], [role="gridcell"]:last-child'
          );
          let dateText = readLeafAttrOrText(dateEl, ["title", "aria-label", "datetime"]);
          if (!dateText && typeof row.querySelectorAll === "function") {
            const cells = Array.from(row.querySelectorAll('td, [role="gridcell"], [role="cell"]'));
            for (let ci = cells.length - 1; ci >= 0; ci--) {
              const candidateText = readLeafAttrOrText(cells[ci], ["title", "aria-label"]);
              if (candidateText && candidateText !== senderName && candidateText !== subjectText) {
                dateText = candidateText;
                break;
              }
            }
          }

          const resolvedSender = senderName || senderEmail || "";
          return {
            sender: resolvedSender,
            sender_name: resolvedSender,
            sender_email: senderEmail,
            subject: subjectText || "",
            snippet: snippetText,
            date: dateText,
            date_time: dateText,
            timestamp: dateText,
            unread: row.classList?.contains?.("zE") || Boolean(row.querySelector?.(".zE")),
          };
        })
        .filter((e) => e.sender || e.subject || e.date || e.snippet)
        .slice(0, 25);

      // ── Opened individual email message body extraction ──
      // When inside an opened thread/message view (Gmail, Outlook, Yahoo, Proton, or generic),
      // capture full visible sender, subject, timestamp, and message body text without clicking anything.
      let openedEmail = null;
      const visibleBodyNodes = Array.from(document.querySelectorAll(
        '.a3s.aiL, .a3s, div[data-message-id] .ii.gt, [aria-label*="Message body" i], [data-testid*="message-body" i], [class*="message-body" i], [class*="ReadingPane" i] [role="document"]'
      )).filter(isExtractVisible);
      const uniqueBodyNodes = visibleBodyNodes.filter(
        (node) => !visibleBodyNodes.some((other) => other !== node && other.contains?.(node))
      );
      const bodyChunks = uniqueBodyNodes
        .map((n) => readNodeText(n))
        .filter((t) => Boolean(t && t.length > 0));
      const fullBodyText = bodyChunks.join("\n\n").slice(0, 12000).trim();
      if (fullBodyText) {
        const subjectHeaderEl = document.querySelector(
          'h2.hP, [data-thread-perm-id], [data-testid*="subject" i], [role="main"] h2, [role="main"] h1'
        );
        const senderHeaderEl = document.querySelector(
          'span.gD, [data-message-id] span[email], [data-message-id] [name], [aria-label*="From" i] span, [data-testid*="sender" i]'
        );
        const dateHeaderEl = document.querySelector(
          'span.g3, [data-message-id] span[title], [role="main"] time, [data-testid*="date" i], [data-testid*="time" i]'
        );
        const openSenderEmail = (
          senderHeaderEl && typeof senderHeaderEl.getAttribute === "function"
            ? (senderHeaderEl.getAttribute("email") || senderHeaderEl.getAttribute("data-hovercard-id") || "")
            : ""
        ).trim();
        const openSenderName = readLeafAttrOrText(senderHeaderEl, ["name", "aria-label"]) || openSenderEmail;
        const openSubject = readNodeText(subjectHeaderEl);
        const openDate = readLeafAttrOrText(dateHeaderEl, ["title", "aria-label", "datetime"]);
        openedEmail = {
          sender: openSenderName,
          sender_name: openSenderName,
          sender_email: openSenderEmail,
          subject: openSubject,
          date: openDate,
          date_time: openDate,
          timestamp: openDate,
          body: fullBodyText,
          body_length: fullBodyText.length,
        };
      }

      const finalParagraphs = paragraphs.length > 0
        ? paragraphs
        : (openedEmail && openedEmail.body
            ? openedEmail.body.split(/\n+/).map((l) => l.trim()).filter(Boolean).slice(0, 30)
            : []);

      const extracted = {
        title: document.title,
        url: window.location.href,
        headings: headings,
        paragraphs: finalParagraphs,
        tables: tables,
      };
      if (emails.length > 0) {
        extracted.emails = emails;
      }
      if (openedEmail) {
        extracted.opened_email = openedEmail;
      }

      const emailDesc = emails.length ? `, ${emails.length} emails` : "";
      const bodyDesc = openedEmail ? `, opened email body (${openedEmail.body_length} chars)` : "";
      return {
        success: true,
        description: `Extracted page data (${headings.length} headings, ${finalParagraphs.length} paragraphs${emailDesc}${bodyDesc})`,
        extracted_data: extracted,
      };
    }

    // ── 5. Element-specific actions ──
    const isUploadAction = (
      actType === "upload" ||
      actType === "upload_file" ||
      (action.reasoning && (action.reasoning.toLowerCase().includes("file upload") || action.reasoning.toLowerCase().includes("upload file"))) ||
      (action.text && (action.text.toLowerCase().includes("file upload") || action.text.toLowerCase().includes("upload file"))) ||
      Boolean(action.file_base64)
    );

    const resolvedElement = findTargetElement(action);
    const el = resolvedElement ? getActionableElement(resolvedElement, actType) : null;
    if (!el && actType !== "press" && actType !== "press_key" && actType !== "finish" && !isUploadAction) {
      return {
        success: false,
        error: `Target element not found for action '${actType}' (selector: ${action.selector || action.element_id || action.text})`,
      };
    }

    if (el) {
      el.scrollIntoView({ behavior: "instant", block: "center" });
    }

    // ── Click / Double Click / Right Click ──
    if (actType === "click") {
      // Capture observable state before dispatch. A successful DOM click call
      // alone does not prove that the page accepted or completed the intended action.
      const beforeClickState = {
        url: window.location.href,
        expanded: el?.getAttribute("aria-expanded"),
        pressed: el?.getAttribute("aria-pressed"),
        checked: "checked" in (el || {}) ? Boolean(el.checked) : null,
        dialogCount: document.querySelectorAll('[role="dialog"], dialog[open]').length,
        targetConnected: Boolean(el?.isConnected),
      };
      const clickContext = [action.text, action.reasoning, action.selector].filter(Boolean).join(" ");
      if (
        location.hostname === "mail.google.com" &&
        /compose/i.test(clickContext) &&
        Array.from(document.querySelectorAll('[role="dialog"], .M9')).some(isVisibleActionTarget)
      ) {
        return {
          success: true,
          description: "Gmail Compose is already open; skipped duplicate Compose click and kept the existing draft window.",
        };
      }

      // A visible DOM node can still be covered by a modal, sticky header, or
      // another overlay. Refuse the click rather than dispatching it to a
      // target that the user could not actually hit at its center.
      if (!isCenterHitTarget(el)) {
        return {
          success: false,
          error: "Target is visible but its center is obscured by another element; re-inspect the page and choose an unobstructed target.",
        };
      }

      const elText = ((el ? el.innerText : "") || "").toLowerCase();
      const elAria = ((el ? el.getAttribute("aria-label") : "") || "").toLowerCase();
      const actionText = (action.text || "").toLowerCase();
      const actionReason = (action.reasoning || "").toLowerCase();

      const isFileInputTarget = Boolean(el && el.tagName === "INPUT" && el.type === "file");
      const hasFilePayload = Boolean(action.file_name || action.file_base64);
      const isFileUploadClick = (
        hasFilePayload && (
          isFileInputTarget ||
          /^(add file|choose file|browse|upload file|attach file)$/i.test(actionText.trim()) ||
          /^(add file|choose file|browse|upload file|attach file)$/i.test(elText.trim()) ||
          /^(add file|choose file|browse|upload file|attach file)$/i.test(elAria.trim()) ||
          Boolean(/upload|attach|file/i.test(actionText)) ||
          Boolean(/upload|attach/i.test(actionReason))
        )
      );

      if (isFileUploadClick) {
        const dialogAlreadyOpen = Boolean(document.querySelector('.picker-dialog, [role="dialog"], iframe[src*="picker"]'));
        if (el && !dialogAlreadyOpen) {
          el.focus();
          animateVirtualCursor(el);
          const opts = { bubbles: true, cancelable: true, view: window };
          try {
            const rect = el.getBoundingClientRect();
            opts.clientX = rect.left + rect.width / 2;
            opts.clientY = rect.top + rect.height / 2;
          } catch (e) {}
          el.dispatchEvent(new MouseEvent("mousedown", opts));
          el.dispatchEvent(new MouseEvent("mouseup", opts));
          if (typeof el.click === "function") {
            el.click();
          } else {
            el.dispatchEvent(new MouseEvent("click", opts));
          }
        }
        _activeUploadTargetCard = el?.closest?.('[role="listitem"], .Qr7Oae, [data-params], form') || null;
        await new Promise((r) => setTimeout(r, 300));
        return await showUploadCatalogModalAndUpload(action);
      }

      el.focus();
      animateVirtualCursor(el);
      
      // -- Inject visual ripple marker --
      const visualCenter = getElementVisualCenter(el);
      try {
        const marker = document.createElement("div");
        marker.style.position = "fixed";
        marker.style.left = visualCenter.x + "px";
        marker.style.top = visualCenter.y + "px";
        marker.style.width = "20px";
        marker.style.height = "20px";
        marker.style.backgroundColor = "rgba(255, 50, 50, 0.7)";
        marker.style.border = "2px solid red";
        marker.style.borderRadius = "50%";
        marker.style.transform = "translate(-50%, -50%) scale(1)";
        marker.style.pointerEvents = "none";
        marker.style.zIndex = "2147483647"; // Max z-index
        marker.style.transition = "all 0.5s cubic-bezier(0.25, 1, 0.5, 1)";
        document.body.appendChild(marker);

        // Animate the ripple outwards and fade out
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            marker.style.transform = "translate(-50%, -50%) scale(4)";
            marker.style.opacity = "0";
          });
        });
        setTimeout(() => marker.remove(), 500);
      } catch (e) {}
      // ---------------------------------

      // Detect navigation initiation early to acknowledge before document freeze/BFCache
      let willNavigate = false;
      const onNavigationInitiated = () => {
        willNavigate = true;
      };
      window.addEventListener("pagehide", onNavigationInitiated, { once: true });
      window.addEventListener("beforeunload", onNavigationInitiated, { once: true });

      const opts = {
        bubbles: true,
        cancelable: true,
        view: window,
        clientX: visualCenter.x,
        clientY: visualCenter.y,
      };

      const innerTarget = el.querySelector('span, svg, [class*="text" i], [class*="label" i]') || el;
      const isMenuItem = el.getAttribute("role") === "menuitem" || el.tagName === "LI" || Boolean(el.closest('[role="menu"], ul.aqdrmf-E'));
      const pointerDownOpts = {
        ...opts,
        button: 0,
        buttons: 1,
        pointerId: 1,
        pointerType: "mouse",
        isPrimary: true,
      };
      const pointerUpOpts = { ...pointerDownOpts, buttons: 0 };
      const dispatchPointerOrMouse = (target, type, evOpts) => {
        if (typeof PointerEvent === "function") {
          target.dispatchEvent(new PointerEvent(type, evOpts));
        } else {
          target.dispatchEvent(new MouseEvent(type, evOpts));
        }
      };

      if (isMenuItem && typeof el.focus === "function") {
        try {
          el.focus({ preventScroll: true });
        } catch (e) {}
      }

      const hoverTarget = isMenuItem ? el : innerTarget;
      hoverTarget.dispatchEvent(new MouseEvent("mouseover", opts));
      hoverTarget.dispatchEvent(new MouseEvent("mouseenter", opts));
      if (isMenuItem && innerTarget !== el) {
        innerTarget.dispatchEvent(new MouseEvent("mouseover", opts));
      }

      const clickTarget = (
        isMenuItem ||
        innerTarget === el ||
        (typeof SVGElement !== "undefined" && innerTarget instanceof SVGElement) ||
        typeof innerTarget.click !== "function"
      )
        ? el
        : innerTarget;

      dispatchPointerOrMouse(clickTarget, "pointerdown", pointerDownOpts);
      clickTarget.dispatchEvent(new MouseEvent("mousedown", { ...opts, button: 0, buttons: 1 }));
      dispatchPointerOrMouse(clickTarget, "pointerup", pointerUpOpts);
      clickTarget.dispatchEvent(new MouseEvent("mouseup", { ...opts, button: 0, buttons: 0 }));
      if (typeof clickTarget.click === "function") {
        // Native .click() already emits one bubbling click MouseEvent.
        clickTarget.click();
      } else {
        clickTarget.dispatchEvent(new MouseEvent("click", opts));
      }

      // If clicking a menuitem did not immediately close/detach the menu, send Enter as fallback.
      if (isMenuItem && el.isConnected) {
        const enterOpts = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true };
        el.dispatchEvent(new KeyboardEvent("keydown", enterOpts));
        el.dispatchEvent(new KeyboardEvent("keyup", enterOpts));
      }

      // A Google Drive "+ New" button click opens a dynamic menu: wait briefly for the menu to mount
      if ((location.hostname || "").includes("drive.google.com") && /^(new|\+ new|\+new)$/i.test((action.text || el.innerText || "").trim())) {
        await new Promise((r) => setTimeout(r, 500));
      }

      // A Google Drive "New folder" or "Rename" menu item opens a modal dialog: wait briefly for it to mount
      if ((location.hostname || "").includes("drive.google.com") && /new folder|create folder|rename/i.test((action.text || el.innerText || "").trim())) {
        await new Promise((r) => setTimeout(r, 600));
      }

      // If navigation began immediately synchronously
      if (willNavigate || window.location.href !== beforeClickState.url) {
        window.removeEventListener("pagehide", onNavigationInitiated);
        window.removeEventListener("beforeunload", onNavigationInitiated);
        return {
          success: true,
          description: `Clicked [${action.selector || action.element_id || action.text || el.tagName}] and navigation initiated.`,
          details: {
            will_navigate: true,
            postcondition: "navigated",
            url: window.location.href,
          },
        };
      }

      // A Gmail Compose click is asynchronous: wait for the actual compose
      // dialog and recipient/body control before allowing the next planner snapshot.
      if (location.hostname === "mail.google.com" && /compose/i.test(
        [action.text, action.reasoning, action.selector].filter(Boolean).join(" ")
      )) {
        const deadline = Date.now() + 15000;
        let composeReady = false;
        let retryClickDone = false;
        const clickedAt = Date.now();
        const composeFieldSelectors = [
          'input[name="to"]',
          'input[aria-label*="To" i]',
          'input[aria-label*="Recipients" i]',
          'input[placeholder*="Recipients" i]',
          'input[peoplekit-id]',
          'input[role="combobox"]',
          'div[role="combobox"]',
          'textarea[name="to"]',
          '[contenteditable="true"][aria-label*="Message Body" i]',
          '[contenteditable="true"][g_editable="true"]',
          'input[name="subjectbox"]'
        ].join(", ");

        while (Date.now() < deadline) {
          const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .M9, [aria-label*="New Message" i], [aria-label*="Compose" i], [aria-label*="Draft" i], div.AD, div.nH.if, div.inboxsdk__compose'))
            .filter(isVisibleActionTarget);
          const hasFieldInDialog = dialogs.some((dialog) => dialog.querySelector(composeFieldSelectors));
          const hasVisibleFieldDirect = Array.from(document.querySelectorAll(composeFieldSelectors)).some(isVisibleActionTarget);

          // Also consider compose window open if the dialog container itself is visible
          const hasDialogOpen = dialogs.length > 0;

          if (hasFieldInDialog || hasVisibleFieldDirect || hasDialogOpen) {
            composeReady = true;
            break;
          }

          // After 2.5 seconds with no result, retry clicking the compose button
          if (!retryClickDone && Date.now() - clickedAt > 2500) {
            retryClickDone = true;
            try {
              const composeBtn = (
                document.querySelector('[gh="cm"]') ||
                document.querySelector('[data-tooltip*="Compose" i]') ||
                document.querySelector('div[role="button"][aria-label*="Compose" i]') ||
                document.querySelector('.T-I.T-I-KE') ||
                Array.from(document.querySelectorAll('[role="button"]')).find((b) =>
                  /compose/i.test(b.getAttribute("aria-label") || b.innerText || "")
                )
              );
              if (composeBtn) { composeBtn.focus(); composeBtn.click(); }
            } catch (_e) {}
          }

          await new Promise((resolve) => setTimeout(resolve, 150));
        }
        if (!composeReady) {
          return { success: false, error: "Gmail Compose was clicked, but the compose window did not become ready within 15 seconds. Refresh the DOM and recover; do not click Compose again blindly." };
        }
      }

      // Allow brief slice (100ms) for framework handlers and UI state changes to settle
      await new Promise((resolve) => setTimeout(resolve, 100));
      window.removeEventListener("pagehide", onNavigationInitiated);
      window.removeEventListener("beforeunload", onNavigationInitiated);

      if (willNavigate || window.location.href !== beforeClickState.url) {
        return {
          success: true,
          description: `Clicked [${action.selector || action.element_id || action.text || el.tagName}] and navigation initiated.`,
          details: {
            will_navigate: true,
            postcondition: "navigated",
            url: window.location.href,
          },
        };
      }

      const afterClickState = {
        url: window.location.href,
        expanded: el?.isConnected ? el.getAttribute("aria-expanded") : null,
        pressed: el?.isConnected ? el.getAttribute("aria-pressed") : null,
        checked: el?.isConnected && "checked" in el ? Boolean(el.checked) : null,
        dialogCount: document.querySelectorAll('[role="dialog"], dialog[open]').length,
        targetConnected: Boolean(el?.isConnected),
      };
      const observedChange = (
        beforeClickState.url !== afterClickState.url ||
        beforeClickState.expanded !== afterClickState.expanded ||
        beforeClickState.pressed !== afterClickState.pressed ||
        beforeClickState.checked !== afterClickState.checked ||
        beforeClickState.dialogCount !== afterClickState.dialogCount ||
        beforeClickState.targetConnected !== afterClickState.targetConnected
      );
      return {
        success: true,
        description: observedChange
          ? `Clicked [${action.selector || action.element_id || action.text || el.tagName}] and observed a page-state change.`
          : `Click dispatched to [${action.selector || action.element_id || action.text || el.tagName}]; its effect was not independently observed.`,
        details: {
          postcondition: observedChange ? "observed_state_change" : "not_observed",
          before: beforeClickState,
          after: afterClickState,
        },
      };
    }

    if (actType === "double_click") {
      el.focus();
      animateVirtualCursor(el);
      
      // -- Inject visual ripple marker --
      const visualCenter = getElementVisualCenter(el);
      try {
        const marker = document.createElement("div");
        marker.style.position = "fixed";
        marker.style.left = visualCenter.x + "px";
        marker.style.top = visualCenter.y + "px";
        marker.style.width = "20px";
        marker.style.height = "20px";
        marker.style.backgroundColor = "rgba(50, 50, 255, 0.7)"; // Blue for double click
        marker.style.border = "2px solid blue";
        marker.style.borderRadius = "50%";
        marker.style.transform = "translate(-50%, -50%) scale(1)";
        marker.style.pointerEvents = "none";
        marker.style.zIndex = "2147483647";
        marker.style.transition = "all 0.5s cubic-bezier(0.25, 1, 0.5, 1)";
        document.body.appendChild(marker);

        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            marker.style.transform = "translate(-50%, -50%) scale(4)";
            marker.style.opacity = "0";
          });
        });
        setTimeout(() => marker.remove(), 500);
      } catch (e) {}
      // ---------------------------------

      const opts1 = { bubbles: true, cancelable: true, view: window, detail: 1, clientX: visualCenter.x, clientY: visualCenter.y };
      const opts2 = { bubbles: true, cancelable: true, view: window, detail: 2, clientX: visualCenter.x, clientY: visualCenter.y };

      const innerTarget = el.querySelector('span, svg, [class*="text" i], [class*="label" i]') || el;
      innerTarget.dispatchEvent(new MouseEvent("mousedown", opts1));
      innerTarget.dispatchEvent(new MouseEvent("mouseup", opts1));
      innerTarget.dispatchEvent(new MouseEvent("click", opts1));
      if (typeof innerTarget.click === "function") innerTarget.click();
      if (typeof el.click === "function" && el !== innerTarget) el.click();

      await new Promise((r) => setTimeout(r, 60));

      innerTarget.dispatchEvent(new MouseEvent("mousedown", opts2));
      innerTarget.dispatchEvent(new MouseEvent("mouseup", opts2));
      innerTarget.dispatchEvent(new MouseEvent("click", opts2));
      innerTarget.dispatchEvent(new MouseEvent("dblclick", opts2));
      if (typeof innerTarget.click === "function") innerTarget.click();
      if (typeof el.click === "function" && el !== innerTarget) el.click();

      // Dispatch Enter keypress on the focused row to open folder in Google Drive
      await new Promise((r) => setTimeout(r, 120));
      const enterOpts = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true };
      el.dispatchEvent(new KeyboardEvent("keydown", enterOpts));
      el.dispatchEvent(new KeyboardEvent("keyup", enterOpts));
      if (document.activeElement && document.activeElement !== el) {
        document.activeElement.dispatchEvent(new KeyboardEvent("keydown", enterOpts));
        document.activeElement.dispatchEvent(new KeyboardEvent("keyup", enterOpts));
      }
      window.dispatchEvent(new KeyboardEvent("keydown", enterOpts));

      return { success: true, description: `Double clicked on [${action.selector || action.element_id || action.text || el.tagName}]` };
    }

    if (actType === "right_click") {
      el.focus();
      
      // -- Inject visual ripple marker --
      try {
        const rect = el.getBoundingClientRect();
        const marker = document.createElement("div");
        marker.style.position = "fixed";
        marker.style.left = (rect.left + rect.width / 2) + "px";
        marker.style.top = (rect.top + rect.height / 2) + "px";
        marker.style.width = "20px";
        marker.style.height = "20px";
        marker.style.backgroundColor = "rgba(50, 255, 50, 0.7)"; // Green for right click
        marker.style.border = "2px solid green";
        marker.style.borderRadius = "50%";
        marker.style.transform = "translate(-50%, -50%) scale(1)";
        marker.style.pointerEvents = "none";
        marker.style.zIndex = "2147483647";
        marker.style.transition = "all 0.5s cubic-bezier(0.25, 1, 0.5, 1)";
        document.body.appendChild(marker);

        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            marker.style.transform = "translate(-50%, -50%) scale(4)";
            marker.style.opacity = "0";
          });
        });
        setTimeout(() => marker.remove(), 500);
      } catch (e) {}
      // ---------------------------------

      const visualCenter = getElementVisualCenter(el);
      const opts = {
        bubbles: true,
        cancelable: true,
        view: window,
        button: 2,
        buttons: 2,
        which: 3,
        clientX: visualCenter.x,
        clientY: visualCenter.y,
      };
      if (typeof PointerEvent === "function") {
        el.dispatchEvent(new PointerEvent("pointerdown", {
          ...opts,
          pointerId: 1,
          pointerType: "mouse",
          isPrimary: true,
        }));
      }
      el.dispatchEvent(new MouseEvent("mousedown", opts));
      if (typeof PointerEvent === "function") {
        el.dispatchEvent(new PointerEvent("pointerup", {
          ...opts,
          buttons: 0,
          pointerId: 1,
          pointerType: "mouse",
          isPrimary: true,
        }));
      }
      el.dispatchEvent(new MouseEvent("mouseup", { ...opts, buttons: 0 }));
      el.dispatchEvent(new MouseEvent("contextmenu", { ...opts, buttons: 0 }));
      return { success: true, description: `Right clicked on [${action.selector || action.element_id || action.text || el.tagName}]` };
    }

    if (actType === "hover") {
      const opts = { bubbles: true, cancelable: true, view: window };
      el.dispatchEvent(new MouseEvent("mouseover", opts));
      el.dispatchEvent(new MouseEvent("mouseenter", opts));
      return { success: true, description: `Hovered over [${action.selector || action.element_id}]` };
    }

    // ── Fill / Type ──
    if (actType === "fill" || actType === "type_text" || actType === "fill_field") {
      // The inspected target can be a Google Forms question card or wrapper,
      // not the actual input. Resolve only within that same question container
      // and only when exactly one editable control is present.
      let fillTarget = el;
      const isEditable = (node) => {
        if (!node || !node.isConnected) return false;
        const tagName = node.tagName?.toLowerCase();
        const inputType = (node.getAttribute?.("type") || "text").toLowerCase();
        return (
          ((tagName === "input" && !["hidden", "file", "submit", "button", "checkbox", "radio"].includes(inputType)) ||
            tagName === "textarea" ||
            node.isContentEditable ||
            node.getAttribute?.("role") === "textbox") &&
          !node.disabled && !node.readOnly &&
          node.getAttribute("aria-disabled") !== "true" &&
          node.getAttribute("aria-readonly") !== "true"
        );
      };
      if (!isEditable(fillTarget)) {
        const question = el.closest('[role="listitem"], .Qr7Oae, [data-params]') || el;
        const candidates = Array.from(question.querySelectorAll(
          'input:not([type="hidden"]):not([type="file"]):not([type="submit"]):not([type="button"]):not([type="checkbox"]):not([type="radio"]), textarea, [contenteditable="true"], [role="textbox"]'
        )).filter(isEditable);
        if (candidates.length !== 1) {
          return {
            success: false,
            error: candidates.length
              ? "Fill target is ambiguous: multiple editable controls exist in the selected question."
              : "Selected element is not editable and its question container has no editable text field.",
          };
        }
        fillTarget = candidates[0];
      }
      if (!isEditable(fillTarget)) {
        return { success: false, error: "Target field is disabled, read-only, or not an editable text control." };
      }
      // Use the resolved live input from this point onward.
      const target = fillTarget;
      target.scrollIntoView({ behavior: "instant", block: "center" });
      target.focus();
      animateVirtualCursor(target);
      const textToType = String(val ?? "");
      const currentText = target.isContentEditable ? (target.textContent || "") : String(target.value ?? "");
      if (currentText.trim() === textToType.trim()) {
        return {
          success: true,
          description: `Field '${inferLabel(target) || action.field_label || action.label || "target"}' already contains the requested value; left unchanged.`,
          details: { unchanged: true, verified_value: currentText },
        };
      }

      // Use the native value setter so framework-controlled inputs (including
      // Google Forms) observe the update. Character-by-character synthetic
      // typing can take too long and often fails to update controlled fields.
      try {
        const tag = target.tagName.toLowerCase();
        if (tag === "input" || tag === "textarea") {
          const prototype = tag === "textarea" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
          if (setter) setter.call(target, textToType);
          else target.value = textToType;
        } else if (target.isContentEditable) {
          target.textContent = textToType;
        } else {
          return { success: false, error: "Target element is not an editable input." };
        }

        target.dispatchEvent(new InputEvent("input", {
          bubbles: true,
          cancelable: false,
          inputType: "insertText",
          data: textToType,
        }));
        target.dispatchEvent(new Event("change", { bubbles: true }));

        // Verify the value before reporting success.
        const actualValue = target.isContentEditable ? (target.textContent || "") : (target.value ?? "");
        if (String(actualValue).trim() !== textToType.trim()) {
          return { success: false, error: "Field value did not match the requested text after input." };
        }

        // Commit Gmail's autocomplete chip only after confirming the input
        // received the exact requested address (Enter clears the input).
        const isGmailRecipient = location.hostname === "mail.google.com" &&
          target.matches('input[name="to"], input[aria-label="To recipients"], input[aria-label^="To "], input[placeholder="Recipients"]');
        if (isGmailRecipient) {
          await new Promise((resolve) => setTimeout(resolve, 250));
          target.dispatchEvent(new KeyboardEvent("keydown", {
            key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true
          }));
          target.dispatchEvent(new KeyboardEvent("keyup", {
            key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true
          }));
          await new Promise((resolve) => setTimeout(resolve, 200));
        }

        try {
          const originalBg = target.style.backgroundColor;
          const originalBoxShadow = target.style.boxShadow;
          target.style.transition = "background-color 0.2s ease";
          target.style.backgroundColor = "rgba(255, 245, 150, 0.4)";
          target.style.boxShadow = "0 0 0 3px rgba(66, 133, 244, 0.5)";
          setTimeout(() => {
            target.style.backgroundColor = originalBg;
            target.style.boxShadow = originalBoxShadow;
          }, 900);
        } catch (e) {}

        if (action.press_enter || actType === "type_text") {
          target.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
          target.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));

          // On Google Drive (e.g. "New folder" dialog), also click the "Create" button directly
          if ((location.hostname || "").includes("drive.google.com")) {
            const dialog = target.closest('[role="dialog"], dialog, .modal-dialog') || document.querySelector('[role="dialog"]');
            if (dialog) {
              const createBtn = Array.from(dialog.querySelectorAll('button, div[role="button"], span[role="button"]')).find(b => {
                const t = (b.innerText || b.getAttribute("aria-label") || "").trim().toLowerCase();
                return t === "create" || t === "ok" || t === "save";
              });
              if (createBtn) {
                console.log("Automata: Clicking dialog Create button:", createBtn);
                setTimeout(() => createBtn.click(), 120);
              }
            }
          }
        }

        return {
          success: true,
          description: `Filled [${action.selector || action.element_id || target.id || target.name || target.tagName}] with the requested value and verified it.`,
        };
      } catch (err) {
        return { success: false, error: `Could not fill target field: ${err.message}` };
      }
    }

    // ── Select ──
    if (actType === "select" || actType === "select_option") {
      el.focus();
      const tag = el.tagName.toLowerCase();
      if (tag === "select") {
        const optionLabel = action.select_label || action.text || "";
        const optionValue = action.value || "";
        const optionIndex = action.select_index;

        let matched = false;
        for (let i = 0; i < el.options.length; i++) {
          const opt = el.options[i];
          if (
            (optionValue && opt.value === optionValue) ||
            (optionLabel && (opt.text.trim() === optionLabel.trim() || opt.text.toLowerCase().includes(optionLabel.toLowerCase()))) ||
            (optionIndex !== undefined && optionIndex === i)
          ) {
            el.selectedIndex = i;
            matched = true;
            break;
          }
        }
        if (!matched) {
          return {
            success: false,
            error: `Could not find option '${optionLabel || optionValue}'`,
          };
        }
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));

        // Confirm the browser actually retained the requested selection.
        const selected = el.options[el.selectedIndex];
        const verified = Boolean(selected) && (
          (optionValue && selected.value === optionValue) ||
          (optionLabel && selected.text.trim().toLowerCase() === optionLabel.trim().toLowerCase()) ||
          (optionIndex !== undefined && el.selectedIndex === optionIndex)
        );
        return verified
          ? {
              success: true,
              description: `Selected and verified option '${selected.text.trim()}' in [${action.selector || el.id}]`,
              details: { verified_value: selected.value, verified_label: selected.text.trim() },
            }
          : { success: false, error: "Dropdown did not retain the requested option after change events." };
      } else {
        // A custom dropdown click only opens/activates the control; selection
        // must be performed as a separate action against an actual option.
        el.click();
        return {
          success: true,
          description: `Opened custom dropdown [${action.selector || el.id}]; option selection still needs verification.`,
          details: { interaction_only: true },
        };
      }
    }

    // ── Check / Uncheck ──
    if (actType === "check" || actType === "check_box") {
      el.checked = true;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      if (el.checked !== true) {
        return { success: false, error: "Checkbox did not enter the checked state." };
      }
      return {
        success: true,
        description: `Checked and verified [${action.selector || action.element_id || el.id}]`,
        details: { verified_checked: true },
      };
    }

    if (actType === "uncheck") {
      el.checked = false;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      if (el.checked !== false) {
        return { success: false, error: "Checkbox did not enter the unchecked state." };
      }
      return {
        success: true,
        description: `Unchecked and verified [${action.selector || action.element_id || el.id}]`,
        details: { verified_checked: false },
      };
    }

    // ── Radio Button ──
    if (actType === "radio_button") {
      el.checked = true;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      el.click();
      if (el.checked !== true) {
        return { success: false, error: "Radio button did not remain selected after interaction." };
      }
      return {
        success: true,
        description: `Selected and verified radio [${action.radio_name || action.selector || el.id}]`,
        details: { verified_checked: true, group_name: el.name || action.radio_name || null },
      };
    }

    // ── Press Key ──
    if (actType === "press" || actType === "press_key") {
      const target = el || document.activeElement || document.body;
      const rawKey = String(action.key || action.text || "Enter").trim();
      const parts = rawKey.split("+").map((p) => p.trim()).filter(Boolean);
      const baseKey = parts.length ? parts[parts.length - 1] : "Enter";
      const modSet = new Set(parts.slice(0, -1).map((m) => m.toLowerCase()));
      const isShift = Boolean(action.shift || modSet.has("shift") || (baseKey.length === 1 && baseKey !== baseKey.toLowerCase() && baseKey === baseKey.toUpperCase() && /[A-Z]/.test(baseKey)));
      const isAlt = Boolean(action.alt || modSet.has("alt"));
      const isCtrl = Boolean(action.ctrl || modSet.has("ctrl") || modSet.has("control"));
      const isMeta = Boolean(action.meta || modSet.has("meta") || modSet.has("cmd") || modSet.has("command"));

      const specialKeyCodes = {
        enter: { key: "Enter", code: "Enter", keyCode: 13 },
        escape: { key: "Escape", code: "Escape", keyCode: 27 },
        esc: { key: "Escape", code: "Escape", keyCode: 27 },
        tab: { key: "Tab", code: "Tab", keyCode: 9 },
        backspace: { key: "Backspace", code: "Backspace", keyCode: 8 },
        delete: { key: "Delete", code: "Delete", keyCode: 46 },
        del: { key: "Delete", code: "Delete", keyCode: 46 },
        space: { key: " ", code: "Space", keyCode: 32 },
        arrowdown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
        arrowup: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
        arrowleft: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
        arrowright: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
        f2: { key: "F2", code: "F2", keyCode: 113 },
        f10: { key: "F10", code: "F10", keyCode: 121 },
      };
      const mapped = specialKeyCodes[baseKey.toLowerCase()];
      const key = mapped ? mapped.key : (isShift && baseKey.length === 1 ? baseKey.toUpperCase() : baseKey);
      const code = mapped ? mapped.code : (baseKey.length === 1 && /[a-z]/i.test(baseKey) ? `Key${baseKey.toUpperCase()}` : baseKey);
      const keyCode = mapped ? mapped.keyCode : (baseKey.length === 1 ? baseKey.toUpperCase().charCodeAt(0) : 0);
      const kOpts = {
        key,
        code,
        keyCode,
        which: keyCode,
        shiftKey: isShift,
        altKey: isAlt,
        ctrlKey: isCtrl,
        metaKey: isMeta,
        bubbles: true,
        cancelable: true,
      };

      target.dispatchEvent(new KeyboardEvent("keydown", kOpts));
      target.dispatchEvent(new KeyboardEvent("keyup", kOpts));
      window.dispatchEvent(new KeyboardEvent("keydown", kOpts));
      window.dispatchEvent(new KeyboardEvent("keyup", kOpts));
      return { success: true, description: `Pressed key '${rawKey}'` };
    }

    // ── Focus ──
    if (actType === "focus") {
      el.focus();
      return { success: true, description: `Focused [${action.selector || action.element_id}]` };
    }

    // ── Upload ──
    if (actType === "upload" || actType === "upload_file") {
      return await showUploadCatalogModalAndUpload(action);
    }

    // ── Finish ──
    if (actType === "finish") {
      clearBadges();
      return { success: true, description: "Task completed", extracted_data: action.extracted_data };
    }

    return { success: false, error: `Unsupported action type: ${actType}` };
  }

  // ---------------------------------------------------------------------------
  // Lightweight page diagnostics (errors + recent resource failures)
  // ---------------------------------------------------------------------------
  const pageDiagnostics = {
    errors: [],
    lastResourceSnapshotAt: 0,
  };

  window.addEventListener("error", (event) => {
    pageDiagnostics.errors.push({
      type: "javascript_error",
      message: String(event.message || "Script error").slice(0, 240),
      source: String(event.filename || "").slice(0, 200),
      line: Number(event.lineno || 0),
      timestamp: Date.now(),
    });
    if (pageDiagnostics.errors.length > 30) pageDiagnostics.errors.shift();
  });

  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    pageDiagnostics.errors.push({
      type: "unhandled_rejection",
      message: String(reason?.message || reason || "Unhandled promise rejection").slice(0, 240),
      timestamp: Date.now(),
    });
    if (pageDiagnostics.errors.length > 30) pageDiagnostics.errors.shift();
  });

  function collectPageDiagnostics() {
    const resources = performance.getEntriesByType("resource").slice(-80);
    const failedResources = resources
      .filter((entry) => {
        // Resource Timing exposes response status in modern Chromium. When unavailable,
        // do not infer failure from duration or transfer size.
        return Number(entry.responseStatus || 0) >= 400;
      })
      .slice(-20)
      .map((entry) => ({
        url: String(entry.name || "").split("?")[0].slice(0, 240),
        status: Number(entry.responseStatus || 0),
        resource_type: String(entry.initiatorType || "other").slice(0, 40),
        duration_ms: Math.round(entry.duration || 0),
      }));

    return {
      captured_at: Date.now(),
      page_url: window.location.href,
      javascript_errors: pageDiagnostics.errors.slice(-15),
      failed_resources: failedResources,
      resource_timing_supported: resources.some((entry) => "responseStatus" in entry),
    };
  }

  // ---------------------------------------------------------------------------
  // Message Listener (from background.js)
  // ---------------------------------------------------------------------------

  const LOCKED_EVENT_TYPES = [
    "pointerdown", "pointerup", "pointermove", "pointercancel",
    "mousedown", "mouseup", "click", "dblclick", "auxclick", "contextmenu",
    "wheel", "touchstart", "touchmove", "touchend", "touchcancel",
    "dragstart", "drag", "dragenter", "dragover", "drop",
    "selectstart", "submit",
    "keydown", "keypress", "keyup", "beforeinput", "input", "paste", "cut"
  ];
  let agentUiLocked = false;
  // CDP input is trusted browser input. Permit it only during the short window
  // explicitly opened by background.js for an agent pointer action.
  let nativeAgentInputActive = false;
  let _agentScrolling = false;
  let lockObserver = null;
  let originalOverflow = null;
  let originalUserSelect = null;
  let lockPulseTimer = null;

  function withLockShieldBypassed(fn) {
    const border = document.getElementById?.("ai-agent-running-border");
    const prevPointerEvents = border ? border.style.pointerEvents : "";
    if (border && prevPointerEvents !== "none") {
      border.style.pointerEvents = "none";
    }
    try {
      return fn();
    } finally {
      if (border) {
        border.style.pointerEvents = agentUiLocked && !nativeAgentInputActive ? "auto" : (prevPointerEvents || "none");
      }
    }
  }

  function syncLockShieldInteractivity() {
    const border = document.getElementById?.("ai-agent-running-border");
    if (border) {
      border.style.pointerEvents = agentUiLocked && !nativeAgentInputActive ? "auto" : "none";
    }
  }

  function pulseLockIndicator() {
    const indicator = document.getElementById?.("ai-agent-ui-lock");
    if (!indicator || !agentUiLocked) return;
    indicator.style.boxShadow = "0 0 0 2px rgba(52, 211, 153, 0.7), 0 6px 22px rgba(0, 0, 0, 0.35)";
    if (lockPulseTimer !== null) clearTimeout(lockPulseTimer);
    lockPulseTimer = setTimeout(() => {
      lockPulseTimer = null;
      if (indicator.isConnected) {
        indicator.style.boxShadow = "0 6px 22px rgba(0, 0, 0, 0.22)";
      }
    }, 350);
  }

  function handleAgentLockEvent(event) {
    if (!agentUiLocked || !event.isTrusted || nativeAgentInputActive) return;

    // Emergency escape hatch if the extension disconnects while the page is locked.
    if (event.type === "keydown" && event.key === "Escape" && event.altKey && event.shiftKey) {
      unlockUI();
      return;
    }
    if (event.cancelable) event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation();
    if (event.type === "pointerdown" || event.type === "mousedown" || event.type === "keydown") {
      pulseLockIndicator();
    }
  }

  function applyFrameScrollLock() {
    if (!agentUiLocked || _agentScrolling) return;
    const html = document.documentElement;
    const body = document.body;
    if (!originalOverflow) {
      originalOverflow = {
        html: html ? html.style.getPropertyValue("overflow") : "",
        htmlPriority: html ? html.style.getPropertyPriority("overflow") : "",
        body: body ? body.style.getPropertyValue("overflow") : "",
        bodyPriority: body ? body.style.getPropertyPriority("overflow") : "",
      };
    }
    if (!originalUserSelect && html) {
      originalUserSelect = {
        val: html.style.getPropertyValue("user-select"),
        prio: html.style.getPropertyPriority("user-select"),
      };
    }
    if (html) {
      html.style.setProperty("overflow", "hidden", "important");
      html.style.setProperty("user-select", "none", "important");
    }
    if (body) body.style.setProperty("overflow", "hidden", "important");
  }

  function restoreFrameScrollLock() {
    const html = document.documentElement;
    const body = document.body;
    if (originalOverflow) {
      if (html) {
        if (originalOverflow.html) html.style.setProperty("overflow", originalOverflow.html, originalOverflow.htmlPriority);
        else html.style.removeProperty("overflow");
      }
      if (body) {
        if (originalOverflow.body) body.style.setProperty("overflow", originalOverflow.body, originalOverflow.bodyPriority);
        else body.style.removeProperty("overflow");
      }
      originalOverflow = null;
    }
    if (!_agentScrolling && originalUserSelect !== null && html) {
      if (originalUserSelect.val) html.style.setProperty("user-select", originalUserSelect.val, originalUserSelect.prio);
      else html.style.removeProperty("user-select");
      originalUserSelect = null;
    }
  }

  async function withScrollUnlockedForAgent(fn) {
    const wasLocked = agentUiLocked;
    _agentScrolling = true;
    if (wasLocked) restoreFrameScrollLock();
    try {
      return await fn();
    } finally {
      _agentScrolling = false;
      if (agentUiLocked) applyFrameScrollLock();
    }
  }

  function broadcastLockCommandToFrames(root, command) {
    const frames = [];
    if (root?.matches?.("iframe,frame")) frames.push(root);
    if (root?.querySelectorAll) frames.push(...root.querySelectorAll("iframe,frame"));
    frames.forEach((frame) => {
      const notify = () => {
        try { frame.contentWindow?.postMessage({ __aiAgentLockCommand: true, command }, "*"); } catch (e) {}
      };
      if (command === "lock_ui") {
        frame.addEventListener?.("load", notify, { once: true });
      }
      notify();
    });
  }

  // Full-screen task-tab interaction lock while the agent is actively executing.
  // The indicator deliberately uses the agent's dark green / mint palette.
  function lockUI() {
    agentUiLocked = true;

    // Install capture listeners in EVERY frame. Google Forms and file-upload
    // flows can host interactive controls inside cross-origin child frames.
    LOCKED_EVENT_TYPES.forEach((type) => {
      window.removeEventListener(type, handleAgentLockEvent, true);
      document.removeEventListener(type, handleAgentLockEvent, true);
      window.addEventListener(type, handleAgentLockEvent, true);
      document.addEventListener(type, handleAgentLockEvent, true);
    });
    applyFrameScrollLock();

    let isTopFrame = false;
    try { isTopFrame = window.top === window; } catch (e) {}
    if (isTopFrame) {
      let border = document.getElementById?.("ai-agent-running-border");
      if (!border) {
        border = document.createElement("div");
        border.id = "ai-agent-running-border";
      }
      Object.assign(border.style, {
        position: "fixed",
        inset: "0",
        width: "100vw",
        height: "100vh",
        zIndex: "2147483647",
        border: "3px solid rgba(52, 211, 153, 0.92)",
        boxShadow: "inset 0 0 0 1px rgba(167, 243, 208, 0.3), inset 0 0 18px rgba(52, 211, 153, 0.12)",
        borderRadius: "2px",
        background: "rgba(8, 20, 16, 0.04)",
        pointerEvents: nativeAgentInputActive ? "none" : "auto",
        cursor: "not-allowed",
        userSelect: "none",
        touchAction: "none",
        boxSizing: "border-box",
      });
      const rootContainer = document.documentElement || document.body;
      if (rootContainer && border.parentNode !== rootContainer) {
        rootContainer.appendChild(border);
      }

      let indicator = document.getElementById?.("ai-agent-ui-lock");
      if (!indicator) {
        indicator = document.createElement("div");
        indicator.id = "ai-agent-ui-lock";
        indicator.setAttribute("role", "status");
        indicator.setAttribute("aria-live", "polite");
        indicator.setAttribute("title", "Screen locked while AI agent is running (Alt+Shift+Esc emergency unlock)");
        Object.assign(indicator.style, {
          position: "fixed", top: "12px", right: "16px", zIndex: "2147483647",
          display: "inline-flex", alignItems: "center", gap: "8px",
          padding: "8px 12px", borderRadius: "10px",
          border: "1px solid rgba(52, 211, 153, 0.42)",
          background: "rgba(8, 20, 16, 0.96)", color: "#a7f3d0",
          font: "600 12px/1.2 system-ui, -apple-system, sans-serif",
          letterSpacing: "0.01em", boxShadow: "0 6px 22px rgba(0, 0, 0, 0.22)",
          transition: "box-shadow 0.2s ease",
          pointerEvents: "none", userSelect: "none", boxSizing: "border-box",
        });
        const dot = document.createElement("span");
        Object.assign(dot.style, {
          width: "7px", height: "7px", flex: "0 0 7px",
          borderRadius: "50%", background: "#34d399",
          boxShadow: "0 0 8px rgba(52, 211, 153, 0.65)",
        });
        const label = document.createElement("span");
        label.textContent = "AI agent running •";
        indicator.append(dot, label);
      }
      if (rootContainer && indicator.parentNode !== rootContainer) {
        rootContainer.appendChild(indicator);
      }

      // Re-attach the overlay if a single-page app replaces the document body
      // or a page framework removes injected nodes during a rerender.
      if (lockObserver) lockObserver.disconnect();
      if (typeof MutationObserver !== "undefined" && document.documentElement) {
        lockObserver = new MutationObserver((mutations) => {
          if (!agentUiLocked) return;
          const root = document.documentElement;
          if (root && !document.getElementById("ai-agent-running-border")) {
            root.appendChild(border);
          }
          if (root && !document.getElementById("ai-agent-ui-lock")) {
            root.appendChild(indicator);
          }
          syncLockShieldInteractivity();
          applyFrameScrollLock();
          mutations.forEach((mutation) => {
            mutation.addedNodes.forEach((node) => {
              if (node && node.nodeType === 1 && (node.matches?.("iframe,frame") || node.querySelector?.("iframe,frame"))) {
                broadcastLockCommandToFrames(node, "lock_ui");
              }
            });
          });
        });
        lockObserver.observe(document.documentElement, { childList: true, subtree: true });
      }
      broadcastLockCommandToFrames(document, "lock_ui");
    }

    return Boolean(
      agentUiLocked &&
      LOCKED_EVENT_TYPES.every((type) => typeof type === "string") &&
      (!isTopFrame || Boolean(document.getElementById?.("ai-agent-running-border")))
    );
  }
  function unlockUI() {
    agentUiLocked = false;
    nativeAgentInputActive = false;
    _agentScrolling = false;
    if (lockPulseTimer !== null) {
      clearTimeout(lockPulseTimer);
      lockPulseTimer = null;
    }
    if (lockObserver) {
      lockObserver.disconnect();
      lockObserver = null;
    }
    const indicator = document.getElementById?.("ai-agent-ui-lock");
    if (indicator) indicator.remove();
    const border = document.getElementById?.("ai-agent-running-border");
    if (border) border.remove();
    LOCKED_EVENT_TYPES.forEach((type) => {
      window.removeEventListener(type, handleAgentLockEvent, true);
      document.removeEventListener(type, handleAgentLockEvent, true);
    });
    restoreFrameScrollLock();
    broadcastLockCommandToFrames(document, "unlock_ui");
  }

  // Background worker can broadcast lock commands into every frame. The
  // namespaced event is dispatched in the extension isolated world, not by page JS.
  window.addEventListener("ai-agent-ui-lock-command", (event) => {
    const command = event.detail?.command;
    if (command === "lock_ui") {
      const locked = lockUI();
      event.detail.result = locked;
    } else if (command === "unlock_ui") {
      unlockUI();
      event.detail.result = true;
    }
  });

  // Handle file injection inside child iframes (Google Drive Picker, custom iframe uploaders)
  async function handleChildFrameUpload(action) {
    try {
      const fileName = action.file_name;
      if (!fileName || !action.file_base64) return;
      let fileType = action.file_type || "application/octet-stream";
      let bytes = action._bytes;
      if (!bytes || bytes.length === 0) {
        const binaryString = atob(action.file_base64);
        bytes = new Uint8Array(binaryString.length);
        for (let i = 0; i < binaryString.length; i++) {
          bytes[i] = binaryString.charCodeAt(i);
        }
      }

      // Propagate to any subframes within this child frame
      broadcastUploadToFrames(action);

      const injectedInput = attemptFileInjectionOnDocument(document, bytes, fileName, fileType);
      try {
        const injectedMsg = {
          __aiAgentUploadInjected: true,
          fileName: fileName,
          inputFound: Boolean(injectedInput),
        };
        window.parent?.postMessage(injectedMsg, "*");
        if (window.top && window.top !== window.parent) {
          window.top.postMessage(injectedMsg, "*");
        }
      } catch (e) {}

      // Monitor for completion inside the child iframe
      const started = Date.now();
      const checkInterval = setInterval(() => {
        try {
          const pageText = (document.body?.innerText || "").toLowerCase();
          const progressBars = Array.from(document.querySelectorAll('[role="progressbar"], .progress-bar, [aria-busy="true"]')).filter((node) => {
            const style = window.getComputedStyle(node);
            return style.display !== "none" && style.visibility !== "hidden";
          });
          const done = progressBars.length === 0 && (
            pageText.includes(fileName.toLowerCase()) ||
            /upload complete|uploaded successfully|file uploaded|upload finished|done/i.test(pageText)
          );
          if (done || Date.now() - started > 35000) {
            clearInterval(checkInterval);
            if (done) {
              const completeMsg = {
                __aiAgentUploadComplete: true,
                fileName: fileName,
              };
              window.parent?.postMessage(completeMsg, "*");
              if (window.top && window.top !== window.parent) {
                window.top.postMessage(completeMsg, "*");
              }
            }
          }
        } catch (e) {
          clearInterval(checkInterval);
        }
      }, 400);
    } catch (err) {
      console.warn("[AI Agent] Child frame upload error:", err);
    }
  }

  // Also receive lock state from the parent frame for iframes created after
  // the initial lock broadcast (Google Forms can create upload/auth frames late).
  window.addEventListener("message", (event) => {
    if (event.data?.__aiAgentLockCommand) {
      if (event.data.command === "lock_ui") lockUI();
      else if (event.data.command === "unlock_ui") unlockUI();
    }
    if (event.data?.__aiAgentNativeInputCommand) {
      nativeAgentInputActive = Boolean(event.data.enabled);
      syncLockShieldInteractivity();
      // Forward the scoped permission through nested frames as well.
      try {
        document.querySelectorAll("iframe,frame").forEach((frame) => {
          try {
            frame.contentWindow?.postMessage({
              __aiAgentNativeInputCommand: true,
              enabled: nativeAgentInputActive,
            }, "*");
          } catch (e) {}
        });
      } catch (e) {}
    }
    if (event.data?.__aiAgentUploadCommand && event.data.action) {
      handleChildFrameUpload(event.data.action);
    }
    if (event.data?.__aiAgentFrameReady && window.__activeUploadAction) {
      try {
        const payload = toSerializableUploadAction(window.__activeUploadAction);
        if (payload) {
          event.source?.postMessage({
            __aiAgentUploadCommand: true,
            action: payload,
          }, "*");
        }
      } catch (e) {}
    }
  });

  if (window !== window.top) {
    try {
      window.parent?.postMessage({ __aiAgentFrameReady: true, frameUrl: location.href }, "*");
    } catch (e) {}
  }

  let _maskedElements = [];

  function maskSensitiveElements() {
    _maskedElements = [];
    const sensitiveSelectors = [
      'input[type="password"]',
      'input[autocomplete*="password"]',
      'input[autocomplete*="one-time-code"]',
      '[data-sensitive="true"]',
      'input[name*="password" i]',
      'input[name*="otp" i]',
      'input[name*="cvv" i]',
      'input[name*="ssn" i]',
    ];
    try {
      const nodes = document.querySelectorAll(sensitiveSelectors.join(","));
      nodes.forEach(el => {
        _maskedElements.push({
          element: el,
          originalFilter: el.style.filter,
          originalColor: el.style.color,
          originalBg: el.style.backgroundColor,
        });
        el.style.setProperty("filter", "blur(10px)", "important");
        el.style.setProperty("color", "transparent", "important");
        el.style.setProperty("background-color", "#000", "important");
      });
    } catch (_) {}
  }

  function unmaskSensitiveElements() {
    try {
      _maskedElements.forEach(item => {
        if (item.element) {
          item.element.style.filter = item.originalFilter || "";
          item.element.style.color = item.originalColor || "";
          item.element.style.backgroundColor = item.originalBg || "";
        }
      });
    } catch (_) {}
    _maskedElements = [];
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    let isTopFrame = false;
    try {
      isTopFrame = window.top === window;
    } catch (e) {
      isTopFrame = false;
    }

    if (message.type === "inspect_dom" && !isTopFrame) {
      // Child frames must NEVER answer tab-level DOM inspection.
      // Returning false immediately releases the message channel in this frame.
      return false;
    }

    if (message.type === "ping") {
      sendResponse({
        success: true,
        pong: true,
        is_top_frame: isTopFrame,
        url: window.location.href,
      });
      return false;
    }

    (async () => {
      try {
        if (message.type === "inspect_dom") {
          const domData = await inspectPageDOM(Boolean(message.show_badges));
          domData.is_top_frame = true;
          domData.diagnostics = collectPageDiagnostics();
          sendResponse({ success: true, data: domData });
        } else if (message.type === "clear_badges") {
          clearBadges();
          sendResponse({ success: true });
        } else if (message.type === "resolve_native_click_target") {
          const nativeAction = message.action || {};
          const rawTarget = findTargetElement(nativeAction);
          const target = rawTarget ? getActionableElement(rawTarget, String(nativeAction.action || "click").toLowerCase()) : null;
          if (!target || !isVisibleActionTarget(target)) {
            sendResponse({ success: false, error: "Could not resolve a unique visible target for native pointer input." });
            return;
          }

          // Bring the target into the viewport only if clipped/off-screen so floating menus are not dismissed by scroll events.
          const initialRect = target.getBoundingClientRect();
          const needsScroll = (
            initialRect.top < 4 ||
            initialRect.bottom > window.innerHeight - 4 ||
            initialRect.left < 4 ||
            initialRect.right > window.innerWidth - 4
          );
          if (needsScroll) {
            await withScrollUnlockedForAgent(async () => {
              target.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
              await new Promise((resolve) => setTimeout(resolve, 50));
            });
          }
          if (!isCenterHitTarget(target)) {
            sendResponse({ success: false, error: "Native click target is obscured or its center is not hit-testable." });
            return;
          }

          const center = getElementVisualCenter(target);
          const x = center.x;
          const y = center.y;
          if (x < 0 || y < 0 || x >= window.innerWidth || y >= window.innerHeight) {
            sendResponse({ success: false, error: "Native click target is outside the visible viewport." });
            return;
          }

          const accessibleName = getAccessibleName(target) || target.innerText?.trim() || target.getAttribute("title") || "";
          sendResponse({
            success: true,
            data: {
              x, y,
              target: String(accessibleName).slice(0, 160),
              button: (String(nativeAction.action || "").toLowerCase() === "right_click" || nativeAction.button === "right") ? "right" : "left",
            },
          });
        } else if (message.type === "execute_action") {
          const result = await executeAction(message.action || {});
          sendResponse(result);
        } else if (message.type === "native_input_state") {
          nativeAgentInputActive = Boolean(message.enabled);
          syncLockShieldInteractivity();
          // Propagate the short-lived permission to same-origin and cross-origin
          // child frames, where the lock listeners are installed independently.
          try {
            document.querySelectorAll("iframe,frame").forEach((frame) => {
              try {
                frame.contentWindow?.postMessage({
                  __aiAgentNativeInputCommand: true,
                  enabled: nativeAgentInputActive,
                }, "*");
              } catch (e) {}
            });
          } catch (e) {}
          sendResponse({ success: true, data: { enabled: nativeAgentInputActive } });
        } else if (message.type === "lock_ui") {
          const locked = lockUI();
          sendResponse({
            success: locked,
            data: { locked, lock_element: "ai-agent-running-border" },
            error: locked ? undefined : "Task-tab interaction overlay could not be installed.",
          });
        } else if (message.type === "unlock_ui") {
          unlockUI();
          sendResponse({ success: true });
        } else if (message.type === "mask_sensitive_elements") {
          maskSensitiveElements();
          sendResponse({ success: true });
        } else if (message.type === "unmask_sensitive_elements") {
          unmaskSensitiveElements();
          sendResponse({ success: true });
        } else {
          sendResponse({ success: false, error: `Unknown message type: ${message.type}` });
        }
      } catch (err) {
        sendResponse({ success: false, error: err.message || String(err) });
      }
    })();
    return true; // Keep message channel open for async response
  });

  // Set only after the runtime message listener has been registered.
  window.__AI_AGENT_CONTENT_SCRIPT_READY__ = true;
})();
