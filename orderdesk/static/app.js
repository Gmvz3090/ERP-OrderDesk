"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const queue = $("#queue");
const detail = $("#detail");
const dialog = $("#import-dialog");
const form = $("#import-form");
const statusNames = { review: "Needs review", draft: "Draft created", duplicate: "Duplicate", closed: "Closed" };
const routeNames = { template: "Order template", llm: "Model extraction", manual: "Manual intake" };
let overview;
let selectedId;
let filter = "all";
let selectionVersion = 0;
let samples = [];

function node(tag, className = "", text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function section(tag, className, ...children) {
  const element = node(tag, className);
  element.append(...children);
  return element;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed.");
  return payload;
}

function showText(element, message) {
  element.textContent = message;
  element.hidden = !message;
}

function badge(status) {
  return section("span", `badge ${status}`, node("i", `dot ${status}`), statusNames[status]);
}

function updateFilters() {
  document.querySelectorAll("[data-filter]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.filter === filter));
  });
}

function shown() {
  return overview.messages.filter((row) => filter === "all" || row.status === filter);
}

function renderQueue() {
  const rows = shown();
  queue.replaceChildren();
  for (const row of rows) {
    const button = node("button", "queue-item");
    button.type = "button";
    button.dataset.id = row.id;
    button.setAttribute("aria-current", row.id === selectedId ? "true" : "false");
    const title = section("span", "queue-head", node("strong", "", row.subject), badge(row.status));
    const meta = section("span", "queue-meta", node("span", "", row.customer?.name || row.sender),
      node("span", "reference", row.draft_ref || row.po || ""));
    button.append(title, meta);
    button.addEventListener("click", () => select(row.id));
    queue.append(button);
  }
  if (!rows.length) queue.append(node("div", "empty", "No messages in this view."));
  $("#queue-count").textContent = `${rows.length} shown`;
}

async function refresh(preferred = selectedId, record = null) {
  overview = await api("/api/inbox");
  const counts = overview.counts;
  $("#metric-received").textContent = Object.values(counts).reduce((sum, total) => sum + total, 0);
  $("#metric-review").textContent = counts.review || 0;
  $("#metric-draft").textContent = overview.erp_drafts;
  $("#metric-duplicate").textContent = counts.duplicate || 0;
  $("#model-indicator").textContent = overview.model ? `Extractor · ${overview.model}` : "Template and manual intake";
  if (record && !shown().some((row) => row.id === preferred)) {
    filter = "all";
    updateFilters();
  }
  const id = shown().find((row) => row.id === preferred)?.id || shown()[0]?.id;
  selectedId = id;
  renderQueue();
  await select(id, record?.id === id ? record : null);
}

async function select(id, record = null) {
  const version = ++selectionVersion;
  selectedId = id;
  queue.querySelectorAll("[data-id]").forEach((button) => {
    button.setAttribute("aria-current", String(Number(button.dataset.id) === id));
  });
  if (!id) {
    detail.replaceChildren(section("div", "empty", node("h2", "", "Choose a message"),
      node("p", "", "Import an email or change the inbox filter.")));
    return;
  }
  try {
    const message = record || await api(`/api/messages/${id}`);
    if (version === selectionVersion) renderMessage(message);
  } catch (error) {
    if (version === selectionVersion) detail.replaceChildren(node("p", "empty", error.message));
  }
}

function renderMessage(message) {
  const { assessment, mail, draft } = message;
  const meta = section("div", "meta", node("span", "", message.sender));
  if (message.po) meta.append(node("span", "reference", `PO ${message.po}`));
  if (draft) meta.append(node("span", "reference", draft.id));
  const header = section("div", "detail-head", node("p", "route", routeNames[message.route]),
    section("div", "section-title", node("h2", "", message.subject), badge(message.status)), meta);

  const source = section("section", "detail-section", node("h3", "", "Source email"),
    node("pre", "source", mail.body || "No plain-text body."));
  if (mail.attachments.length) source.append(node("p", "attachments", mail.attachments.join(" · ")));

  const rows = message.status === "draft" ? draft.lines : assessment.lines;
  const heading = message.status === "draft" ? "ERP draft lines" : "Proposed lines";
  const findings = section("section", "detail-section", node("h3", "", heading));
  if (rows.length) findings.append(lineTable(rows));
  else findings.append(node("p", "small-text", "No line items were proposed."));
  if (assessment.reasons.length) {
    const label = message.status === "review" ? null : node("p", "small-text", "Initial review findings");
    if (label) findings.append(label);
    findings.append(section("ul", "reasons", ...assessment.reasons.map((reason) => node("li", "", reason))));
  }
  if (message.status === "duplicate") {
    const original = node("button", "plain", `Open existing draft ${draft.id}`);
    original.type = "button";
    original.addEventListener("click", () => {
      filter = "all";
      updateFilters();
      renderQueue();
      select(draft.source_id);
    });
    findings.append(original);
  }

  const audit = section("details", "audit", node("summary", "", `Activity · ${message.events.length} events`));
  const events = message.events.map(({ kind, detail: description, created }) => {
    const time = node("time", "", new Date(created).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }));
    time.dateTime = created;
    time.title = new Date(created).toLocaleString();
    return section("li", "", node("strong", "", kind), time, node("span", "", description));
  });
  audit.append(section("ol", "timeline", ...events));

  detail.replaceChildren(header, section("div", "detail-body", source, findings));
  if (message.status === "review") detail.append(reviewForm(message));
  detail.append(audit);
}

function lineTable(rows) {
  const labels = ["Item", "Qty", "Unit"];
  const head = section("thead", "", section("tr", "", ...labels.map((label) => {
    const cell = node("th", "", label);
    cell.scope = "col";
    return cell;
  })));
  const body = section("tbody", "", ...rows.map((row) => {
    const product = overview.catalog[row.sku];
    const label = section("td", "", node("strong", "reference", row.sku));
    if (product) label.append(node("small", "", product.name));
    if (row.evidence) {
      label.append(section("details", "", node("summary", "small-text", "Source quote"),
        node("small", "", row.evidence)));
    }
    return section("tr", "", label, node("td", "", String(row.qty)), node("td", "", row.unit));
  }));
  return section("table", "lines-table", head, body);
}

function reviewForm(message) {
  const editor = $("#review-template").content.firstElementChild.cloneNode(true);
  const allowed = message.can_approve;
  const lines = $("[data-lines]", editor);
  const approve = $('[value="approve"]', editor);
  if (allowed) {
    const assessment = message.assessment;
    editor.elements.po.value = assessment.po;
    const items = assessment.lines.length ? assessment.lines : [{}];
    for (const row of items) addLine(lines, row);
    $(".add-line", editor).addEventListener("click", () => {
      if (lines.children.length < 30) addLine(lines, {}).focus();
    });
  } else {
    $("[data-edit]", editor).hidden = true;
    approve.hidden = true;
  }
  editor.addEventListener("submit", async (event) => {
    event.preventDefault();
    const action = event.submitter?.value;
    if (!action) return;
    const errorField = $(".form-error", editor);
    showText(errorField, "");
    const payload = { action, note: editor.elements.note.value };
    if (action === "approve") {
      payload.po = editor.elements.po.value;
      payload.lines = Array.from(lines.children, (row) => ({
        sku: $('[name="sku"]', row).value,
        qty: Number($('[name="qty"]', row).value),
        unit: $('[name="unit"]', row).value,
      }));
    }
    for (const button of editor.querySelectorAll(".review-actions button")) button.disabled = true;
    try {
      const updated = await api(`/api/messages/${message.id}/review`, payload);
      await refresh(updated.id, updated);
      showText($("#notice"), updated.status === "draft" ? `Created ${updated.draft.id}.`
        : updated.status === "duplicate" ? `Duplicate blocked. ${updated.draft.id} is unchanged.` : "Review closed.");
    } catch (error) {
      showText(errorField, error.message);
    } finally {
      for (const button of editor.querySelectorAll(".review-actions button")) button.disabled = false;
    }
  });
  return editor;
}

function addLine(container, values) {
  const inputs = [
    ["sku", "text", "SKU"],
    ["qty", "text", "Quantity"],
    ["unit", "text", "Unit"],
  ].map(([name, type, label]) => {
    const input = node("input");
    input.type = type;
    input.name = name;
    input.maxLength = name === "qty" ? 6 : 60;
    if (name === "qty") input.inputMode = "numeric";
    input.value = values[name] ?? "";
    input.setAttribute("aria-label", label);
    return input;
  });
  const remove = node("button", "plain", "×");
  remove.type = "button";
  remove.setAttribute("aria-label", "Remove line");
  const row = section("div", "edit-line", ...inputs, remove);
  remove.addEventListener("click", () => row.remove());
  container.append(row);
  return inputs[0];
}

document.querySelectorAll("[data-filter]").forEach((button) => {
  button.addEventListener("click", () => {
    if (!overview) return;
    filter = button.dataset.filter;
    updateFilters();
    renderQueue();
    select(shown().find((row) => row.id === selectedId)?.id || shown()[0]?.id);
  });
});

$("#open-import").addEventListener("click", () => {
  showText($("#import-error"), "");
  dialog.showModal();
});
$("#close-import").addEventListener("click", () => dialog.close());
$("#examples").addEventListener("change", (event) => {
  const sample = samples[Number(event.target.value) - 1];
  if (!sample) return;
  $("#eml").value = "";
  setEmailFields(false);
  for (const name of ["sender", "subject", "body"]) form.elements[name].value = sample[name];
});
$("#eml").addEventListener("change", () => {
  if ($("#eml").files.length) $("#examples").value = "";
  setEmailFields(Boolean($("#eml").files.length));
});

function setEmailFields(hidden) {
  $("#email-fields").hidden = hidden;
  for (const name of ["sender", "subject", "body"]) form.elements[name].disabled = hidden;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  showText($("#import-error"), "");
  const button = $("#submit-import");
  button.disabled = true;
  button.textContent = "Processing…";
  try {
    const file = $("#eml").files[0];
    let payload;
    if (file) {
      if (file.size > 250_000) throw new Error("The .eml exceeds 250 KB.");
      const bytes = new Uint8Array(await file.arrayBuffer());
      let data = "";
      for (const byte of bytes) data += String.fromCharCode(byte);
      payload = { eml: btoa(data) };
    } else {
      payload = { sender: form.elements.sender.value, subject: form.elements.subject.value,
        body: form.elements.body.value };
    }
    const result = await api("/api/messages", payload);
    await refresh(result.message.id, result.message);
    form.reset();
    setEmailFields(false);
    dialog.close();
    showText($("#notice"), result.replay ? "Email already imported. Opened the existing record."
      : `Email processed. ${statusNames[result.message.status]}.`);
    $("#open-import").focus();
  } catch (error) {
    showText($("#import-error"), error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Process email";
  }
});

refresh().catch((error) => detail.replaceChildren(node("p", "empty", error.message)));
api("/api/examples").then((result) => {
  samples = result;
  result.forEach(({ name }, index) => {
    const option = node("option", "", name);
    option.value = index + 1;
    $("#examples").append(option);
  });
}).catch(() => { $("#examples").disabled = true; });
