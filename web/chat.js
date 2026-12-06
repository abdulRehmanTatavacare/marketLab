"use strict";

const get = id => document.getElementById(id);
const storageKey = "market-lab-chat-v1";
let accountKey = "";
let session;
const sessions = new Map();
const historyDate = new Intl.DateTimeFormat("en-IN", {
  dateStyle:"medium", timeStyle:"short", timeZone:"Asia/Kolkata"
});

const sourceLabels = {dividends:"NSE dividend calendar", platform_data:"Market Lab dashboard data", market:"Market data", options:"Options reports", compare_options:"Saved options comparison", options_chain:"Upstox options chain", intraday_setups:"NIFTY and SENSEX setups", intraday_pcr:"Intraday PCR archive and replay", research:"Research",
  signals:"Daily signals", strategy_lab:"Strategy Lab", jobs:"Job status", propose_job:"Job proposal"};
let configured = false;
let busy = false;
let startingJob = false;
let statusLoaded = false;
let actionsDrawn = false;

async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {cache:"no-store"} : {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "The request failed.");
  return data;
}

function scrollToLatest() {
  const thread = get("thread");
  thread.scrollTop = thread.scrollHeight;
}

function message(role, content, components = [], tools = []) {
  const box = document.createElement("article");
  box.className = "message " + role;
  box.setAttribute("aria-label", role === "user" ? "You" : "Market Lab");
  if (role === "assistant") {
    formatReply(box, content);
    for (const component of (Array.isArray(components) ? components : [])) {
      const view = renderChatComponent(component);
      if (view) box.append(view);
    }
    const sources = (Array.isArray(tools) ? tools : []).map(name => sourceLabels[name]).filter(Boolean);
    if (sources.length) box.append(chatElement("p", sources.join(" · "), "source"));
  }
  else {
    const text = document.createElement("p");
    text.textContent = content;
    box.append(text);
  }
  get("thread").append(box);
  get("welcome").hidden = true;
  scrollToLatest();
  return box;
}

function formattedText(element, text) {
  for (const part of text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)) {
    if (part.startsWith("**") && part.endsWith("**")) {
      const strong = document.createElement("strong");
      strong.textContent = part.slice(2,-2);
      element.append(strong);
    } else if (part.startsWith("`") && part.endsWith("`") && part.length > 1) {
      const code = document.createElement("code");
      code.textContent = part.slice(1,-1);
      element.append(code);
    } else element.append(document.createTextNode(part));
  }
}

function formatReply(box, content) {
  const lines = content.split("\n");
  const cells = line => line.trim().replace(/^\||\|$/g,"").split("|").map(cell => cell.trim());
  const tableLine = line => !!line?.trim().startsWith("|");
  const separator = line => /^\|?[ |:-]+\|?$/.test(line || "") && (line || "").includes("---");
  for (let i = 0; i < lines.length; ++i) {
    if (!lines[i].trim()) continue;
    if (tableLine(lines[i]) && separator(lines[i + 1])) {
      const wrapper = document.createElement("div");
      wrapper.className = "message-table";
      wrapper.tabIndex = 0;
      const table = document.createElement("table");
      const head = table.createTHead().insertRow();
      for (const title of cells(lines[i])) {
        const th = document.createElement("th");
        th.scope = "col";
        formattedText(th, title);
        head.append(th);
      }
      ++i;
      const body = table.createTBody();
      while (tableLine(lines[i + 1])) {
        const row = body.insertRow();
        for (const value of cells(lines[++i])) formattedText(row.insertCell(), value);
      }
      wrapper.append(table);
      box.append(wrapper);
    } else {
      const bullet = lines[i].match(/^\s*[-*]\s+(.*)$/);
      if (bullet) {
        const list = box.lastElementChild?.tagName === "UL" ? box.lastElementChild : document.createElement("ul");
        const item = document.createElement("li");
        formattedText(item, bullet[1]);
        list.append(item);
        if (!list.parentElement) box.append(list);
      } else {
        const heading = lines[i].match(/^#{1,6} (.*)$/);
        const paragraph = document.createElement(heading ? "h2" : "p");
        formattedText(paragraph, heading ? heading[1] : lines[i]);
        box.append(paragraph);
      }
    }
  }
}

function historyWarning(text) {
  const status = get("history-status");
  status.textContent = text;
  status.hidden = !text;
}

function persistSession(active = false) {
  if (!accountKey) return false;
  try {
    localStorage.setItem(accountKey + ":session:" + session.id, JSON.stringify(session));
    if (active) localStorage.setItem(accountKey + ":active", session.id);
    historyWarning("");
    return true;
  } catch {
    historyWarning("Chat history could not be saved in this browser.");
    return false;
  }
}

function renderHistory() {
  const rows = [...sessions.values()]
    .filter(item => item.messages.length || item.draft || item === session)
    .sort((a, b) => b.updatedAt - a.updatedAt);
  get("history-panel").replaceChildren(...rows.map(item => {
    const button = chatElement("button", "", "history-item");
    button.type = "button";
    button.disabled = busy;
    button.setAttribute("aria-current", String(item === session));
    const title = item.messages.find(msg => msg.role === "user")?.content || item.draft || "Untitled chat";
    button.append(chatElement("strong", title.replace(/\s+/g, " ").slice(0, 76)),
      chatElement("small", historyDate.format(item.updatedAt) + " IST"));
    button.addEventListener("click", () => {
      if (busy) return;
      showSession(item);
      toggleHistory(false);
      get("question").focus();
    });
    return button;
  }));
}

function toggleHistory(open) {
  get("history-toggle").setAttribute("aria-expanded", String(open));
  get("history-panel").hidden = !open;
  if (open) renderHistory();
}

function showSession(item) {
  session = item;
  get("session-id").textContent = "Session " + item.id;
  for (const box of get("thread").querySelectorAll(".message")) box.remove();
  get("welcome").hidden = false;
  get("question").value = item.draft || "";
  for (const msg of item.messages) message(msg.role, msg.content, msg.components, msg.tools);
  persistSession(true);
  updateComposer();
}

function newSession() {
  const id = crypto.randomUUID();
  const item = {id, updatedAt:Date.now(), messages:[], draft:""};
  sessions.set(id, item);
  showSession(item);
}

function saveDraft() {
  if (!session || busy) return;
  session.draft = get("question").value;
  session.updatedAt = Date.now();
  persistSession();
}

async function restoreChats() {
  let active;
  let legacy = [];
  try {
    const {chat_scope:scope} = await api("/api/auth/me");
    if (!scope) throw new Error("Chat history is unavailable.");
    accountKey = "market-lab-chat-v2:" + scope;
    const prefix = accountKey + ":session:";
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (!key?.startsWith(prefix)) continue;
      try {
        const item = JSON.parse(localStorage.getItem(key));
        if (item.id !== key.slice(prefix.length) || !Array.isArray(item.messages) ||
            !Number.isFinite(item.updatedAt)) continue;
        sessions.set(item.id, item);
      } catch {}
    }
    active = sessions.get(localStorage.getItem(accountKey + ":active"));
    const old = JSON.parse(sessionStorage.getItem(storageKey) || "[]");
    if (Array.isArray(old)) {
      legacy = old.filter(item => item && ["user","assistant"].includes(item.role) && typeof item.content === "string");
    }
  } catch {
    accountKey = "";
  }
  if (active) showSession(active);
  else newSession();
  if (legacy.length) {
    const id = crypto.randomUUID();
    const imported = {id, updatedAt:Date.now(), messages:legacy, draft:""};
    const current = session;
    sessions.set(id, imported);
    session = imported;
    const saved = persistSession(!active);
    if (saved) {
      try { sessionStorage.removeItem(storageKey); } catch {}
    }
    showSession(active ? current : imported);
  }
  if (!accountKey) historyWarning("Chat history is unavailable in this browser session.");
}

function updateComposer() {
  const disabled = !session || busy;
  get("send").disabled = !configured || disabled;
  get("new-chat").disabled = disabled;
  get("history-toggle").disabled = disabled;
  get("question").readOnly = disabled;
  get("compose").setAttribute("aria-busy", String(busy));
  if (!get("history-panel").hidden) renderHistory();
}

function actionButton(action, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.addEventListener("click", async () => {
    if (startingJob) return;
    startingJob = true;
    button.disabled = true;
    try {
      const {job} = await api("/api/chat/jobs", {action});
      message("assistant", "Started: " + job.label + ". Progress is shown under Platform jobs.");
      get("job-actions").parentElement.open = true;
      await refreshStatus();
      if (button.closest(".message")) button.textContent = "Job started";
      else button.disabled = false;
    } catch (error) {
      message("assistant", error.message);
      button.disabled = false;
    } finally {
      startingJob = false;
    }
  });
  return button;
}

async function refreshStatus() {
  try {
    const data = await api("/api/chat/status");
    configured = data.configured;
    statusLoaded = true;
    get("status").textContent = configured
      ? "Connected to Market Lab data"
      : "Chat needs an existing OpenAI key in the server environment or .env.local. Platform jobs are available.";
    if (!actionsDrawn) {
      for (const [action, label] of Object.entries(data.actions)) {
        get("job-actions").append(actionButton(action, label));
      }
      actionsDrawn = true;
    }
    const jobRows = data.jobs.map(job => {
      const row = document.createElement("p");
      row.textContent = job.label + " · " + job.status + (job.detail ? " · " + job.detail : "");
      return row;
    });
    get("jobs").replaceChildren(...jobRows);
  } catch {
    if (!statusLoaded) get("status").textContent = "Market Lab server is unavailable.";
  } finally {
    updateComposer();
  }
}

const chatsReady = restoreChats();

window.addEventListener("message", async event => {
  if (event.origin !== location.origin || event.source !== window.parent ||
      event.data?.type !== "market-lab:chart-draft" || typeof event.data.prompt !== "string") return;
  await chatsReady;
  if (busy) return;
  const input = get("question");
  if (input.value !== event.data.prompt) {
    input.value = [input.value.trim(), event.data.prompt].filter(Boolean).join("\n\n").slice(0, input.maxLength);
  }
  saveDraft();
  input.focus();
  event.source.postMessage({type:"market-lab:chart-draft-received", prompt:event.data.prompt}, location.origin);
});

window.addEventListener("keydown", event => {
  if (event.key !== "Escape" || window.parent === window) return;
  event.preventDefault();
  if (!get("history-panel").hidden) {
    toggleHistory(false);
    get("history-toggle").focus();
    return;
  }
  window.parent.postMessage({type:"market-lab:close-chat"}, location.origin);
});

get("ideas").addEventListener("click", event => {
  const prompt = event.target.closest("button")?.dataset.prompt;
  if (!prompt) return;
  get("question").value = prompt;
  saveDraft();
  get("question").focus();
});

get("compose").addEventListener("submit", async event => {
  event.preventDefault();
  const question = get("question").value.trim();
  if (!question || !session || busy || !configured) return;
  saveDraft();
  get("chat-retry-error")?.remove();
  busy = true;
  updateComposer();
  const promptBox = message("user", question);
  const pending = message("assistant", "Checking Market Lab…");
  pending.classList.add("pending");
  get("question").value = "";
  try {
    const history = [...session.messages, {role:"user", content:question}].slice(-15).map(({role,content}) => ({role,content:content.slice(0, 5000)}));
    const data = await api("/api/chat", {messages:history});
    pending.remove();
    session.messages.push({role:"user", content:question}, {role:"assistant", content:data.answer, tools:data.tools, components:data.components});
    session.draft = "";
    session.updatedAt = Date.now();
    persistSession();
    const box = message("assistant", data.answer, data.components, data.tools);
    const controls = document.createElement("div");
    controls.className = "reply-actions";
    for (const proposal of data.actions) controls.append(actionButton(proposal.action, "Run " + proposal.label));
    if (controls.childElementCount) box.append(controls);
    scrollToLatest();
  } catch (error) {
    pending.remove();
    promptBox.remove();
    const retryError = message("assistant", error.message + " Your message is ready to retry.");
    retryError.id = "chat-retry-error";
    retryError.setAttribute("role", "status");
    get("question").value = question;
  } finally {
    busy = false;
    updateComposer();
    get("question").focus();
  }
});

get("history-toggle").addEventListener("click", () => toggleHistory(get("history-panel").hidden));
get("new-chat").addEventListener("click", () => {
  if (busy || !session) return;
  if (session.messages.length || session.draft) newSession();
  toggleHistory(false);
  get("question").focus();
});
get("question").addEventListener("input", saveDraft);
get("question").addEventListener("keydown",event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    get("compose").requestSubmit();
  }
});
updateComposer();
refreshStatus();
setInterval(() => { if (!document.hidden) refreshStatus(); }, 5000);
