"use strict";

const chatNumber = new Intl.NumberFormat("en-IN", {maximumFractionDigits: 3});
const chatMoney = new Intl.NumberFormat("en-IN", {style: "currency", currency: "INR"});
const chatDate = new Intl.DateTimeFormat("en-IN", {dateStyle: "medium", timeZone: "Asia/Kolkata"});
const chatStamp = new Intl.DateTimeFormat("en-IN", {dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata"});
const numeric = value => typeof value === "number" && Number.isFinite(value);
const money = value => numeric(value) ? chatMoney.format(value) : "Unavailable";
const dateLabel = (value, formatter=chatDate) => value && Number.isFinite(Date.parse(value)) ? formatter.format(new Date(value)) : "Unavailable";

function chatElement(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function chatFacts(entries) {
  const list = chatElement("dl", null, "chat-facts");
  for (const [label, value] of entries) {
    const item = chatElement("div");
    item.append(chatElement("dt", label), chatElement("dd", value));
    list.append(item);
  }
  return list;
}

function dividendScenario(row) {
  const details = chatElement("details", null, "chat-disclosure");
  details.append(chatElement("summary", "Entry, exit and capital scenario"));
  details.append(chatFacts([["Maximum entry", money(row.entry_cap)], ["Exit reference", money(row.exit_reference)],
    ["Watch reference price", money(row.reference_price)], ["Reference date", dateLabel(row.price_date)]]));
  if (!numeric(row.entry_cap) || row.entry_cap <= 0 || !numeric(row.exit_reference) || !numeric(row.amount)) return details;

  const inputs = chatElement("div", null, "scenario-inputs");
  const fields = [["Capital limit (₹)", "0.01"], ["Maximum loss (₹)", "0.01"], ["Stress exit price (₹)", "0"]];
  const controls = fields.map(([title, min]) => {
    const label = chatElement("label", title);
    const input = chatElement("input");
    Object.assign(input, {type:"number", min, step:"0.01", inputMode:"decimal"});
    label.append(input);
    inputs.append(label);
    return input;
  });
  const result = chatElement("output", "Enter all three inputs to size a scenario.", "scenario-result");
  inputs.addEventListener("input", () => {
    const [capital, limit, stress] = controls.map(input => input.valueAsNumber);
    const entry = row.entry_cap;
    const cost = entry * 0.003;
    const loss = entry + cost - stress;
    if (!controls.every(input => input.validity.valid && Number.isFinite(input.valueAsNumber)) || capital <= 0 || limit <= 0 || stress < 0 || stress >= entry) {
      result.textContent = "Use positive capital and loss limits, and a stress exit below the entry cap.";
      return;
    }
    const shares = Math.min(Math.floor(capital / (entry + cost)), Math.floor(limit / loss));
    if (!Number.isSafeInteger(shares)) {
      result.textContent = "Enter a smaller capital and loss limit.";
      return;
    }
    const net = shares * (row.exit_reference + row.amount * 0.7 - entry - cost);
    result.textContent = `${chatNumber.format(shares)} shares · ${money(shares * (entry + cost))} capital including costs · ${money(shares * loss)} stress loss · ${money(net)} net at exit reference`;
  });
  details.append(inputs, result, chatElement("small",
    "Uses the entry cap, 0.30% round-trip costs and 30% dividend tax. Stress loss excludes the dividend. The stress exit is an assumption.", "scenario-note"));
  return details;
}

function optionSetupCard(row) {
  const setup = row?.buy_setup;
  if (!setup || !["CE","PE"].includes(row.side)) return null;
  const candidate = setup.state === "candidate";
  const panel = chatElement("section", null, "chat-component");
  const card = chatElement("section", null, "chat-data-card");
  panel.append(chatElement("h2", "Option buy setup"), card);
  card.append(chatElement("h3", `${row.symbol} ${chatNumber.format(row.strike)} ${row.side} · ${dateLabel(row.expiry)}`),
    chatElement("p", candidate ? (row.side === "CE" ? "Buy call candidate" : "Buy put candidate") : "Wait", "quote-metric"),
    chatElement("p", setup.reason),
    chatElement("small", `${row.interval} · Candle started ${dateLabel(setup.candle_at, chatStamp)} IST`));
  if (candidate) {
    card.append(chatFacts([["Strategy", setup.strategy], ["Entry reference", money(setup.entry)],
      ["Stop below entry", money(setup.stop)], ["Target above entry", money(setup.target)],
      ["Premium risk per unit", money(setup.risk_per_unit)], ["Gross reward / risk", `${setup.gross_reward_risk}R`]]),
      chatElement("small", "Candle-based scenario before fees and slippage. Verify the live premium, spread and lot size."));
  }
  const details = chatElement("details", null, "chat-disclosure");
  const indicator = key => numeric(setup.indicators?.[key]) ? chatNumber.format(setup.indicators[key]) : "Unavailable";
  details.append(chatElement("summary", "EMA and RSI readings"),
    chatFacts([["EMA 9", indicator("ema9")], ["EMA 20", indicator("ema20")],
      ["EMA 100", indicator("ema100")], ["RSI 14", indicator("rsi14")]]));
  card.append(details);
  return panel;
}

function renderChatComponent(component) {
  if (component?.type === "option_setup") return optionSetupCard(component.rows?.[0]);
  if (!["dividends", "overview"].includes(component?.type) || !Array.isArray(component.rows)) return null;
  const dividend = component.type === "dividends";
  const panel = chatElement("section", null, "chat-component");
  const heading = dividend ? "Dividend Watch" : "Market snapshot";
  panel.append(chatElement("h2", heading));
  if (!dividend && typeof component.phase === "string") panel.append(chatElement("small", "Indian cash market " + component.phase));
  const grid = chatElement("div", null, "chat-card-grid");
  for (const row of component.rows.slice(0, 30)) {
    if (!row || typeof (dividend ? row.symbol : row.name) !== "string") continue;
    const card = chatElement("section", null, "chat-data-card");
    card.append(chatElement("h3", dividend ? row.symbol : row.name));
    if (dividend) {
      const yieldLabel = numeric(row.upstox_event_yield_pct) ? chatNumber.format(row.upstox_event_yield_pct) + "%" : "Unavailable";
      card.append(chatElement("p", typeof row.name === "string" ? row.name : null, "quote-caption"),
        chatElement("strong", yieldLabel, "quote-metric"),
        chatElement("small", "Gross yield for this dividend at the Upstox price"),
        chatFacts([["Dividend per share", money(row.amount)], ["Upstox price", money(row.upstox_price)],
          ["Upstox trade time (IST)", dateLabel(row.upstox_quote_at, chatStamp)], ["Last eligible buy", dateLabel(row.last_buy)],
          ["Ex-date", dateLabel(row.ex_date)], ["Payment by", dateLabel(row.pay_by)]]), dividendScenario(row));
    } else {
      card.append(chatElement("strong", numeric(row.price) ? chatNumber.format(row.price) : "Unavailable", "quote-metric"),
        chatFacts([["Change", numeric(row.change_pct) ? chatNumber.format(row.change_pct) + "%" : "Unavailable"],
          ["Quote time (IST)", dateLabel(row.time, chatStamp)]]));
    }
    grid.append(card);
  }
  if (!grid.childElementCount) return null;
  const extra = [...grid.children].slice(4);
  panel.append(grid);
  if (extra.length) {
    const more = chatElement("details", null, "chat-disclosure");
    const rest = chatElement("div", null, "chat-card-grid");
    rest.append(...extra);
    more.append(chatElement("summary", `Show ${extra.length} more`), rest);
    panel.append(more);
  }
  return panel;
}
