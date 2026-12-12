// Planner chat: talks to the six calls of challenge/INTERFACE.md on the same server.

const ALLOWED = [".pdf", ".eml", ".csv", ".txt"];
const LABELS = { proposal: "Proposal", question: "Question", data_gap: "Data gap", decline: "Declined", plan: "New plan" };

const $ = (id) => document.getElementById(id);
const messages = $("messages");
const text = $("text");
const send = $("send");
const chips = $("chips");
const fileInput = $("file-input");
const drop = $("drop");
let attached = [];
let busy = false;

async function call(method, path, body) {
  const response = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new Error(`${method} ${path} failed (${response.status})`);
  return response.json();
}

function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function scrollDown() {
  messages.scrollTop = messages.scrollHeight;
}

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
    const ok = ALLOWED.some((ext) => file.name.toLowerCase().endsWith(ext));
    if (!ok) {
      addAgent("decline", `${file.name} is not supported. Attach a PDF, email (.eml), CSV or text file.`);
      continue;
    }
    attached.push(file);
  }
  renderChips();
}

function setBusy(value) {
  busy = value;
  send.disabled = value;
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
    await refreshSide();
  } catch (error) {
    button.disabled = false;
    button.textContent = "Approve";
    addAgent("", `Approval failed: ${error.message}`).classList.add("error");
  } finally {
    setBusy(false);
  }
}

async function refreshSide() {
  const [rules, plan] = await Promise.all([call("GET", "/rules"), call("GET", "/plan")]);

  const rulesPanel = $("tab-rules");
  rulesPanel.replaceChildren();
  if (!rules.rules.length) rulesPanel.append(el("p", "empty", "No active rules yet."));
  rules.rules.forEach((rule, index) => {
    const card = el("div", "rule");
    card.append(el("strong", "", rule.rule_id || `#${index + 1}`));
    card.append(document.createTextNode(rule.summary || rule.rule || JSON.stringify(rule)));
    if (rule.files && rule.files.length) card.append(el("small", "", `From: ${rule.files.join(", ")}`));
    rulesPanel.append(card);
  });

  const planPanel = $("tab-plan");
  planPanel.replaceChildren(el("p", "explanation", plan.explanation || ""));
  if (!plan.orders.length) {
    planPanel.append(el("p", "empty", "No order lines."));
    return;
  }
  const table = el("table");
  const head = el("tr");
  ["Supplier", "Product", "Warehouse", "Week", "Qty"].forEach((h) => head.append(el("th", "", h)));
  table.append(head);
  plan.orders.forEach((o) => {
    const row = el("tr");
    [o.SupplierId, o.ProductId, o.WarehouseId, o.OrderWeek, o.Quantity.toLocaleString()].forEach((v) =>
      row.append(el("td", "", String(v))));
    table.append(row);
  });
  planPanel.append(table);
}

function autoGrow() {
  text.style.height = "auto";
  text.style.height = `${Math.min(text.scrollHeight, 160)}px`;
  text.style.overflowY = text.scrollHeight > 160 ? "auto" : "hidden";
}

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
  await refreshSide();
});

document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
  $("tab-rules").hidden = tab.dataset.tab !== "rules";
  $("tab-plan").hidden = tab.dataset.tab !== "plan";
}));

let dragDepth = 0;
window.addEventListener("dragenter", (e) => { e.preventDefault(); dragDepth++; drop.hidden = false; });
window.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; drop.hidden = true; } });
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  e.preventDefault();
  dragDepth = 0;
  drop.hidden = true;
  addFiles(e.dataTransfer.files);
});

refreshSide().catch(() => {});
text.focus();
