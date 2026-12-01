// Keeps the home page's demo bot current. Reads /demo.json every 10 seconds while the tab is visible.
(function () {
  "use strict";
  var root = document.getElementById("demo");
  if (!root || !window.fetch) { return; }
  var every = 10000, timer = null;

  function el(id) { return document.getElementById(id); }
  function money(v) {
    var b = document.createElement("b");
    b.className = v > 0 ? "pos" : v < 0 ? "neg" : "";
    b.textContent = (v >= 0 ? "+" : "-") + Math.abs(v).toFixed(2);
    return b;
  }
  function plain(text) { var b = document.createElement("b"); b.textContent = text; return b; }
  function put(id, node) {
    var box = el(id);
    if (!box || box.textContent === node.textContent) { return; }
    box.replaceChildren(node);
    box.classList.remove("changed"); void box.offsetWidth; box.classList.add("changed");
  }
  function cell(row, content) {
    var td = document.createElement("td");
    if (typeof content === "string") { td.textContent = content; } else { td.appendChild(content); }
    row.appendChild(td);
  }
  function show(d) {
    var status = el("demo-status");
    if (status.textContent !== d.status) { status.textContent = d.status; }
    el("demo-dot").className = "live-dot" + (d.running ? "" : " off");
    put("demo-pnl", money(d.stats.pnl));
    put("demo-day", money(d.pnl_24h));
    put("demo-trades", plain(String(d.stats.trades)));
    put("demo-won", plain(d.stats.win_rate === null ? "\u2014" : Math.round(d.stats.win_rate) + "%"));
    var chart = el("demo-chart"), empty = el("demo-empty");
    if (d.line) {
      el("demo-line").setAttribute("points", d.line.points);
      el("demo-zero").setAttribute("y1", d.line.zero_y); el("demo-zero").setAttribute("y2", d.line.zero_y);
    }
    chart.hidden = !d.line; empty.hidden = !!d.line;
    var body = el("demo-recent"), rows = document.createDocumentFragment();
    d.recent.forEach(function (t) {
      var tr = document.createElement("tr");
      cell(tr, t.market); cell(tr, String(t.side).toUpperCase()); cell(tr, "$" + Number(t.entry).toFixed(2)); cell(tr, money(t.pnl));
      rows.appendChild(tr);
    });
    body.replaceChildren(rows);
    el("demo-table").hidden = d.recent.length === 0;
    el("demo-at").textContent = "Updated " + new Date(d.at * 1000).toISOString().slice(11, 19) + " UTC";
  }
  function tick() {
    if (document.hidden) { return; }
    fetch(root.getAttribute("data-src"), { headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) { show(d); } })
      .catch(function () { /* keep what is on screen; the next tick tries again */ });
  }
  tick();
  timer = setInterval(tick, every);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { tick(); } });
})();
