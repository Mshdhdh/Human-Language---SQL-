(() => {
  const state = {
    sessionId: null,
    historyTurns: 0,
    turnCounter: 0,
    busy: false,
  };

  const els = {
    engineBadge: document.getElementById("engine-badge"),
    engineBadgeText: document.getElementById("engine-badge-text"),
    newSessionBtn: document.getElementById("new-session-btn"),
    examplesList: document.getElementById("examples-list"),
    schemaTree: document.getElementById("schema-tree"),
    timeline: document.getElementById("timeline"),
    emptyState: document.getElementById("empty-state"),
    askForm: document.getElementById("ask-form"),
    questionInput: document.getElementById("question-input"),
    askSubmitBtn: document.getElementById("ask-submit-btn"),
    sessionBar: document.getElementById("session-context-bar"),
    sessionText: document.getElementById("session-context-text"),
    resetContextBtn: document.getElementById("reset-context-btn"),
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function updateSessionBar() {
    if (state.sessionId && state.historyTurns > 0) {
      els.sessionBar.classList.remove("hidden");
      els.sessionText.textContent = `Follow-up context active (${state.historyTurns} completed ${state.historyTurns === 1 ? "query" : "queries"} in session)`;
    } else {
      els.sessionBar.classList.add("hidden");
    }
  }

  function resetSession() {
    state.sessionId = null;
    state.historyTurns = 0;
    state.turnCounter = 0;
    els.timeline.innerHTML = "";
    els.timeline.appendChild(els.emptyState);
    els.emptyState.classList.remove("hidden");
    updateSessionBar();
    els.questionInput.focus();
  }

  function setBusy(isBusy) {
    state.busy = isBusy;
    els.askSubmitBtn.disabled = isBusy;
    els.questionInput.disabled = isBusy;
  }

  async function loadHealth() {
    try {
      const res = await fetch("/api/health");
      const data = await res.json();
      els.engineBadge.classList.remove("is-llm", "is-heuristic");
      if (data.provider === "heuristic") {
        els.engineBadge.classList.add("is-heuristic");
        els.engineBadgeText.textContent = "Offline Heuristic Mode";
      } else {
        els.engineBadge.classList.add("is-llm");
        const prov = data.provider.charAt(0).toUpperCase() + data.provider.slice(1);
        els.engineBadgeText.textContent = `${data.model} • ${prov}`;
      }
    } catch {
      els.engineBadgeText.textContent = "API Unavailable";
    }
  }

  async function loadSchemaAndExamples() {
    try {
      const res = await fetch("/api/schema");
      const data = await res.json();
      renderExamples(data.examples || []);
      renderSchema(data.tables || []);
    } catch {
      els.schemaTree.appendChild(el("div", "error-banner", "Failed to load schema."));
    }
  }

  function renderExamples(examples) {
    els.examplesList.innerHTML = "";
    for (const ex of examples) {
      const btn = el("button", "example-card");
      btn.type = "button";

      const top = el("div", "example-top");
      top.appendChild(el("span", "example-title", ex.label));
      const badgeClass = ex.kind === "ambiguous" ? "badge badge-ambiguous" : "badge badge-clear";
      top.appendChild(el("span", badgeClass, ex.kind));

      btn.appendChild(top);
      btn.appendChild(el("div", "example-hint", ex.hint));
      btn.addEventListener("click", () => {
        if (state.busy) return;
        els.questionInput.value = ex.question;
        submitQuestion(ex.question);
      });
      els.examplesList.appendChild(btn);
    }
  }

  function renderSchema(tables) {
    els.schemaTree.innerHTML = "";
    for (const tbl of tables) {
      const card = el("div", "schema-table");
      const head = el("div", "schema-table-head");
      head.appendChild(el("span", null, tbl.name));
      head.appendChild(el("span", "muted-tag", `${tbl.row_count} rows`));
      card.appendChild(head);

      const colsWrap = el("div", "schema-cols");
      for (const col of tbl.columns) {
        const colDiv = el("div", "schema-col");
        const row = el("div", "schema-col-row");
        const nameSpan = el("span", "col-name", col.primary_key ? `${col.name} (PK)` : col.name);
        row.appendChild(nameSpan);
        row.appendChild(el("span", "col-type", col.type));
        colDiv.appendChild(row);

        if (col.sample_values && col.sample_values.length > 0) {
          const chips = el("div", "sample-chips");
          for (const val of col.sample_values) {
            chips.appendChild(el("span", "sample-chip", val));
          }
          colDiv.appendChild(chips);
        }
        colsWrap.appendChild(colDiv);
      }
      card.appendChild(colsWrap);
      els.schemaTree.appendChild(card);
    }
  }

  function renderSqlHighlighted(sqlText) {
    const pre = el("pre", "sql-code");
    const tokenRe = /('(?:''|[^'])*'|\b(?:SELECT|FROM|JOIN|LEFT|RIGHT|INNER|ON|WHERE|AND|OR|NOT|IN|IS|NULL|GROUP|BY|ORDER|ASC|DESC|LIMIT|AS|WITH|HAVING|DISTINCT|CASE|WHEN|THEN|ELSE|END|SUM|COUNT|AVG|MIN|MAX|DATE|COALESCE)\b|\b\d+(?:\.\d+)?\b)/gi;
    let lastIndex = 0;
    let match;
    while ((match = tokenRe.exec(sqlText)) !== null) {
      if (match.index > lastIndex) {
        pre.appendChild(document.createTextNode(sqlText.slice(lastIndex, match.index)));
      }
      const tok = match[0];
      if (tok.startsWith("'")) {
        pre.appendChild(el("span", "sql-str", tok));
      } else if (/^\d/.test(tok)) {
        pre.appendChild(el("span", "sql-num", tok));
      } else {
        pre.appendChild(el("span", "sql-kw", tok.toUpperCase()));
      }
      lastIndex = tokenRe.lastIndex;
    }
    if (lastIndex < sqlText.length) {
      pre.appendChild(document.createTextNode(sqlText.slice(lastIndex)));
    }
    return pre;
  }

  function renderPipeline(status, hadClarification) {
    const bar = el("div", "pipeline");
    const steps = [
      { label: "1. Ambiguity Check", cls: "done" },
      {
        label: "2. Clarification",
        cls: status === "clarify" ? "active" : hadClarification ? "done" : "",
      },
      { label: "3. Guarded SQL", cls: status === "ready" ? "done" : "" },
      { label: "4. Results", cls: status === "ready" ? "done" : "" },
    ];
    for (const s of steps) {
      if (s.label === "2. Clarification" && status === "ready" && !hadClarification) {
        const skip = el("span", "pipe-step done", "2. Unambiguous");
        bar.appendChild(skip);
      } else {
        bar.appendChild(el("span", `pipe-step ${s.cls}`.trim(), s.label));
      }
    }
    return bar;
  }

  function formatCell(val) {
    if (val === null || val === undefined) return "—";
    if (typeof val === "number") {
      return Number.isInteger(val) ? val.toLocaleString() : val.toLocaleString(undefined, { maximumFractionDigits: 2 });
    }
    return String(val);
  }

  function isNumericColumn(rows, colIdx) {
    let seen = false;
    for (const r of rows) {
      const v = r[colIdx];
      if (v === null || v === undefined) continue;
      if (typeof v !== "number") return false;
      seen = true;
    }
    return seen;
  }

  function downloadCsv(columns, rows) {
    const esc = (v) => {
      const s = v === null || v === undefined ? "" : String(v);
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const lines = [columns.map(esc).join(",")];
    for (const row of rows) {
      lines.push(row.map(esc).join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "ask-sql-results.csv";
    a.click();
    URL.revokeObjectURL(url);
  }

  function createTurnCard(questionText) {
    els.emptyState.classList.add("hidden");
    state.turnCounter += 1;

    const card = el("div", "turn-card");
    const head = el("div", "turn-question");
    const left = el("div", "turn-q-left");
    left.appendChild(el("span", "turn-num", `Q${state.turnCounter}`));
    left.appendChild(el("span", "turn-q-text", questionText));
    head.appendChild(left);

    const statusTag = el("span", "muted-tag", "Analyzing...");
    head.appendChild(statusTag);
    card.appendChild(head);

    const body = el("div", "turn-body");
    const loader = el("div", "loading-row");
    loader.appendChild(el("span", "spinner"));
    loader.appendChild(el("span", null, "Checking for ambiguity and preparing query..."));
    body.appendChild(loader);
    card.appendChild(body);

    els.timeline.appendChild(card);
    els.timeline.scrollTop = els.timeline.scrollHeight;
    return { card, body, statusTag };
  }

  function renderClarifyView(turn, data, hadClarification) {
    turn.statusTag.textContent = "Needs Clarification";
    turn.body.innerHTML = "";
    turn.body.appendChild(renderPipeline("clarify", hadClarification));

    const box = el("div", "clarify-box");
    const header = el("div", "clarify-header");
    header.appendChild(el("h3", null, "Clarification required before generating SQL"));
    header.appendChild(el("span", "badge badge-info", data.model || "engine"));
    box.appendChild(header);

    const selectedAnswers = {};

    for (const q of data.questions) {
      const qWrap = el("div", "clarify-q");
      qWrap.appendChild(el("label", null, q.text));

      const pills = el("div", "option-pills");
      const customInput = el("input", "custom-answer-input");
      customInput.type = "text";
      customInput.placeholder = "Or type a custom answer...";

      const pillEls = [];
      for (const opt of q.options || []) {
        const pill = el("button", "option-pill", opt);
        pill.type = "button";
        pill.addEventListener("click", () => {
          for (const p of pillEls) p.classList.remove("selected");
          pill.classList.add("selected");
          customInput.value = "";
          selectedAnswers[q.id] = opt;
        });
        pillEls.push(pill);
        pills.appendChild(pill);
      }

      customInput.addEventListener("input", () => {
        for (const p of pillEls) p.classList.remove("selected");
        const val = customInput.value.trim();
        if (val) {
          selectedAnswers[q.id] = val;
        } else {
          delete selectedAnswers[q.id];
        }
      });

      qWrap.appendChild(pills);
      if (data.provider !== "heuristic") {
        qWrap.appendChild(customInput);
      }
      box.appendChild(qWrap);
    }

    const submitRow = el("div", "meta-strip");
    const submitBtn = el("button", "btn btn-primary", "Submit Clarification");
    submitBtn.type = "button";
    const warnMsg = el("span", "example-hint hidden", "Please answer all clarification questions above.");
    warnMsg.style.color = "#fda4af";

    submitBtn.addEventListener("click", async () => {
      const missing = data.questions.some((q) => !selectedAnswers[q.id]);
      if (missing) {
        warnMsg.classList.remove("hidden");
        return;
      }
      warnMsg.classList.add("hidden");
      submitBtn.disabled = true;
      submitBtn.textContent = "Running...";
      await submitClarification(turn, data.session_id, selectedAnswers);
    });

    submitRow.appendChild(submitBtn);
    submitRow.appendChild(warnMsg);
    box.appendChild(submitRow);
    turn.body.appendChild(box);
    els.timeline.scrollTop = els.timeline.scrollHeight;
  }

  function renderReadyView(turn, data, hadClarification) {
    turn.statusTag.textContent = `${data.row_count} row${data.row_count === 1 ? "" : "s"} • ${data.execution_ms} ms`;
    turn.body.innerHTML = "";
    turn.body.appendChild(renderPipeline("ready", hadClarification));

    // Metadata badges
    const meta = el("div", "meta-strip");
    meta.appendChild(el("span", "badge badge-clear", data.model || data.mode));
    meta.appendChild(el("span", "badge badge-info", `${data.row_count} rows`));
    meta.appendChild(el("span", "badge badge-info", `${data.execution_ms} ms`));
    if (data.repaired) {
      meta.appendChild(el("span", "badge badge-ambiguous", "SQL Auto-Repaired"));
    }
    if (data.truncated) {
      meta.appendChild(el("span", "badge badge-warn", "Truncated at 200 rows"));
    }
    if (data.fallback_reason) {
      meta.appendChild(el("span", "badge badge-warn", "Fallback Used"));
    }
    turn.body.appendChild(meta);

    // Assumptions
    const assumptionsBox = el("div", "assumptions-box");
    assumptionsBox.appendChild(el("div", "assumptions-title", "Explicit Assumptions"));
    const aList = el("div", "assumptions-list");
    if (data.assumptions && data.assumptions.length > 0) {
      for (const a of data.assumptions) {
        aList.appendChild(el("span", "assumption-chip", a));
      }
    } else {
      aList.appendChild(el("span", "assumption-chip", "None — fully specified by question & clarifications"));
    }
    assumptionsBox.appendChild(aList);
    turn.body.appendChild(assumptionsBox);

    // SQL box
    const sqlBox = el("div", "sql-box");
    const sqlBar = el("div", "sql-toolbar");
    sqlBar.appendChild(el("span", null, "Generated Read-Only SQL (SQLite)"));
    const copyBtn = el("button", "btn btn-secondary btn-sm", "Copy SQL");
    copyBtn.type = "button";
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(data.sql);
        copyBtn.textContent = "Copied!";
        setTimeout(() => { copyBtn.textContent = "Copy SQL"; }, 1500);
      } catch {
        copyBtn.textContent = "Copy failed";
      }
    });
    sqlBar.appendChild(copyBtn);
    sqlBox.appendChild(sqlBar);
    sqlBox.appendChild(renderSqlHighlighted(data.sql));
    turn.body.appendChild(sqlBox);

    // Results toolbar (Table / Chart + Exports)
    const numericColIdx = data.columns.findIndex((_, idx) => idx > 0 && isNumericColumn(data.rows, idx));
    const canChart = data.rows.length > 0 && data.columns.length >= 2 && numericColIdx !== -1;

    const resultsHeader = el("div", "results-header");
    const tabs = el("div", "view-tabs");
    const tableTab = el("button", "view-tab active", "Table");
    tableTab.type = "button";
    const chartTab = el("button", "view-tab", "Chart");
    chartTab.type = "button";
    chartTab.disabled = !canChart;
    tabs.appendChild(tableTab);
    tabs.appendChild(chartTab);
    resultsHeader.appendChild(tabs);

    const exportWrap = el("div", "export-actions");
    const csvBtn = el("button", "btn btn-secondary btn-sm", "Export CSV");
    csvBtn.type = "button";
    csvBtn.addEventListener("click", () => downloadCsv(data.columns, data.rows));
    const jsonBtn = el("button", "btn btn-secondary btn-sm", "Copy JSON");
    jsonBtn.type = "button";
    jsonBtn.addEventListener("click", async () => {
      const objects = data.rows.map((r) => {
        const obj = {};
        data.columns.forEach((c, i) => { obj[c] = r[i]; });
        return obj;
      });
      await navigator.clipboard.writeText(JSON.stringify(objects, null, 2));
      jsonBtn.textContent = "Copied!";
      setTimeout(() => { jsonBtn.textContent = "Copy JSON"; }, 1500);
    });
    exportWrap.appendChild(csvBtn);
    exportWrap.appendChild(jsonBtn);
    resultsHeader.appendChild(exportWrap);
    turn.body.appendChild(resultsHeader);

    const viewContainer = el("div");
    turn.body.appendChild(viewContainer);

    let sortCol = -1;
    let sortAsc = true;

    function drawTable() {
      viewContainer.innerHTML = "";
      if (data.rows.length === 0) {
        viewContainer.appendChild(el("div", "assumptions-box", "Query executed cleanly and returned 0 rows."));
        return;
      }
      const wrap = el("div", "table-wrap");
      const table = el("table", "data-table");
      const thead = el("thead");
      const trHead = el("tr");
      const numFlags = data.columns.map((_, i) => isNumericColumn(data.rows, i));

      data.columns.forEach((col, colIdx) => {
        const th = el("th", null, sortCol === colIdx ? `${col} ${sortAsc ? "▲" : "▼"}` : col);
        th.addEventListener("click", () => {
          if (sortCol === colIdx) {
            sortAsc = !sortAsc;
          } else {
            sortCol = colIdx;
            sortAsc = true;
          }
          drawTable();
        });
        trHead.appendChild(th);
      });
      thead.appendChild(trHead);
      table.appendChild(thead);

      const sortedRows = [...data.rows];
      if (sortCol !== -1) {
        sortedRows.sort((a, b) => {
          const av = a[sortCol];
          const bv = b[sortCol];
          if (av === bv) return 0;
          if (av === null || av === undefined) return 1;
          if (bv === null || bv === undefined) return -1;
          if (typeof av === "number" && typeof bv === "number") {
            return sortAsc ? av - bv : bv - av;
          }
          return sortAsc ? String(av).localeCompare(String(bv)) : String(bv).localeCompare(String(av));
        });
      }

      const tbody = el("tbody");
      for (const row of sortedRows) {
        const tr = el("tr");
        row.forEach((cell, idx) => {
          tr.appendChild(el("td", numFlags[idx] ? "num-cell" : null, formatCell(cell)));
        });
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      viewContainer.appendChild(wrap);
    }

    function drawChart() {
      viewContainer.innerHTML = "";
      const wrap = el("div", "chart-wrap");
      const slice = data.rows.slice(0, 15);
      const maxVal = Math.max(...slice.map((r) => Math.abs(Number(r[numericColIdx]) || 0)), 1);

      for (const row of slice) {
        const val = Number(row[numericColIdx]) || 0;
        const pct = Math.max(2, Math.round((Math.abs(val) / maxVal) * 100));
        const barRow = el("div", "bar-row");
        barRow.appendChild(el("div", "bar-label", String(row[0])));

        const track = el("div", "bar-track");
        const fill = el("div", "bar-fill");
        fill.style.width = `${pct}%`;
        track.appendChild(fill);
        barRow.appendChild(track);

        barRow.appendChild(el("div", "bar-val", formatCell(val)));
        wrap.appendChild(barRow);
      }
      viewContainer.appendChild(wrap);
    }

    tableTab.addEventListener("click", () => {
      tableTab.classList.add("active");
      chartTab.classList.remove("active");
      drawTable();
    });
    chartTab.addEventListener("click", () => {
      if (!canChart) return;
      chartTab.classList.add("active");
      tableTab.classList.remove("active");
      drawChart();
    });

    drawTable();
    els.timeline.scrollTop = els.timeline.scrollHeight;
  }

  function renderError(turn, message) {
    turn.statusTag.textContent = "Error";
    turn.body.innerHTML = "";
    turn.body.appendChild(el("div", "error-banner", message));
  }

  async function submitQuestion(questionText) {
    const q = questionText.trim();
    if (!q || state.busy) return;

    setBusy(true);
    els.questionInput.value = "";
    const turn = createTurnCard(q);

    try {
      const payload = { question: q };
      if (state.sessionId) payload.session_id = state.sessionId;

      const res = await fetch("/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        renderError(turn, data.detail || `Request failed (${res.status})`);
        return;
      }

      state.sessionId = data.session_id;
      if (data.status === "clarify") {
        renderClarifyView(turn, data, false);
      } else {
        state.historyTurns = data.history_turns || state.historyTurns + 1;
        updateSessionBar();
        renderReadyView(turn, data, false);
      }
    } catch (err) {
      renderError(turn, `Network error: ${err.message}`);
    } finally {
      setBusy(false);
      els.questionInput.focus();
    }
  }

  async function submitClarification(turn, sessionId, answers) {
    setBusy(true);
    try {
      const res = await fetch("/clarify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, answers }),
      });
      const data = await res.json();
      if (!res.ok) {
        renderError(turn, data.detail || `Clarification failed (${res.status})`);
        return;
      }
      if (data.status === "clarify") {
        renderClarifyView(turn, data, true);
      } else {
        state.historyTurns = data.history_turns || state.historyTurns + 1;
        updateSessionBar();
        renderReadyView(turn, data, true);
      }
    } catch (err) {
      renderError(turn, `Network error: ${err.message}`);
    } finally {
      setBusy(false);
    }
  }

  els.askForm.addEventListener("submit", (e) => {
    e.preventDefault();
    submitQuestion(els.questionInput.value);
  });

  els.newSessionBtn.addEventListener("click", resetSession);
  els.resetContextBtn.addEventListener("click", () => {
    state.sessionId = null;
    state.historyTurns = 0;
    updateSessionBar();
  });

  loadHealth();
  loadSchemaAndExamples();
})();
