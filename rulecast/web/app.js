// RuleCast planning workspace: dashboard data and the conversation share the same service.

const $ = (id) => document.getElementById(id);
const fmt = (n) => Math.round(n).toLocaleString("en-US");
const SERIES = ["var(--series-1)", "var(--series-2)"];
const euros = new Intl.NumberFormat("en-IE", { style: "currency", currency: "EUR" });

function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function svg(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
  return node;
}

async function call(method, path, body, { signal } = {}) {
  const response = await fetch(path, {
    method,
    signal,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return result;
}

/* ---------------- Dashboard ---------------- */

let DATA = null;
let selected = null;

const sum = (values) => values.reduce((a, b) => a + b, 0);
const shortDate = (iso) => new Date(iso + "T00:00:00").toLocaleDateString("en-GB", { day: "numeric", month: "short" });

function productStats(p) {
  const perWarehouse = DATA.warehouses.map((w) => {
    const demand = sum(p.forecast[w.Id]);
    const stock = p.stock[w.Id] || 0;
    return { warehouse: w, stock, demand, days: demand ? (stock * 91) / demand : null };
  });
  const stock = sum(perWarehouse.map((x) => x.stock));
  const demand = sum(perWarehouse.map((x) => x.demand));
  return { perWarehouse, stock, demand, days: demand ? (stock * 91) / demand : null };
}

function renderProductSelect() {
  const select = $("product");
  select.replaceChildren();
  const categories = [...new Set(DATA.products.map((p) => p.Category))];
  categories.forEach((category) => {
    const group = document.createElement("optgroup");
    group.label = category;
    DATA.products.filter((p) => p.Category === category).forEach((p) => {
      const option = el("option", "", p.Name);
      option.value = p.Id;
      group.append(option);
    });
    select.append(group);
  });
  select.disabled = !DATA.products.length;
  if (!DATA.products.length) select.append(el("option", "", "No products available"));
  select.addEventListener("change", () => selectProduct(Number(select.value)));
}

function tile(label, value, sub) {
  const node = el("div", "tile");
  node.append(el("div", "label", label), el("div", "value", value), el("div", "sub", sub));
  return node;
}

function renderTiles(p) {
  const s = productStats(p);
  const by = (fn) => s.perWarehouse.map((x) => `${x.warehouse.Name} ${fn(x)}`).join(" · ");
  const usable = p.lanes.filter((l) => l.lead_time_weeks !== null && Number.isFinite(l.price));
  const cheapest = usable.length ? usable.reduce((a, b) => (a.price <= b.price ? a : b)) : null;
  $("tiles").replaceChildren(
    tile("Stock today", fmt(s.stock), by((x) => fmt(x.stock))),
    tile("Forecast, 13 weeks", fmt(s.demand), `≈ ${fmt(s.demand / DATA.weeks.length)} units per week`),
    tile("Days of stock", s.days === null ? "–" : fmt(s.days), by((x) => (x.days === null ? "–" : fmt(x.days)))),
    tile("Suppliers", String(p.lanes.length),
      cheapest ? `Cheapest ${euros.format(cheapest.price)} · ${cheapest.lead_time_weeks} wk lead time` : "No usable supplier"),
  );
}

function niceMax(value) {
  if (value <= 0) return 10;
  const step = 10 ** Math.floor(Math.log10(value));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * step >= value) return m * step;
  return 10 * step;
}

function renderChart(p) {
  const W = 760, H = 325, M = { top: 16, right: 22, bottom: 30, left: 54 };
  const iw = W - M.left - M.right, ih = H - M.top - M.bottom;
  const weeks = DATA.weeks;
  const series = DATA.warehouses.map((w, i) => ({ name: w.Name, color: SERIES[i], values: p.forecast[w.Id] }));
  const max = niceMax(Math.max(...series.flatMap((s) => s.values)) * 1.05);
  const x = (i) => M.left + (i / Math.max(1, weeks.length - 1)) * iw;
  const y = (v) => M.top + ih - (v / max) * ih;

  $("chart-title").textContent = `Weekly forecast · ${p.Name}`;
  $("legend").replaceChildren(...series.map((s) => {
    const item = el("span");
    const swatch = el("i");
    swatch.style.background = s.color;
    item.append(swatch, document.createTextNode(s.name));
    return item;
  }));

  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": `Weekly forecast of ${p.Name} for ${series.map((s) => s.name).join(" and ")}, weeks 1 to ${weeks.length}` });

  for (let k = 0; k <= 4; k++) {
    const v = (max / 4) * k;
    root.append(svg("line", { class: "gridline", x1: M.left, x2: M.left + iw, y1: y(v), y2: y(v) }));
    const label = svg("text", { class: "axis-label", x: M.left - 8, y: y(v) + 4, "text-anchor": "end" });
    label.textContent = fmt(v);
    root.append(label);
  }
  weeks.forEach((w, i) => {
    const label = svg("text", { class: "axis-label", x: x(i), y: H - 8, "text-anchor": "middle" });
    label.textContent = `W${w.week}`;
    root.append(label);
  });

  series.forEach((s) => {
    const d = s.values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
    root.append(svg("path", { class: "series", d, stroke: s.color }));
  });

  // Hover layer: crosshair, dots and a tooltip for the nearest week.
  const cross = svg("line", { class: "crosshair", y1: M.top, y2: M.top + ih, visibility: "hidden" });
  const dots = series.map((s) => svg("circle", { class: "dot", r: 5, fill: s.color, visibility: "hidden" }));
  const hit = svg("rect", { class: "chart-hit", x: M.left, y: M.top, width: iw, height: ih, fill: "transparent" });
  root.append(cross, ...dots, hit);

  const box = $("chart");
  const tip = el("div", "tooltip");
  tip.hidden = true;
  box.replaceChildren(root, tip);

  let activeWeek = 0;
  function showWeek(i) {
    const rect = root.getBoundingClientRect();
    const scale = W / rect.width;
    activeWeek = i;
    cross.setAttribute("x1", x(i));
    cross.setAttribute("x2", x(i));
    cross.setAttribute("visibility", "visible");
    dots.forEach((dot, k) => {
      dot.setAttribute("cx", x(i));
      dot.setAttribute("cy", y(series[k].values[i]));
      dot.setAttribute("visibility", "visible");
    });
    tip.replaceChildren(el("b", "", `Week ${weeks[i].week} · from ${shortDate(weeks[i].monday)}`));
    series.forEach((s) => {
      const line = el("div", "row-tt");
      const swatch = el("i");
      swatch.style.background = s.color;
      line.append(swatch, document.createTextNode(`${s.name}: ${fmt(s.values[i])} units`));
      tip.append(line);
    });
    tip.hidden = false;
    const left = x(i) / scale;
    tip.style.left = `${Math.max(0, Math.min(left + 12, rect.width - tip.offsetWidth))}px`;
    tip.style.top = `${M.top / scale}px`;
  }
  hit.addEventListener("pointermove", (event) => {
    const rect = root.getBoundingClientRect();
    const px = (event.clientX - rect.left) * (W / rect.width);
    showWeek(Math.max(0, Math.min(weeks.length - 1, Math.round(((px - M.left) / iw) * (weeks.length - 1)))));
  });
  function hideWeek() {
    tip.hidden = true;
    cross.setAttribute("visibility", "hidden");
    dots.forEach((dot) => dot.setAttribute("visibility", "hidden"));
  }
  hit.addEventListener("pointerleave", hideWeek);
  box.tabIndex = 0;
  box.setAttribute("role", "group");
  box.setAttribute("aria-label", "Explore forecast by week. Use the left and right arrow keys.");
  box.onfocus = () => showWeek(activeWeek);
  box.onblur = hideWeek;
  box.onkeydown = (event) => {
    if (event.key === "Escape") hideWeek();
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    showWeek(Math.max(0, Math.min(weeks.length - 1, activeWeek + (event.key === "ArrowRight" ? 1 : -1))));
  };

  // Table view of the same numbers.
  const table = el("table", "data");
  const head = el("tr");
  head.append(el("th", "", "Week"), el("th", "", "Monday"), ...series.map((s) => el("th", "", s.name)));
  table.createTHead().append(head);
  const body = table.createTBody();
  weeks.forEach((w, i) => {
    const row = el("tr");
    row.append(el("td", "", `W${w.week}`), el("td", "", shortDate(w.monday)), ...series.map((s) => el("td", "", fmt(s.values[i]))));
    body.append(row);
  });
  $("chart-table").replaceChildren(table);
}

function renderLanes(p) {
  const box = $("lanes");
  box.replaceChildren();
  if (!p.lanes.length) box.append(el("p", "muted", "No suppliers for this product."));
  p.lanes.forEach((lane) => {
    const card = el("div", "lane");
    const title = el("div", "lane-title");
    title.append(el("strong", "", lane.supplier), el("span", lane.country ? "" : "warn", lane.country || "Country missing"));
    const metadata = el("dl", "lane-metadata");
    for (const [label, value, missing] of [
      ["Unit price", Number.isFinite(lane.price) ? euros.format(lane.price) : "Missing", !Number.isFinite(lane.price)],
      ["Lead time", lane.lead_time_weeks === null ? "Missing" : `${lane.lead_time_weeks} wk`, lane.lead_time_weeks === null],
      ["Min. order", Number.isFinite(lane.min_order_quantity) ? fmt(lane.min_order_quantity) : "Missing", !Number.isFinite(lane.min_order_quantity)],
    ]) {
      const field = el("div");
      field.append(el("dt", "", label), el("dd", missing ? "warn" : "", value));
      metadata.append(field);
    }
    card.append(title, metadata);
    if (lane.lead_time_weeks === null) card.append(el("p", "warn", "Cannot order without a lead time."));
    box.append(card);
  });
}

const TOP = 7;
let showAll = false;

function rankedProducts() {
  return [...DATA.products].sort((a, b) => productStats(b).demand - productStats(a).demand);
}

function renderProductsTable() {
  const table = $("products");
  table.replaceChildren();
  const head = el("tr");
  ["Product", "Category", ...DATA.warehouses.map((w) => `Stock ${w.Name}`), "Forecast 13 wks", "Days of stock"]
    .forEach((h, i) => {
      const cell = el("th", i < 2 ? "left" : "", h);
      cell.scope = "col";
      if (h === "Forecast 13 wks") {
        cell.setAttribute("aria-sort", "descending");
        const indicator = el("span", "sort-indicator", " ↓");
        indicator.setAttribute("aria-hidden", "true");
        cell.append(indicator);
      }
      head.append(cell);
    });
  table.createTHead().append(head);
  const body = table.createTBody();
  const ranked = rankedProducts();
  $("products-title").textContent = showAll ? `All ${ranked.length} products`
    : ranked.length > TOP ? `Top ${TOP} products by forecast` : "Products by forecast";
  $("toggle-all").hidden = ranked.length <= TOP;
  $("toggle-all").disabled = false;
  $("toggle-all").textContent = showAll ? `Show top ${TOP} only` : `Show all ${ranked.length}`;
  (showAll ? ranked : ranked.slice(0, TOP)).forEach((p) => {
    const s = productStats(p);
    const row = el("tr");
    row.dataset.id = p.Id;
    const product = el("td");
    const choose = el("button", "product-row-button", p.Name);
    choose.type = "button";
    choose.setAttribute("aria-pressed", "false");
    product.append(choose);
    row.append(product, el("td", "left", p.Category),
      ...s.perWarehouse.map((x) => el("td", "", fmt(x.stock))),
      el("td", "", fmt(s.demand)), el("td", "", s.days === null ? "–" : fmt(s.days)));
    row.addEventListener("click", () => {
      selectProduct(p.Id);
      document.querySelector(".dashboard").scrollTo({ top: 0,
        behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    });
    body.append(row);
  });
  if (!ranked.length) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = head.cells.length;
    cell.textContent = "No products available.";
  }
  if (selected) markSelectedRow(selected.Id);
}

function markSelectedRow(id) {
  document.querySelectorAll("#products tr[data-id]").forEach((row) => {
    const active = Number(row.dataset.id) === id;
    row.classList.toggle("selected", active);
    row.querySelector("button").setAttribute("aria-pressed", String(active));
  });
}

function selectProduct(id) {
  selected = DATA.products.find((p) => p.Id === id);
  $("product").value = id;
  renderTiles(selected);
  renderChart(selected);
  renderLanes(selected);
  markSelectedRow(id);
}

let rulesLoaded = false;

async function refreshRules() {
  const { rules } = await call("GET", "/rules?details=1");
  const box = $("rules");
  const count = $("rule-count");
  count.textContent = fmt(rules.length);
  count.hidden = false;
  rulesLoaded = true;
  box.replaceChildren();
  if (!rules.length) box.append(el("p", "muted", "No rules are active. Rules appear here after you approve a plan."));
  rules.forEach((rule, i) => {
    const card = el("div", "rule");
    const labels = el("div", "rule-ids");
    for (const id of (rule.rule_ids ?? [rule.rule_id || `#${i + 1}`])) labels.append(el("strong", "", id));
    card.append(labels, el("p", "", rule.summary || rule.rule || ""));
    box.append(card);
  });
}

$("show-rules").addEventListener("click", () => {
  $("rules-dialog").showModal();
  if (!rulesLoaded) refreshRules().catch(() => {
    $("rules").replaceChildren(el("p", "muted", "Could not load active rules."));
  });
});

async function initDashboard() {
  DATA = await call("GET", "/data");
  const first = DATA.weeks[0], last = DATA.weeks.at(-1);
  if (first && last) $("planning-period").textContent = `Weeks ${first.week}–${last.week}, ${first.monday.slice(0, 4)}`;
  $("tiles").setAttribute("aria-busy", "false");
  renderProductSelect();
  renderProductsTable();
  if (DATA.products.length) selectProduct(rankedProducts()[0].Id);
  else $("tiles").replaceChildren(el("p", "muted", "No planning data available."));
  $("toggle-all").addEventListener("click", () => { showAll = !showAll; renderProductsTable(); });
  await refreshRules().catch(() => {
    $("rules").replaceChildren(el("p", "muted", "Could not load active rules."));
  });
}

/* ---------------- Planning conversation ---------------- */

const ALLOWED = [".pdf", ".eml", ".csv", ".txt"];
const LABELS = { proposal: "Ready to approve", question: "Clarification needed", data_gap: "Data needed",
                 decline: "Could not apply", unchanged: "Already active", plan: "Plan published" };
const messages = $("messages");
const text = $("text");
const send = $("send");
const chips = $("chips");
const fileInput = $("file-input");
const drop = $("drop");
const chat = $("chat");
const workspace = $("workspace");
const expandAgent = $("agent-expand");
const openAgent = $("agent-open");
const welcome = $("welcome");
const dialog = $("plan-dialog");
const planContent = $("plan-content");
let attached = [];
let busy = false;
let pendingApproval = null;
let currentPlanRequest = null;
let savedChatScroll = 0;
let followLatest = true;

function scrollDown() {
  followLatest = true;
  if (!chat.hidden) messages.scrollTop = messages.scrollHeight;
}

function agentLayout(layout) {
  if (!chat.hidden) {
    savedChatScroll = messages.scrollTop;
    followLatest = messages.scrollHeight - messages.clientHeight - savedChatScroll < 12;
  }
  workspace.dataset.agentLayout = layout;
  const expanded = layout === "expanded";
  chat.hidden = layout === "closed";
  openAgent.hidden = !chat.hidden;
  expandAgent.setAttribute("aria-label", expanded ? "Shrink agent" : "Expand agent");
  expandAgent.title = expandAgent.getAttribute("aria-label");

  if (!chat.hidden) {
    if (followLatest) scrollDown();
    else messages.scrollTop = savedChatScroll;
    if (layout === "docked" && matchMedia("(max-width: 800px)").matches) {
      chat.scrollIntoView({ block: "start" });
    }
  }
}

expandAgent.addEventListener("click", () => {
  agentLayout(workspace.dataset.agentLayout === "expanded" ? "docked" : "expanded");
});

$("agent-close").addEventListener("click", () => {
  agentLayout("closed");
  openAgent.focus({ preventScroll: true });
});

openAgent.addEventListener("click", () => {
  agentLayout("docked");
  expandAgent.focus({ preventScroll: true });
});

class AgentActivity {
  constructor(title, steps) {
    this.started = performance.now();
    this.steps = steps.map((label) => ({ label, state: "pending" }));
    this.active = -1;
    this.element = el("details", "agent-activity");
    const header = el("summary", "activity-header");
    this.title = el("span", "activity-title", title);
    this.title.setAttribute("role", "status");
    this.clock = el("time", "activity-clock", "00:00");
    this.clock.setAttribute("aria-label", "Elapsed processing time");
    header.append(el("span", "activity-indicator"), this.title, this.clock);
    this.timeline = el("ol", "activity-timeline");
    this.element.append(header, this.timeline);
    this.element.dataset.state = "active";
    messages.append(this.element);
    this.timer = setInterval(() => this.tick(), 250);
    scrollDown();
  }

  tick() {
    const seconds = Math.floor((performance.now() - this.started) / 1000);
    this.clock.textContent = [Math.floor(seconds / 60), seconds % 60].map((n) => String(n).padStart(2, "0")).join(":");
    this.clock.dateTime = `PT${seconds}S`;
  }

  advance(title) {
    this.settleStep("completed");
    this.active += 1;
    const step = this.steps[this.active];
    step.state = "active";
    step.started = performance.now();
    this.title.textContent = title;
    this.render();
  }

  settleStep(state) {
    const step = this.steps[this.active];
    if (!step || step.state !== "active") return;
    step.state = state;
    step.duration = (performance.now() - step.started) / 1000;
  }

  finish(state, title) {
    this.settleStep(state);
    this.element.dataset.state = state;
    this.title.textContent = title;
    clearInterval(this.timer);
    this.tick();
    this.render();
  }

  render() {
    this.timeline.replaceChildren(...this.steps.map((step) => {
      const item = el("li", "activity-step");
      item.dataset.state = step.state;
      item.append(el("span", "step-indicator"), el("span", "step-label", step.label),
        el("span", "step-meta", step.duration === undefined ? step.state : `${step.state} · ${step.duration.toFixed(1)} s`));
      return item;
    }));
  }
}

function addUser(message, files) {
  welcome.hidden = true;
  const wrap = el("div", "msg user");
  if (files.length) {
    const list = el("div", "files");
    files.forEach((f) => list.append(el("span", "file-tag", f.name)));
    wrap.append(list);
  }
  if (message) wrap.append(el("div", "bubble", message));
  messages.append(wrap);
  scrollDown();
}

function messageText(message, type) {
  const content = el("div", "message-text");
  let list;
  for (const raw of message.split("\n")) {
    const line = raw.trim();
    if (!line || (type === "proposal" && ["I understood:", "Approve to activate."].includes(line))) continue;
    if (line.startsWith("- ")) {
      if (!list) {
        list = el("ul");
        content.append(list);
      }
      list.append(el("li", "", line.slice(2)));
    } else {
      list = null;
      content.append(el("p", "", line));
    }
  }
  return content;
}

function addAgent(type, message, extra) {
  const wrap = el("div", `msg agent ${type || ""}`);
  const bubble = el("div", "bubble");
  if (LABELS[type]) bubble.append(el("span", `badge ${type}`, LABELS[type]));
  bubble.append(messageText(message, type));
  if (extra) bubble.append(extra);
  wrap.append(bubble);
  messages.append(wrap);
  scrollDown();
  return wrap;
}

function planButton(label, action, primary = false) {
  const button = el("button", primary ? "chat-action primary-action" : "chat-action", label);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function openPlan(title, status) {
  $("plan-title").textContent = title;
  $("plan-status").textContent = status;
  planContent.replaceChildren();
  if (!dialog.open) dialog.showModal();
}

function renderPlan(plan) {
  const products = new Map((DATA?.products ?? []).map((p) => [p.Id, p.Name]));
  const warehouses = new Map((DATA?.warehouses ?? []).map((w) => [w.Id, w.Name]));
  const suppliers = new Map((DATA?.products ?? []).flatMap((p) => p.lanes.map((lane) => [lane.supplier_id, lane.supplier])));
  const describeLine = (line) => [products.get(line.ProductId) ?? `Product ${line.ProductId}`,
    suppliers.get(line.SupplierId) ?? `Supplier ${line.SupplierId}`,
    warehouses.get(line.WarehouseId) ?? `Warehouse ${line.WarehouseId}`, `Week ${line.OrderWeek}`];
  const orders = [...plan.orders].sort((a, b) => a.OrderWeek - b.OrderWeek);
  const metrics = el("div", "plan-metrics");
  const metric = (label, value) => {
    const box = el("div", "plan-metric");
    box.append(el("span", "", label), el("strong", "", value));
    metrics.append(box);
  };
  metric("Order lines", fmt(orders.length));
  if (Number.isFinite(plan.cost)) metric("Total plan cost", euros.format(plan.cost));
  if (plan.changes) {
    const delta = plan.changes.cost_delta;
    metric("Cost vs. previous plan", `${delta > 0 ? "+" : ""}${euros.format(delta)}`);
  }
  planContent.replaceChildren(metrics);
  if (plan.explanation) {
    const explanation = messageText(plan.explanation);
    explanation.classList.add("plan-explanation");
    planContent.append(explanation);
  }

  const tools = el("div", "plan-tools");
  const search = el("input", "plan-search");
  search.type = "search";
  search.placeholder = "Filter by product, supplier, warehouse or week";
  search.setAttribute("aria-label", "Filter order lines");
  const tabs = el("div", "plan-tabs");
  tabs.setAttribute("aria-label", "Plan view");
  const all = planButton("Orders", () => selectView(false));
  const changes = planButton("Changes", () => selectView(true));
  if (plan.changes) tabs.append(all, changes);
  tools.append(tabs, search);

  const result = el("div", "plan-result");
  result.setAttribute("role", "status");
  const tableBox = el("div", "plan-table-wrap");
  planContent.append(tools, result, tableBox);
  let showChanges = false;

  function selectView(value) {
    showChanges = value;
    all.setAttribute("aria-pressed", String(!value));
    changes.setAttribute("aria-pressed", String(value));
    draw();
  }

  function draw() {
    const source = showChanges ? plan.changes.orders : orders;
    const query = search.value.trim().toLowerCase();
    const lines = source.map((line) => ({ line, labels: describeLine(line) }))
      .filter(({ labels }) => labels.join(" ").toLowerCase().includes(query));
    tableBox.replaceChildren();
    result.textContent = lines.length ? `${lines.length} of ${source.length} lines`
      : query ? "No lines match this filter." : showChanges ? "No order quantities changed." : "No new orders in this plan.";
    if (!lines.length) return;
    const table = el("table", "plan-table");
    const columns = [["Product", ""], ["Supplier", ""], ["Warehouse", "plan-desktop-location"],
      ["Order week", "plan-desktop-location"], ["Where / when", "plan-mobile-location"],
      ...(showChanges ? ["Before", "After"] : ["Units"]).map((label) => [label, "plan-number"])];
    const header = table.createTHead().insertRow();
    for (const [column, css] of columns) {
      const heading = el("th", css, column);
      heading.scope = "col";
      header.append(heading);
    }
    const rows = table.createTBody();
    for (const { line, labels } of lines) {
      const row = rows.insertRow();
      labels.forEach((value, index) => row.append(el("td", index >= 2 ? "plan-desktop-location" : "", value)));
      const location = el("td", "plan-mobile-location", labels[2]);
      location.append(el("small", "", labels[3]));
      row.append(location);
      for (const value of (showChanges ? [line.before, line.after] : [line.Quantity])) {
        row.append(el("td", "plan-number", fmt(value)));
      }
    }
    tableBox.append(table);
  }
  search.addEventListener("input", draw);
  selectView(false);
}

function showPlan(plan) {
  openPlan("Published purchase plan", "Approved plan");
  renderPlan(plan);
}

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function renderChips() {
  chips.replaceChildren();
  attached.forEach((file, index) => {
    const chip = el("span", "chip", file.name);
    const remove = el("button", "", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.onclick = () => { attached.splice(index, 1); renderChips(); };
    chip.append(remove);
    chips.append(chip);
  });
}

function addFiles(list) {
  for (const file of list) {
    if (!ALLOWED.some((ext) => file.name.toLowerCase().endsWith(ext))) {
      addAgent("decline", `${file.name} is not supported. Attach a PDF, email (.eml), CSV or text file.`);
      continue;
    }
    attached.push(file);
  }
  renderChips();
}

function setBusy(value) {
  busy = value;
  send.disabled = $("reset").disabled = $("current-plan").disabled = value;
}

function autoGrow() {
  text.style.height = "auto";
  text.style.height = `${Math.min(text.scrollHeight, 120)}px`;
  text.style.overflowY = text.scrollHeight > 120 ? "auto" : "hidden";
}

async function sendMessage() {
  const message = text.value.trim();
  if (busy || (!message && !attached.length)) return;
  const files = attached;
  attached = [];
  renderChips();
  text.value = "";
  autoGrow();
  addUser(message, files);
  setBusy(true);
  const activity = new AgentActivity("Processing request", [
    ...(files.length ? ["Read attached files"] : []),
    "Wait for planning response",
  ]);
  activity.advance(files.length ? "Preparing attachments…" : "Waiting for planning response…");
  try {
    const payload = {
      text: message,
      files: await Promise.all(files.map(async (f) => ({ name: f.name, content_base64: await readBase64(f) }))),
    };
    if (files.length) activity.advance("Waiting for planning response…");
    const reply = await call("POST", "/message?details=1", payload);
    activity.finish("completed", "Response received");
    let actions;
    let responseText = reply.text;
    if (reply.type === "proposal") {
      actions = el("div", "approval-actions");
      if (pendingApproval) {
        pendingApproval.disabled = true;
        pendingApproval.textContent = "Superseded";
      }
      const approve = planButton("Approve plan", () => approveProposal(approve, reply.proposal_id), true);
      pendingApproval = approve;
      if (reply.summary?.length) {
        responseText = reply.summary.length === 1 ? reply.summary[0] : reply.summary.map((line) => `- ${line}`).join("\n");
      }
      if (Number.isFinite(reply.cost) && Number.isInteger(reply.order_count)) {
        const stats = el("div", "approval-summary");
        stats.append(el("span", "", `${fmt(reply.order_count)} order lines`),
                     el("span", "", `${euros.format(reply.cost)} estimated cost`));
        actions.append(stats);
      }
      actions.append(approve);
    }
    addAgent(reply.code === "already_active" ? "unchanged" : reply.type, responseText, actions);
  } catch (error) {
    activity.finish("failed", "Request failed");
    text.value = message;
    attached = [...files, ...attached];
    renderChips();
    autoGrow();
    addAgent("", `Couldn’t send the message. ${error.message}`).classList.add("error");
  } finally {
    setBusy(false);
    text.focus();
  }
}

async function approveProposal(button, proposalId) {
  if (busy) return;
  button.disabled = true;
  button.textContent = "Approving…";
  setBusy(true);
  const activity = new AgentActivity("Publishing plan", ["Wait for approval response"]);
  activity.advance("Waiting for approval response…");
  try {
    const plan = await call("POST", "/approve?details=1", { proposal_id: proposalId });
    activity.finish("completed", "Plan published");
    button.textContent = "Approved";
    pendingApproval = null;
    addAgent("plan", plan.explanation || "The purchase plan is current.",
             planButton("View published plan", () => showPlan(plan)));
    refreshRules().catch(() => addAgent("", "The plan was published, but the active rules couldn’t be refreshed."));
  } catch (error) {
    activity.finish("failed", "Approval failed");
    button.disabled = error.status === 409;
    button.textContent = button.disabled ? "No longer pending" : "Approve plan";
    addAgent("", `Approval failed: ${error.message}`).classList.add("error");
  } finally {
    setBusy(false);
  }
}

$("composer").addEventListener("submit", (event) => { event.preventDefault(); sendMessage(); });
$("attach").addEventListener("click", () => fileInput.click());
$("example-rule").addEventListener("click", () => {
  text.value = $("example-rule").textContent;
  autoGrow();
  text.focus();
});
text.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); sendMessage(); }
});
text.addEventListener("input", autoGrow);
fileInput.addEventListener("change", () => { addFiles(fileInput.files); fileInput.value = ""; });

$("reset").addEventListener("click", async () => {
  if (busy) return;
  setBusy(true);
  try {
    await call("POST", "/reset");
    messages.replaceChildren(welcome);
    welcome.hidden = false;
    pendingApproval = null;
    attached = [];
    text.value = "";
    autoGrow();
    renderChips();
    await refreshRules();
  } catch (error) {
    addAgent("", `Couldn’t reset the session. ${error.message}`).classList.add("error");
  } finally {
    setBusy(false);
  }
});

dialog.addEventListener("close", () => {
  if (!dialog.open) currentPlanRequest?.abort();
});

$("current-plan").addEventListener("click", async () => {
  if (busy) return;
  openPlan("Current purchase plan", "Current plan");
  planContent.append(el("p", "plan-result", "Loading the plan. The first calculation may take a moment."));
  currentPlanRequest = new AbortController();
  setBusy(true);
  try {
    const plan = await call("GET", "/plan?details=1", undefined, { signal: currentPlanRequest.signal });
    if (dialog.open) renderPlan(plan);
  } catch (error) {
    if (dialog.open && error.name !== "AbortError") {
      planContent.replaceChildren(el("p", "plan-result", `Couldn’t load the plan. ${error.message}`));
    }
  } finally {
    currentPlanRequest = null;
    setBusy(false);
  }
});

let dragDepth = 0;
chat.addEventListener("dragenter", (e) => { e.preventDefault(); dragDepth++; drop.hidden = false; });
chat.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; drop.hidden = true; } });
chat.addEventListener("dragover", (e) => e.preventDefault());
chat.addEventListener("drop", (e) => {
  e.preventDefault();
  dragDepth = 0;
  drop.hidden = true;
  addFiles(e.dataTransfer.files);
});

initDashboard().catch((error) => {
  $("tiles").setAttribute("aria-busy", "false");
  $("tiles").replaceChildren(el("p", "muted", `Could not load the data: ${error.message}`));
});
