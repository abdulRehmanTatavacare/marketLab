"use strict";

const modules = {
  "smart-host": "/smart.html",
  "personal-host": "/personal.html",
  "gap-host": "/gap-backtest.html",
  "sector-host": "/sector.html",
  "lab-host": "/lab.html",
  "setups-host": "/intraday-setups.html",
  "scalper-host": "/morning-scalper.html",
  "chain-host": "/option-chain.html",
  "options-host": "/options.html",
  "ipo-host": "/ipo-rankings.html",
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
    if (id === "scalper-host") {
      const scripts = await Promise.all(["/chat-components.js?v=2", "/morning-scalper.js?v=2"].map(async path => {
        const response = await fetch(path);
        if (!response.ok) throw new Error("Morning Scalper script unavailable.");
        return response.text();
      }));
      code.push(scripts.join("\n"));
    }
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
  document.getElementById("daily-bulletin").hidden = !home;
  document.getElementById("market-breadth").hidden = !home;
  if (showOverview) {
    refreshOverview();
    void refreshBulletin();
    void refreshBreadth();
  }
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
  const detail = overviewText("small", note);
  detail.className = "overview-note";
  card.append(overviewText("small", title), main, detail);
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

function overviewHypothesis(title, result, tone, session, opening = false) {
  const card = overviewCard(title, result.label, result.pct, result.note, tone);
  card.classList.add("overview-outlook");
  if (session?.date) {
    const day = new Intl.DateTimeFormat("en-IN", {timeZone:"Asia/Kolkata", weekday:"short",
      day:"numeric", month:"short", year:"numeric"}).format(new Date(session.date + "T00:00:00+05:30"));
    const mode = session.mode === "forecast" ? "Next session forecast" : opening ? "Actual open" : "Current session";
    const stamp = overviewText("small", `${mode} · ${day}`);
    stamp.className = "overview-session";
    card.firstElementChild.after(stamp);
  }
  if (Number.isFinite(result.confidence)) {
    const confidence = overviewText("small", `Signal confidence ${result.confidence}/100`);
    confidence.className = "overview-spread";
    confidence.title = "Based on signal coverage and agreement. This score is uncalibrated.";
    card.append(confidence);
  }
  return card;
}

function appendClosingOutlook(card, outlook, session) {
  if (!outlook) return;
  const label = outlook.date === session?.date && session.mode === "forecast"
    ? "Close range" : `Close range ${outlook.date}`;
  for (const [name, result] of [["NIFTY 50", outlook.NIFTY], ["SENSEX", outlook.SENSEX]]) {
    const available = Number.isFinite(result.estimate);
    const range = available ? `${overviewNumber.format(result.low)}–${overviewNumber.format(result.high)}` : "Unavailable";
    const line = overviewText("small", `${name} ${label} · ${range}`);
    line.className = "overview-session";
    line.title = available
      ? `Closing estimate ${overviewNumber.format(result.estimate)}. Range uses the middle 80% of the last 120 daily moves.`
      : result.note;
    card.append(line);
  }
}

function renderOverview(data) {
  const {quotes, benchmarks, flows, gap, sentiment} = data;
  const tone = label => ({ "Gap up": "up", "Gap down": "down", Bullish: "up", Bearish: "down" })[label];
  const sentimentCard = overviewHypothesis("Market sentiment", sentiment, tone(sentiment.label), data.session);
  appendClosingOutlook(sentimentCard, data.closing_outlook, data.session);
  document.getElementById("overview-strip").replaceChildren(
    overviewQuote("SENSEX", quotes.SENSEX),
    giftOverviewCard(quotes["GIFT NIFTY"], data.gift_spread),
    overviewHypothesis(data.phase === "open" ? "NIFTY opening gap" : "NIFTY opening outlook", gap, tone(gap.label), data.session, true),
    sentimentCard,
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
    document.querySelectorAll("#overview-strip article > .overview-note").forEach(
      item => { item.textContent = "Refresh failed · last available value"; }
    );
  }
}

setInterval(refreshOverview, 15000);

const bulletinDayFormat = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit",
});
const bulletinFullDate = new Intl.DateTimeFormat("en-IN", {timeZone: "Asia/Kolkata", dateStyle: "full"});
const bulletinClock = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit",
});
const bulletinMonths = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
let bulletinRequest = 0;

function bulletinDay(stamp) {
  if (!stamp || !Number.isFinite(Date.parse(stamp))) return "";
  const parts = Object.fromEntries(bulletinDayFormat.formatToParts(new Date(stamp)).map(({type,value}) => [type,value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
}

function bulletinIssueDay(date) {
  if (/^\d{4}-\d{2}-\d{2}$/.test(date || "")) return date;
  const match = /^(\d{1,2})-([A-Za-z]{3})-(\d{4})$/.exec(date || "");
  const month = match ? bulletinMonths.indexOf(match[2]) + 1 : 0;
  return month ? `${match[3]}-${String(month).padStart(2,"0")}-${match[1].padStart(2,"0")}` : "";
}

function bulletinList(rows) {
  const list = document.createElement("ul");
  for (const {title, detail, href} of rows) {
    const item = document.createElement("li");
    const external = /^https:\/\//i.test(href || "");
    const link = external || /^#[a-z-]+$/.test(href || "");
    const label = overviewText(link ? "a" : "strong", title);
    if (link) label.href = href;
    if (external) {
      label.target = "_blank";
      label.rel = "noopener noreferrer";
    }
    item.append(label);
    if (detail) item.append(overviewText("small", detail));
    list.append(item);
  }
  return list;
}

function bulletinCard(title, href, linkText, group, rows, empty) {
  const card = document.createElement("article");
  const header = document.createElement("header");
  const link = overviewText("a", linkText);
  link.href = href;
  header.append(overviewText("h3", title), link);
  card.append(header);
  if (group.status !== "fulfilled") {
    card.append(overviewText("p", "Source temporarily unavailable."));
    return card;
  }
  if (!rows.length) {
    card.append(overviewText("p", empty));
    return card;
  }
  card.append(bulletinList(rows.slice(0, 4)));
  if (rows.length > 4) {
    const more = document.createElement("details");
    more.append(overviewText("summary", `Show ${rows.length - 4} more`), bulletinList(rows.slice(4)));
    card.append(more);
  }
  return card;
}

async function refreshBulletin() {
  const section = document.getElementById("daily-bulletin");
  if (section.hidden) return;
  // Allow the initial route call to finish initializing the page formatters.
  await Promise.resolve();
  const revision = ++bulletinRequest;
  const date = document.getElementById("bulletin-date");
  const status = document.getElementById("bulletin-status");
  const grid = document.getElementById("bulletin-grid");
  const now = new Date();
  const day = bulletinDay(now);
  if (date.dateTime !== day) {
    date.dateTime = day;
    date.textContent = bulletinFullDate.format(now) + " · IST";
    grid.replaceChildren();
    status.textContent = "Loading today’s agenda…";
  }
  const read = async path => {
    const response = await fetch("/api/market/" + path, {cache: "no-store", signal: AbortSignal.timeout(20000)});
    if (!response.ok) throw new Error("Source unavailable");
    return response.json();
  };
  const [news, ipo, dividends] = await Promise.allSettled(["events","ipos","dividends"].map(read));
  if (section.hidden || revision !== bulletinRequest || bulletinDay(new Date()) !== day) return;

  const schedule = (news.value?.events || [])
    .filter(row => (row.time ? bulletinDay(row.time) : row.date) === day)
    .map(row => ({title: row.title, href: row.link,
      detail: (row.time ? bulletinClock.format(new Date(row.time)) + " IST" : "Time unannounced") + " · " + row.source}));
  const seen = new Set();
  const headlines = (news.value?.headlines || []).filter(row => {
    const key = row.title.trim().toLowerCase();
    if (bulletinDay(row.time) !== day || seen.has(key)) return false;
    seen.add(key);
    return true;
  }).map(row => ({title: row.title, href: row.link,
    detail: bulletinClock.format(new Date(row.time)) + " IST · " + row.source}));
  const closings = (ipo.value?.issues || []).filter(row =>
    ["OPEN","CLOSED"].includes(row.status) && bulletinIssueDay(row.close) === day)
    .map(row => ({title: row.name, href: row.nse_url || "#ipo-host",
      detail: [row.board === "MAINBOARD" || row.board === "Equity" ? "Mainboard" : row.board,
        Number.isFinite(row.implied_pct) ? `${row.implied_pct > 0 ? "+" : ""}${row.implied_pct}% GMP-implied` : ""].filter(Boolean).join(" · ")}));
  const eligible = (dividends.value?.dividends || []).filter(row => row.last_buy === day)
    .map(row => ({title: row.name || row.symbol, href: row.link || "#dividends-host",
      detail: [Number.isFinite(row.amount) ? `₹${row.amount} per share` : "Amount unavailable", "Ex-date " + row.ex_date].join(" · ")}));
  const opened = [...grid.querySelectorAll("article")].map(card => card.querySelector("details")?.open);
  grid.replaceChildren(
    bulletinCard("Scheduled releases & events", "#events-host", "Calendar", news, schedule, "No remaining events in today’s available calendars."),
    bulletinCard("Today’s headlines", "#events-host", "News", news, headlines, "No headlines dated today yet."),
    bulletinCard("IPOs closing today", "#ipo-host", "IPO Rankings", ipo, closings, "No IPO closing today in the available feed."),
    bulletinCard("Last eligible dividend buys", "#dividends-host", "Dividends", dividends, eligible, "No last-buy dates today in the available feed."),
  );
  [...grid.querySelectorAll("article")].forEach((card,index) => {
    if (opened[index] && card.querySelector("details")) card.querySelector("details").open = true;
  });
  status.textContent = [...(news.value?.notes || []), ...(ipo.value?.warnings || [])].join(" ");
}

setInterval(() => { if (!document.hidden) void refreshBulletin(); }, 300000);

function breadthReading(data) {
  const {moves, averages, extremes} = data;
  const up = moves.up ?? 0, down = moves.down ?? 0, flat = moves.flat ?? 0;
  const total = up + down + flat;
  const notes = [];
  if (total) {
    const time = data.live ? "In the latest quotes" : `On ${data.move_day}`;
    const direction = up === down ? "risers and fallers were evenly matched"
      : `${Math.round(100 * Math.max(up, down) / total)}% of covered stocks ${up > down ? "rose" : "fell"}`;
    notes.push(`${time}, ${direction}.`);
  }
  if (averages.sample50 && averages.sample200) {
    const medium = averages.above50 / averages.sample50;
    const long = averages.above200 / averages.sample200;
    if (medium > .5 && long < .5) {
      notes.push("A majority was above its 50-day average, while fewer than half were above its 200-day average.");
    } else if (medium < .5 && long > .5) {
      notes.push("Fewer than half were above their 50-day average, while a majority was above its 200-day average.");
    } else if (medium > .5 && long > .5) {
      notes.push("A majority traded above its average on both timeframes.");
    } else if (medium < .5 && long < .5) {
      notes.push("Fewer than half traded above their average on either timeframe.");
    }
  }
  if (extremes.sample && extremes.highs !== extremes.lows) {
    notes.push(extremes.highs > extremes.lows ? "New highs outnumbered new lows." : "New lows outnumbered new highs.");
  }
  if (notes.length) notes.push("Use breadth to check how widely stocks are participating in an index move.");
  return notes.join(" ");
}

async function refreshBreadth() {
  if (document.getElementById("market-breadth").hidden) return;
  const status = document.getElementById("breadth-status");
  const grid = document.getElementById("breadth-grid");
  const reading = document.getElementById("breadth-reading");
  try {
    const response = await fetch("/api/market/breadth", {cache:"no-store"});
    if (!response.ok) throw new Error();
    const data = await response.json();
    const {moves, averages, extremes} = data;
    if (!data.data_day) {
      status.textContent = "Waiting for NIFTY 500 daily history.";
      reading.hidden = true;
      grid.replaceChildren();
      return;
    }
    const up = moves.up ?? 0, down = moves.down ?? 0, flat = moves.flat ?? 0;
    const total = up + down + flat;
    const count = (hits, sample) => sample ? `${hits ?? 0} of ${sample} · ${Math.round((hits ?? 0) * 100 / sample)}%` : "Unavailable";
    const cards = [
      ["Advances / declines", total ? `${up} up · ${down} down · ${flat} flat` : "Waiting for fresh quotes",
        `${data.live ? "Live" : data.move_day} · ${total} of ${data.universe} stocks`,
        "Counts stocks above, below or unchanged from their prior close. It shows how widely stocks are moving together."],
      ["Above 50-day average", count(averages.above50, averages.sample50), data.data_day,
        "Share of covered stocks above their own 50-session closing average. A rising share suggests improving medium-term participation."],
      ["Above 200-day average", count(averages.above200, averages.sample200), data.data_day,
        "Share above the 200-session closing average. A majority above it signals broader long-term trend support."],
      ["52-week highs / lows", extremes.sample ? `${extremes.highs} highs · ${extremes.lows} lows` : "Unavailable",
        `${data.data_day} · ${extremes.sample ?? 0} stocks with 253 sessions`,
        "Counts stocks that broke their prior 252-session high or low. The balance shows whether fresh extremes favor strength or weakness."],
    ];
    grid.replaceChildren(...cards.map(([title, value, detail, explanation]) => {
      const card = document.createElement("article");
      card.className = "bulletin-card";
      card.append(overviewText("h3", title), overviewText("strong", value),
        overviewText("p", detail), overviewText("p", explanation));
      return card;
    }));
    reading.textContent = breadthReading(data);
    reading.hidden = !reading.textContent;
    status.textContent = data.data_day < data.latest_completed
      ? `Daily measures use ${data.data_day}. Latest completed session: ${data.latest_completed}.`
      : `Moving averages and 52-week extremes through ${data.data_day}.`;
  } catch {
    status.textContent = "Market breadth is temporarily unavailable.";
    reading.hidden = true;
    grid.replaceChildren();
  }
}
window.setInterval(refreshBreadth, 60000);
