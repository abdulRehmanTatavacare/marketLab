(() => {
  const clock = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const labels = {
    closed: "Market closed", waiting: "Waiting for quotes", token_required: "Upstox token required",
    connecting: "Connecting to Upstox", reconnecting: "Reconnecting to Upstox",
    streaming: "Live · Upstox", snapshot: "Upstox snapshot"
  };
  const monitor = new URLSearchParams(location.search).get("verifyQuotes");
  const start = Date.parse(monitor + "T09:15:00+05:30") / 1000;
  const end = start + 900;
  const sent = new Map();
  window.quoteMonitorDate = monitor;
  window.recordQuoteDisplay = (panel, meta, visible) => {
    const shown = Date.now() / 1000;
    if (!monitor || meta?.state !== "streaming" || !(meta.feed_at >= start && shown < end)
        || sent.get(panel) === meta.feed_at) return;
    sent.set(panel, meta.feed_at);
    fetch("/api/quotes/display-check", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({date:monitor,panel,feed_at:meta.feed_at,shown_at:shown,visible})})
      .catch(() => { if (sent.get(panel) === meta.feed_at) sent.delete(panel); });
  };
  window.marketFeedLabel = (meta = {}, received = Date.now()) => {
    const label = labels[meta.state] || "Waiting for quotes";
    const stamp = meta.quote_at ? clock.format(new Date(meta.quote_at * 1000)) + " IST" : "unavailable";
    const lag = meta.state === "streaming" && meta.feed_at
      ? Math.max(0, (received - meta.feed_at * 1000) / 1000).toFixed(2) + " s"
      : "unavailable";
    return label + " · Updated " + stamp + " · Lag " + lag;
  };
})();
