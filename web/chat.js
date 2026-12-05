"use strict";

const get = id => document.getElementById(id);
const storageKey = "market-lab-chat-v1";
let messages = [];
try {
  const saved = JSON.parse(sessionStorage.getItem(storageKey) || "[]");
  if (Array.isArray(saved)) messages = saved.slice(-14);
} catch {}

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

function persist() {
  try { sessionStorage.setItem(storageKey, JSON.stringify(messages)); } catch {}
}

function updateComposer() {
  get("send").disabled = !configured || busy;
  get("new-chat").disabled = busy;
  get("compose").setAttribute("aria-busy", String(busy));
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

window.addEventListener("message", event => {
  if (event.origin !== location.origin || event.source !== window.parent ||
      event.data?.type !== "market-lab:chart-draft" || typeof event.data.prompt !== "string") return;
  const input = get("question");
  if (input.value !== event.data.prompt) {
    input.value = [input.value.trim(), event.data.prompt].filter(Boolean).join("\n\n").slice(0, input.maxLength);
  }
  input.focus();
  event.source.postMessage({type:"market-lab:chart-draft-received", prompt:event.data.prompt}, location.origin);
});

window.addEventListener("keydown", event => {
  if (event.key !== "Escape" || window.parent === window) return;
  event.preventDefault();
  window.parent.postMessage({type:"market-lab:close-chat"}, location.origin);
});

get("ideas").addEventListener("click", event => {
  const prompt = event.target.closest("button")?.dataset.prompt;
  if (!prompt) return;
  get("question").value = prompt;
  get("question").focus();
});

get("compose").addEventListener("submit", async event => {
  event.preventDefault();
  const question = get("question").value.trim();
  if (!question || busy || !configured) return;
  get("chat-retry-error")?.remove();
  busy = true;
  updateComposer();
  const promptBox = message("user", question);
  const pending = message("assistant", "Checking Market Lab…");
  pending.classList.add("pending");
  get("question").value = "";
  try {
    const history = [...messages, {role:"user", content:question}].slice(-15).map(({role,content}) => ({role,content}));
    const data = await api("/api/chat", {messages:history});
    pending.remove();
    messages.push({role:"user", content:question}, {role:"assistant", content:data.answer.slice(0, 5000), tools:data.tools, components:data.components});
    if (messages.length > 14) messages.splice(0, messages.length - 14);
    persist();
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

for (const item of messages) {
  if (item && ["user","assistant"].includes(item.role) && typeof item.content === "string") message(item.role,item.content,item.components,item.tools);
}
get("new-chat").addEventListener("click", () => {
  messages = [];
  persist();
  for (const box of get("thread").querySelectorAll(".message")) box.remove();
  get("welcome").hidden = false;
  get("question").value = "";
  get("question").focus();
});
get("question").addEventListener("keydown",event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    get("compose").requestSubmit();
  }
});
refreshStatus();
setInterval(() => { if (!document.hidden) refreshStatus(); }, 5000);
