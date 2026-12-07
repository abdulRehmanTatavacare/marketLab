"use strict";

const playbooks = {
  "opening-range-retest": "Opening-range retest",
  "dow-pullback": "Dow pullback continuation",
};
const clockTime = new Intl.DateTimeFormat("en-IN", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "Asia/Kolkata",
});
const displayTime = stamp => dateLabel(stamp, clockTime);
const getScalper = id => document.getElementById("scalper-" + id);

function setupCard(key, card, note, position) {
  const box = chatElement("article", null, "setup");
  const plan = card?.plan || (position?.playbook === key ? position : null);
  box.dataset.active = String(Boolean(plan && !plan.unresolved));
  const action = plan ? plan.unresolved ? "Exit unresolved" :
    plan.type === "CE" ? "Buy Call · Paper" : "Buy Put · Paper" : "Wait";
  box.append(chatElement("h3", playbooks[key]), chatElement("strong", action),
    chatElement("p", card?.note || plan?.setup_note || note));
  if (plan) {
    box.append(chatElement("p", `NIFTY ${chatNumber.format(plan.strike)} ${plan.type} · ${dateLabel(plan.expiry)}`),
      chatFacts([["Bid / ask", `${money(plan.bid)} / ${money(plan.ask)}`], ["Entry cap / paper fill", money(plan.entry)],
        ["Stop", money(plan.stop)], ["T1 · paper exit", money(plan.targets[0].premium)],
        ["T2 · reference", money(plan.targets[1].premium)], ["Risk per lot", money(plan.risk_per_lot)],
        ["Signal expiry (IST)", displayTime(plan.signal_expires)], ["Exit cutoff (IST)", displayTime(plan.deadline)]]));
  }
  return box;
}

function tradeTable(trades, label) {
  if (!trades.length) return chatElement("p", "No closed trades.");
  const wrap = chatElement("div", null, "table");
  wrap.tabIndex = 0;
  wrap.setAttribute("role", "region");
  wrap.setAttribute("aria-label", label);
  const table = chatElement("table");
  const header = table.createTHead().insertRow();
  for (const name of ["Session", "Playbook", "Contract", "Entry IST", "Exit IST", "Fill", "Exit", "Result", "Net"]) {
    const cell = chatElement("th", name);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const trade of [...trades].reverse()) {
    const row = body.insertRow();
    for (const value of [trade.date, playbooks[trade.playbook], trade.contract ||
      `NIFTY ${trade.strike} ${trade.type} · ${trade.expiry}`, displayTime(trade.entry_at),
      displayTime(trade.exit_at), money(trade.entry), money(trade.exit), trade.reason, money(trade.net)]) {
      row.insertCell().textContent = value;
    }
  }
  wrap.append(table);
  return wrap;
}

function replayView(report) {
  if (!report) return [chatElement("p", "No replay has been saved yet.")];
  const coverage = Object.values(report.coverage);
  const details = chatElement("details");
  details.append(chatElement("summary", "Session coverage and skipped signals"),
    chatElement("p", Object.entries(report.coverage).map(([day, minutes]) => `${day} · ${minutes}/75 minutes`).join(" | ")),
    chatElement("p", Object.entries(report.exclusions).map(([key, count]) => `${key.replaceAll("_", " ")} · ${count}`).join(" | ") || "No rejected orders."),
    tradeTable(report.trades, "Replay trades"));
  return [chatElement("p", `${report.start} to ${report.end} · ${coverage.filter(n => n === 75).length}/${coverage.length} fully covered index sessions`),
    chatElement("p", (report.signal_timeframe ? `Signals: ${report.signal_timeframe} · ` : "") + report.source + (report.listed_expiry ? ` Expiry ${report.listed_expiry}.` : "")),
    chatFacts([["Closed trades", report.trades.length], ["Net P&L", money(report.net)],
      ["Max realized drawdown", money(report.max_drawdown)], ["T1 hits", report.target_hits],
      ["Range retest signals", report.signals["opening-range-retest"] || 0],
      ["Dow pullback signals", report.signals["dow-pullback"] || 0]]), details];
}

let replayRendered = false;
async function refreshScalper() {
  try {
    const response = await fetch("/api/options/morning-scalper", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const data = await response.json();
    getScalper("status").textContent = (data.signal_timeframe ? `Live signals: ${data.signal_timeframe} · ` : "") + data.note;
    const {journal, cards} = data;
    getScalper("cards").replaceChildren(...Object.keys(playbooks).map(key =>
      setupCard(key, cards?.find(card => card.playbook === key), data.note, journal.position)));
    getScalper("position").textContent = `One lot per trade · ${data.max_trades} entries max · ${money(data.loss_limit)} daily risk budget · ${money(data.capital)} paper capital`;
    const trades = journal.trades.slice(-50);
    if (getScalper("journal").dataset.count !== String(journal.trades.length)) {
      getScalper("journal").replaceChildren(tradeTable(trades, "Live paper trades"));
      getScalper("journal").dataset.count = journal.trades.length;
    }
    if (!replayRendered) {
      getScalper("replay").replaceChildren(...replayView(data.replay));
      replayRendered = Boolean(data.replay);
    }
  } catch {
    getScalper("status").textContent = "Local monitor unavailable. Sign in to Market Lab or wait for the next refresh.";
    getScalper("cards").replaceChildren();
  }
}
refreshScalper();
setInterval(refreshScalper, 10000);
