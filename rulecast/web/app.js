// RuleCast planner page: a data dashboard (GET /data) and a chat pop-up (the six INTERFACE.md calls).

const $ = (id) => document.getElementById(id);
const fmt = (n) => Math.round(n).toLocaleString("en-US");
const SERIES = ["var(--series-1)", "var(--series-2)"];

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

async function call(method, path, body) {
  const response = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new Error(`${method} ${path} failed (${response.status})`);
  return response.json();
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
  const usable = p.lanes.filter((l) => l.lead_time_weeks !== null);
  const cheapest = usable.length ? usable.reduce((a, b) => (a.price <= b.price ? a : b)) : null;
  $("tiles").replaceChildren(
    tile("Stock today", fmt(s.stock), by((x) => fmt(x.stock))),
    tile("Forecast, 13 weeks", fmt(s.demand), `≈ ${fmt(s.demand / DATA.weeks.length)} units per week`),
    tile("Days of stock", s.days === null ? "–" : fmt(s.days), by((x) => (x.days === null ? "–" : fmt(x.days)))),
    tile("Suppliers", String(p.lanes.length),
      cheapest ? `Cheapest ${cheapest.price.toFixed(2)} € · ${cheapest.lead_time_weeks} wk lead time` : "No usable supplier"),
  );
}

function niceMax(value) {
  if (value <= 0) return 10;
  const step = 10 ** Math.floor(Math.log10(value));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * step >= value) return m * step;
  return 10 * step;
}

function renderChart(p) {
  const W = 760, H = 300, M = { top: 14, right: 84, bottom: 30, left: 52 };
  const iw = W - M.left - M.right, ih = H - M.top - M.bottom;
  const weeks = DATA.weeks;
  const series = DATA.warehouses.map((w, i) => ({ name: w.Name, color: SERIES[i], values: p.forecast[w.Id] }));
  const max = niceMax(Math.max(...series.flatMap((s) => s.values)) * 1.05);
  const x = (i) => M.left + (i / (weeks.length - 1)) * iw;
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
    "aria-label": `Weekly forecast of ${p.Name} for ${series.map((s) => s.name).join(" and ")}, weeks 1 to 13` });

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

  // Direct labels at the line ends, nudged apart when they would collide.
  const ends = series.map((s) => ({ s, y: y(s.values[s.values.length - 1]) })).sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 14) ends[i].y = ends[i - 1].y + 14;
  ends.forEach(({ s, y: ly }) => {
    const label = svg("text", { class: "end-label", x: M.left + iw + 8, y: ly + 4 });
    label.textContent = s.name;
    root.append(label);
  });

  // Hover layer: crosshair, dots and a tooltip for the nearest week.
  const cross = svg("line", { class: "crosshair", y1: M.top, y2: M.top + ih, visibility: "hidden" });
  const dots = series.map((s) => svg("circle", { class: "dot", r: 5, fill: s.color, visibility: "hidden" }));
  const hit = svg("rect", { x: M.left, y: M.top, width: iw, height: ih, fill: "transparent" });
  root.append(cross, ...dots, hit);

  const box = $("chart");
  const tip = el("div", "tooltip");
  tip.hidden = true;
  box.replaceChildren(root, tip);

  hit.addEventListener("mousemove", (event) => {
    const rect = root.getBoundingClientRect();
    const scale = W / rect.width;
    const px = (event.clientX - rect.left) * scale;
    const i = Math.max(0, Math.min(weeks.length - 1, Math.round(((px - M.left) / iw) * (weeks.length - 1))));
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
    tip.style.left = `${left + 12 + tip.offsetWidth > rect.width ? left - tip.offsetWidth - 12 : left + 12}px`;
    tip.style.top = `${M.top / scale}px`;
  });
  hit.addEventListener("mouseleave", () => {
    tip.hidden = true;
    cross.setAttribute("visibility", "hidden");
    dots.forEach((dot) => dot.setAttribute("visibility", "hidden"));
  });

  // Table view of the same numbers.
  const table = el("table", "data");
  const head = el("tr");
  head.append(el("th", "", "Week"), el("th", "", "Monday"), ...series.map((s) => el("th", "", s.name)));
  table.append(head);
  weeks.forEach((w, i) => {
    const row = el("tr");
    row.append(el("td", "", `W${w.week}`), el("td", "", shortDate(w.monday)), ...series.map((s) => el("td", "", fmt(s.values[i]))));
    table.append(row);
  });
  $("chart-table").replaceChildren(table);
}

function renderLanes(p) {
  const box = $("lanes");
  box.replaceChildren();
  p.lanes.forEach((lane) => {
    const card = el("div", "lane");
    card.append(el("strong", "", lane.supplier));
    const parts = [
      lane.country ? lane.country : null,
      `${lane.price.toFixed(2)} € per unit`,
      lane.lead_time_weeks !== null ? `${lane.lead_time_weeks} wk lead time` : null,
      `min. order ${fmt(lane.min_order_quantity)}`,
    ].filter(Boolean);
    card.append(document.createTextNode(parts.join(" · ")));
    if (!lane.country) card.append(el("div", "warn", "⚠ Country missing in the data"));
    if (lane.lead_time_weeks === null) card.append(el("div", "warn", "⚠ Lead time missing: cannot be ordered"));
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
  const head = el("tr");
  ["Product", "Category", ...DATA.warehouses.map((w) => `Stock ${w.Name}`), "Forecast 13 wks", "Days of stock"]
    .forEach((h, i) => head.append(el("th", i < 2 ? "left" : "", h)));
  table.replaceChildren(head);
  const ranked = rankedProducts();
  $("products-title").textContent = showAll ? `All ${ranked.length} products` : `Top ${TOP} products by forecast`;
  $("toggle-all").textContent = showAll ? `Show top ${TOP} only` : `Show all ${ranked.length}`;
  (showAll ? ranked : ranked.slice(0, TOP)).forEach((p) => {
    const s = productStats(p);
    const row = el("tr");
    row.dataset.id = p.Id;
    row.append(el("td", "", p.Name), el("td", "left", p.Category),
      ...s.perWarehouse.map((x) => el("td", "", fmt(x.stock))),
      el("td", "", fmt(s.demand)), el("td", "", s.days === null ? "–" : fmt(s.days)));
    row.addEventListener("click", () => {
      selectProduct(p.Id);
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
    table.append(row);
  });
  if (selected) markSelectedRow(selected.Id);
}

function markSelectedRow(id) {
  document.querySelectorAll("#products tr[data-id]").forEach((row) =>
    row.classList.toggle("selected", Number(row.dataset.id) === id));
}

function selectProduct(id) {
  selected = DATA.products.find((p) => p.Id === id);
  $("product").value = id;
  renderTiles(selected);
  renderChart(selected);
  renderLanes(selected);
  markSelectedRow(id);
}

async function refreshRules() {
  const { rules } = await call("GET", "/rules");
  const box = $("rules");
  box.replaceChildren();
  if (!rules.length) box.append(el("p", "muted", "No active rules yet. Use the chat to add one."));
  rules.forEach((rule, i) => {
    const card = el("div", "rule");
    card.append(el("strong", "", rule.rule_id || `#${i + 1}`), document.createTextNode(rule.summary || rule.rule || ""));
    box.append(card);
  });
}

async function initDashboard() {
  DATA = await call("GET", "/data");
  renderProductSelect();
  renderProductsTable();
  selectProduct(rankedProducts()[0].Id);
  $("toggle-all").addEventListener("click", () => { showAll = !showAll; renderProductsTable(); });
  await refreshRules();
}

/* ---------------- Chat pop-up ---------------- */

const ALLOWED = [".pdf", ".eml", ".csv", ".txt"];
const LABELS = { proposal: "Proposal", question: "Question", data_gap: "Data gap", decline: "Declined", plan: "New plan" };
const messages = $("messages");
const text = $("text");
const send = $("send");
const chips = $("chips");
const fileInput = $("file-input");
const drop = $("drop");
const chat = $("chat");
let attached = [];
let busy = false;

function openChat(open) {
  chat.hidden = !open;
  $("chat-open").setAttribute("aria-label", open ? "Close chat" : "Open chat");
  if (open) text.focus();
}

function scrollDown() { messages.scrollTop = messages.scrollHeight; }

function addUser(message, files) {
  const wrap = el("div", "msg user");
  if (files.length) {
    const list = el("div", "files");
    files.forEach((f) => list.append(el("span", "file-tag", `📎 ${f.name}`)));
    wrap.append(list);
  }
  if (message) wrap.append(el("div", "bubble", message));
  messages.append(wrap);
  scrollDown();
}

function addAgent(type, message, extra) {
  const wrap = el("div", `msg agent ${type || ""}`);
  const bubble = el("div", "bubble");
  if (LABELS[type]) bubble.append(el("span", `badge ${type}`, LABELS[type]), document.createElement("br"));
  bubble.append(document.createTextNode(message));
  if (extra) bubble.append(extra);
  wrap.append(bubble);
  messages.append(wrap);
  scrollDown();
  return wrap;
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
    const chip = el("span", "chip", `📎 ${file.name}`);
    const remove = el("button", "", "×");
    remove.type = "button";
    remove.title = "Remove";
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

function setBusy(value) { busy = value; send.disabled = value; }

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
  const typing = addAgent("", "RuleCast is reading…");
  typing.classList.add("typing");
  try {
    const payload = {
      text: message,
      files: await Promise.all(files.map(async (f) => ({ name: f.name, content_base64: await readBase64(f) }))),
    };
    const reply = await call("POST", "/message", payload);
    typing.remove();
    let actions;
    if (reply.type === "proposal") {
      actions = el("div", "actions");
      const approve = el("button", "approve", "Approve");
      approve.type = "button";
      approve.onclick = () => approveProposal(approve);
      actions.append(approve);
    }
    addAgent(reply.type, reply.text, actions);
  } catch (error) {
    typing.remove();
    addAgent("", `Something went wrong: ${error.message}`).classList.add("error");
  } finally {
    setBusy(false);
    text.focus();
  }
}

async function approveProposal(button) {
  if (busy) return;
  button.disabled = true;
  button.textContent = "Approving…";
  setBusy(true);
  try {
    const plan = await call("POST", "/approve");
    button.textContent = "Approved ✓";
    addAgent("plan", `${plan.explanation || "The plan was updated."}\n${plan.orders.length} order lines in the plan.`);
    await refreshRules();
  } catch (error) {
    button.disabled = false;
    button.textContent = "Approve";
    addAgent("", `Approval failed: ${error.message}`).classList.add("error");
  } finally {
    setBusy(false);
  }
}

$("chat-open").addEventListener("click", () => openChat(chat.hidden));
$("chat-close").addEventListener("click", () => openChat(false));
$("composer").addEventListener("submit", (event) => { event.preventDefault(); sendMessage(); });
text.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); sendMessage(); }
});
text.addEventListener("input", autoGrow);
fileInput.addEventListener("change", () => { addFiles(fileInput.files); fileInput.value = ""; });

$("reset").addEventListener("click", async () => {
  if (busy) return;
  await call("POST", "/reset");
  messages.replaceChildren(messages.firstElementChild);
  attached = [];
  renderChips();
  await refreshRules();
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
  $("tiles").replaceChildren(el("p", "muted", `Could not load the data: ${error.message}`));
});
