"use strict";

const modules = {
  "smart-host": "/smart.html",
  "personal-host": "/personal.html",
  "gap-host": "/gap-backtest.html",
  "sector-host": "/sector.html",
  "lab-host": "/lab.html",
  "setups-host": "/intraday-setups.html",
  "chain-host": "/option-chain.html",
  "options-host": "/options.html",
  "events-host": "/market-events.html",
  "dividends-host": "/dividends.html",
  "long-term-host": "/long-term.html"
};
const deepLinks = {
  sectormap: "sector-host",
  "holdout-title": "setups-host",
  "regime-title": "setups-host",
  "fresh-adx-title": "setups-host",
  "replay-title": "setups-host",
  "opening-holdout-title": "setups-host",
  "shorter-range-holdout-title": "setups-host",
  "opening-morning-title": "setups-host",
  "opening-time-holdout-title": "setups-host",
  "index-time-holdout-title": "setups-host",
  "forward-paper-title": "setups-host",
  "pcr-holdout": "options-host",
  "pcr-windows": "options-host",
  comparison: "options-host"
};
const mounted = new Map();
const nav = [...document.querySelectorAll(".platform-nav a")];
const researchNav = document.querySelector(".research-nav");
researchNav.addEventListener("click", event => {
  if (event.target.closest("a")) researchNav.open = false;
});
document.addEventListener("click", event => {
  if (!researchNav.contains(event.target)) researchNav.open = false;
});
researchNav.addEventListener("keydown", event => {
  if (event.key === "Escape" && researchNav.open) {
    researchNav.open = false;
    researchNav.querySelector("summary").focus();
  }
});
let selected = "";
const overview = document.getElementById("market-overview");
const personalAccess = fetch("/api/auth/me", {cache: "no-store"})
  .then(response => response.ok ? response.json() : {})
  .then(account => account.personal_space === true)
  .catch(() => false);
personalAccess.then(allowed => {
  document.querySelector('.platform-nav a[href="#personal-host"]').hidden = !allowed;
});

function moduleFor(hash) {
  const id = hash.slice(1);
  if (id.startsWith("/")) return "sector-host";
  return Object.hasOwn(modules, id) ? id : deepLinks[id] || "smart-host";
}

function mount(id) {
  if (mounted.has(id)) return mounted.get(id);
  const host = document.getElementById(id);
  const loading = document.createElement("p");
  loading.className = "module-message";
  loading.setAttribute("role", "status");
  loading.textContent = "Loading module…";
  host.replaceChildren(loading);

  const task = (async () => {
    const response = await fetch(modules[id], {cache: "no-store"});
    if (!response.ok) throw new Error("Module unavailable.");
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const css = [...page.querySelectorAll("style")].map(style => style.textContent).join("\n")
      .replace(/:root/g, ":host").replace(/html,body\{/g, ":host{display:block;");
    const code = [...page.querySelectorAll("script:not([src])")].map(script => script.textContent);
    page.querySelectorAll("script").forEach(script => script.remove());
    const root = host.shadowRoot || host.attachShadow({mode: "open"});
    root.innerHTML = `<style>:host([hidden]){display:none!important} h1,h2,h3{font-family:var(--desk-heading)} [id]{scroll-margin-top:112px}\n${css}</style>` + page.body.innerHTML;
    const scoped = new Proxy(document, {get(target, property) {
      if (property === "hidden") return host.hidden || target.hidden;
      if (["getElementById", "querySelector", "querySelectorAll"].includes(property)) return root[property].bind(root);
      const value = target[property];
      return typeof value === "function" ? value.bind(target) : value;
    }});
    const interval = (callback, delay, ...args) => window.setInterval(() => {
      if (!host.hidden) callback(...args);
    }, delay);
    for (const script of code) new Function("document", "setInterval", script)(scoped, interval);
    return root;
  })().catch(() => {
    mounted.delete(id);
    const error = document.createElement("p");
    error.className = "module-message";
    error.setAttribute("role", "status");
    error.textContent = "This module could not load.";
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "platform-button";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => route());
    error.append(retry);
    const container = host.shadowRoot || host;
    container.replaceChildren(error);
    if (host.shadowRoot) {
      host.replaceChildren();
      const style = document.createElement("style");
      style.textContent = ":host([hidden]){display:none!important} p{margin:0;padding:26px} button{margin-left:10px}";
      container.prepend(style);
    }
    return null;
  });
  mounted.set(id, task);
  return task;
}

async function route() {
  const hash = location.hash;
  const id = moduleFor(hash);
  if (id === "personal-host") {
    const allowed = await personalAccess;
    if (location.hash !== hash) return null;
    if (!allowed) {
      location.replace("#home");
      return null;
    }
  }
  const home = !hash || hash === "#home" || hash === "#smart-host";
  const routeId = home ? "home" : id;
  if (routeId !== selected) window.scrollTo(0, 0);
  const showOverview = home && overview.hidden;
  selected = routeId;
  overview.hidden = !home;
  if (showOverview) refreshOverview();
  for (const key of Object.keys(modules)) document.getElementById(key).hidden = key !== id;
  for (const link of nav) {
    if (link.hash === "#" + routeId) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const root = await mount(id);
  if (root && location.hash === hash) {
    window.dispatchEvent(new Event("resize"));
    if (hash === "#smart-host") {
      document.getElementById(id).scrollIntoView({block:"start"});
    } else if (deepLinks[hash.slice(1)] === id) {
      root.getElementById(hash.slice(1))?.scrollIntoView({block:"start"});
    }
  }
  return root;
}

window.openMarketLabChart = async (...args) => {
  if (location.hash !== "#smart-host") location.hash = "#smart-host";
  if (await route()) window.labShow?.(...args);
};
window.addEventListener("hashchange", route);
route();

const chat = document.getElementById("chat-modal");
const frame = document.getElementById("chat-frame");
const chatToggle = document.getElementById("chat-toggle");
const openCharts = new Set();
function updateChartWorkspace() {
  document.documentElement.toggleAttribute("data-chart-open", openCharts.has(moduleFor(location.hash)));
}
window.addEventListener("market-lab:chart-visibility", ({detail}) => {
  if (detail.open) openCharts.add(detail.host);
  else openCharts.delete(detail.host);
  updateChartWorkspace();
});
window.addEventListener("hashchange", updateChartWorkspace);
chat.addEventListener("close", () => chatToggle.setAttribute("aria-expanded", "false"));
window.addEventListener("keydown", event => {
  if (event.key !== "Escape" || !chat.open) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  chat.close();
}, true);
let chartDraft = null;
function sendChartDraft() {
  if (!chartDraft || !frame.contentWindow) return;
  frame.contentWindow.postMessage({type:"market-lab:chart-draft", prompt:chartDraft}, location.origin);
}
function openChat() {
  if (!frame.hasAttribute("src")) frame.src = "/chat.html";
  if (!chat.open) {
    chat.show();
    chatToggle.setAttribute("aria-expanded", "true");
  }
  sendChartDraft();
}
frame.addEventListener("load", sendChartDraft);
window.addEventListener("message", event => {
  if (event.origin !== location.origin || event.source !== frame.contentWindow) return;
  if (event.data?.type === "market-lab:chart-draft-received" && event.data.prompt === chartDraft) chartDraft = null;
  if (event.data?.type === "market-lab:close-chat" && chat.open) chat.close();
});
chatToggle.addEventListener("click", openChat);
window.addEventListener("market-lab:ask-chart", event => {
  const {symbol, interval} = event.detail || {};
  if (typeof symbol !== "string" || !/^[A-Z0-9& ._-]{1,40}$/.test(symbol) ||
      !["1m", "5m", "15m", "60m", "1d"].includes(interval)) return;
  chartDraft = `Analyze the ${symbol} ${interval} chart. Explain the latest structure, nearby support and resistance, and what would invalidate the read. Include the latest candle time in IST.`;
  openChat();
});
window.addEventListener("market-lab:ask-chart-report", event => {
  const {view, symbol, expiry, strike, side, interval} = event.detail || {};
  const prompts = {
    swing: "Explain the Swing Trading equity chart. Summarize the reported net performance, drawdown and cash periods, and what the backtest assumes.",
    options: "Explain the Options Backtests equity chart. Compare the strategies, drawdowns and relevant window, using the saved reports."
  };
  if (view === "strike" && ["NIFTY","SENSEX"].includes(symbol) && /^\d{4}-\d{2}-\d{2}$/.test(expiry) &&
      Number.isFinite(strike) && ["CE","PE"].includes(side) && ["1m","5m","15m","60m","1d"].includes(interval)) {
    chartDraft = `Analyze the ${symbol} ${expiry} ${strike} ${side} option premium chart on ${interval} candles. Use the exact contract and explain the trend, nearby levels and latest candle time in IST. Evaluate it as a buy-only setup. If it qualifies, give premium levels with stop below entry and target above entry. If it does not qualify, explain why.`;
  } else if (view === "pcr" && ["NIFTY", "SENSEX"].includes(symbol) && /^\d{4}-\d{2}-\d{2}$/.test(expiry)) {
    chartDraft = `Explain the ${symbol} intraday PCR chart for expiry ${expiry}. Use available Upstox PCR history, give the latest timestamp in IST, and explain the limits of the signal.`;
  } else if (Object.hasOwn(prompts, view)) {
    chartDraft = prompts[view];
  } else return;
  openChat();
});
document.getElementById("upstox-connect").addEventListener("click", async event => {
  const button = event.currentTarget;
  const status = document.getElementById("upstox-connect-status");
  button.disabled = true;
  status.textContent = "";
  try {
    const response = await fetch("/api/options/upstox/connect", {method: "POST"});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    window.location.assign(result.authorization_url);
  } catch (error) {
    status.textContent = error.message;
    button.disabled = false;
  }
});

const search = document.getElementById("global-search");
const searchInput = document.getElementById("global-search-input");
const searchResults = document.getElementById("global-search-results");
let searchDelay, searchRevision = 0;
function hideSearch() {
  clearTimeout(searchDelay);
  searchRevision++;
  searchResults.hidden = true;
}
async function findMarkets() {
  hideSearch();
  const query = searchInput.value.trim(), revision = searchRevision;
  if (!query) return;
  try {
    const response = await fetch("/api/search?" + new URLSearchParams({q:query}));
    if (!response.ok) throw new Error();
    const rows = await response.json();
    if (revision !== searchRevision) return;
    searchResults.replaceChildren(...rows.map(row => {
      const link = document.createElement("a");
      const stock = row.type === "stock";
      link.href = stock ? "#/stock/" + encodeURIComponent(row.sym) : "#/sector/" + encodeURIComponent(row.name);
      link.append(overviewText("strong",stock ? row.sym : row.name),
        overviewText("small",stock ? row.name : "Sector"));
      return link;
    }));
    if (!rows.length) searchResults.append(overviewText("p","No matching NSE stocks or sectors."));
  } catch {
    if (revision !== searchRevision) return;
    searchResults.replaceChildren(overviewText("p","Search is temporarily unavailable."));
  }
  searchResults.hidden = false;
}
searchInput.addEventListener("input", () => {
  hideSearch();
  if (searchInput.value.trim()) searchDelay = setTimeout(findMarkets, 180);
});
search.addEventListener("submit", event => {
  event.preventDefault();
  const first = !searchResults.hidden && searchResults.querySelector("a");
  if (first) first.click(); else findMarkets();
});
search.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    hideSearch();
    searchInput.focus();
  } else if (event.key === "ArrowDown" && event.target === searchInput && !searchResults.hidden) {
    event.preventDefault();
    searchResults.querySelector("a")?.focus();
  }
});
searchResults.addEventListener("click", event => {
  if (event.target.closest("a")) {
    hideSearch();
    searchInput.value = "";
  }
});
document.addEventListener("click", event => { if (!search.contains(event.target)) hideSearch(); });

const overviewNumber = new Intl.NumberFormat("en-IN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const overviewTime = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23"
});

function overviewText(tag, value) {
  const element = document.createElement(tag);
  element.textContent = value;
  return element;
}

function overviewCard(title, value, pct, note, tone) {
  const card = document.createElement("article");
  const main = overviewText("strong", value);
  if (tone) main.dataset.tone = tone;
  if (pct != null) {
    const move = overviewText("span", (pct > 0 ? "+" : "") + overviewNumber.format(pct) + "%");
    move.className = "overview-move";
    move.dataset.tone = pct > 0 ? "up" : pct < 0 ? "down" : "";
    main.append(move);
  }
  card.append(overviewText("small", title), main, overviewText("small", note));
  return card;
}

function overviewQuote(name, row = {}) {
  const stamp = row.time ? overviewTime.format(new Date(row.time)) + " IST" : "Quote time unavailable";
  const lag = row.delay ? " · " + (row.delay >= 60 ? row.delay / 60 + " min" : row.delay + " sec") + " delayed" : "";
  return overviewCard(name, row.price == null ? "—" : overviewNumber.format(row.price), row.change_pct, stamp + lag);
}

function giftOverviewCard(row, spread) {
  const card = overviewQuote("GIFT NIFTY", row);
  if (row?.price) card.lastElementChild.append(" · " + (row.source || "Upstox"));
  if (row?.price_kind) card.lastElementChild.append(" · " + row.price_kind);
  const points = spread?.points;
  const delta = overviewText("small", Number.isFinite(points)
    ? `${points > 0 ? "+" : ""}${overviewNumber.format(points)} pts vs NIFTY 50`
    : "NIFTY 50 point difference unavailable");
  delta.className = "overview-spread";
  if (Number.isFinite(points)) {
    delta.dataset.tone = points > 0 ? "up" : points < 0 ? "down" : "";
    delta.title = "NIFTY 50 quote · " + overviewTime.format(new Date(spread.nifty_time)) + " IST";
  }
  card.append(delta);
  return card;
}

function overviewHypothesis(title, result, tone) {
  const card = overviewCard(title, result.label, result.pct, result.note, tone);
  card.classList.add("overview-outlook");
  if (Number.isFinite(result.confidence)) {
    const confidence = overviewText("small", `Signal confidence ${result.confidence}/100`);
    confidence.className = "overview-spread";
    confidence.title = "Based on signal coverage and agreement. This score is uncalibrated.";
    card.append(confidence);
  }
  return card;
}

function renderOverview(data) {
  const {quotes, benchmarks, flows, gap, sentiment} = data;
  const tone = label => ({ "Gap up": "up", "Gap down": "down", Bullish: "up", Bearish: "down" })[label];
  document.getElementById("overview-strip").replaceChildren(
    overviewQuote("SENSEX", quotes.SENSEX),
    giftOverviewCard(quotes["GIFT NIFTY"], data.gift_spread),
    overviewHypothesis(data.phase === "open" ? "NIFTY opening gap" : "NIFTY opening outlook", gap, tone(gap.label)),
    overviewHypothesis("Market sentiment", sentiment, tone(sentiment.label)),
    ...benchmarks.filter(name => name !== "SENSEX" && name !== "GIFT NIFTY")
      .map(name => overviewQuote(name === "NIFTY" ? "NIFTY 50" : name, quotes[name]))
  );
  const globalContext = {
    "S&P 500": ["United States", "broad risk appetite"],
    "Dow Jones": ["United States", "sentiment in industrials and other cyclical stocks"],
    "Nasdaq": ["United States", "sentiment in Indian IT shares"],
    "FTSE 100": ["United Kingdom", "sentiment in energy and commodity shares"],
    "DAX": ["Germany", "sentiment in autos and industrials"],
    "CAC 40": ["France", "sentiment in European and Indian cyclicals"],
    "Nikkei 225": ["Japan", "Asian risk appetite before India opens"],
    "Hang Seng": ["Hong Kong", "sentiment in Asian equities and Indian metals"],
  };
  document.getElementById("overview-global").replaceChildren(...data.global.map(name => {
    const [country, channel] = globalContext[name] || [];
    const quote = quotes[name];
    const card = overviewQuote(country ? `${name} (${country})` : name, quote);
    if (channel && Number.isFinite(quote?.change_pct)) {
      const bias = quote.change_pct >= 0.25 ? "Potential support for"
        : quote.change_pct <= -0.25 ? "Potential pressure on" : "Limited directional cue for";
      card.append(overviewText("small", `${bias} ${channel} next session.`));
    }
    return card;
  }));
  const flowContainer = document.getElementById("overview-flows");
  if (Object.keys(flows).length) {
    const table = document.createElement("table");
    table.className = "overview-flows";
    table.setAttribute("aria-label", "Cash flows in crore rupees");
    const header = table.createTHead().insertRow();
    for (const title of ["Category", "Session", "Buy", "Sell", "Net ₹ cr"]) {
      const th = overviewText("th", title);
      th.scope = "col";
      header.append(th);
    }
    const body = table.createTBody();
    const appendFlow = (group, name, row) => {
      const cells = group.insertRow();
      const signed = (row.net > 0 ? "+" : "") + overviewNumber.format(row.net);
      const direction = row.net > 0 ? "Positive" : row.net < 0 ? "Negative" : "Flat";
      for (const value of [name, row.date, overviewNumber.format(row.buy), overviewNumber.format(row.sell), signed + " · " + direction]) {
        cells.insertCell().textContent = value;
      }
      cells.lastElementChild.dataset.tone = row.net > 0 ? "up" : row.net < 0 ? "down" : "";
    };
    for (const [name, row] of Object.entries(flows)) appendFlow(body, name, row);
    const fii = flows["FII/FPI"], dii = flows.DII;
    if (fii?.date && fii.date === dii?.date && [fii,dii].every(row =>
      [row.buy,row.sell,row.net].every(Number.isFinite))) {
      appendFlow(table.createTFoot(), "Combined", {
        date:fii.date, buy:fii.buy + dii.buy, sell:fii.sell + dii.sell,
        net:Math.round((fii.net + dii.net) * 100) / 100
      });
    }
    flowContainer.replaceChildren(table);
  } else {
    flowContainer.replaceChildren(overviewText("p", "NSE cash flows unavailable."));
  }
  document.getElementById("overview-status").textContent =
    data.quote_status + " · Indian cash market " + data.phase + " · NSE flows " + data.flow_status;
}

async function refreshOverview() {
  if (overview.hidden) return;
  try {
    const response = await fetch("/api/market/overview", {cache: "no-store"});
    if (!response.ok) throw new Error("Market overview unavailable.");
    renderOverview(await response.json());
  } catch {
    document.getElementById("overview-status").textContent = "Market overview unavailable. Waiting for the next refresh.";
    document.querySelectorAll("#overview-strip article > small:nth-child(3)").forEach(
      item => { item.textContent = "Refresh failed · last available value"; }
    );
  }
}

setInterval(refreshOverview, 15000);
