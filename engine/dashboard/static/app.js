(function () {
  "use strict";
  var REGIME = {TRENDING: "ترند", MEAN_REVERTING: "تذبذب", HIGH_VOL_CHOP: "فوضى بتقلب عالي",
                ILLIQUID_SHOCK: "أزمة سيولة", UNKNOWN: "يجمع بيانات"};
  var VIEW = {LONG: ["شراء", "long"], SHORT: ["بيع", "short"], FLAT: ["خارج السوق", ""]};
  var SIDE = {buy: ["شراء", "long"], sell: ["بيع", "short"]};
  var STATUS = {VALIDATED: "جاهز", SENT: "مرسل", ACK: "على الدفتر", PARTIAL_FILL: "تنفّذ جزئيًا"};
  var state = {live: null, hist: null, nextT: 0};

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function add(parent) { for (var i = 1; i < arguments.length; i++) if (arguments[i]) parent.appendChild(arguments[i]); return parent; }
  function num(text, cls) { return el("span", "num" + (cls ? " " + cls : ""), text); }
  function money(x, sign) {
    if (x === null || x === undefined || isNaN(x)) return "—";
    var s = Math.abs(x).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
    return (x < 0 ? "-" : (sign && x > 0 ? "+" : "")) + "$" + s;
  }
  function px(x) {
    if (x === null || x === undefined) return "—";
    var d = x >= 1000 ? 2 : x >= 1 ? 4 : 6;
    return x.toLocaleString("en-US", {minimumFractionDigits: Math.min(d, 2), maximumFractionDigits: d});
  }
  function pct(x) { return (x > 0 ? "+" : "") + (100 * x).toFixed(2) + "%"; }
  function cls(x) { return x > 0 ? "up" : x < 0 ? "down" : ""; }
  function when(t) {
    if (!t) return "";
    return new Date(t).toLocaleString("ar-SA-u-nu-latn", {timeZone: "Asia/Riyadh", month: "short", day: "numeric",
                                                         hour: "2-digit", minute: "2-digit"});
  }
  function ago(s) {
    if (s === null || s === undefined) return "ما وصل شي";
    if (s < 60) return "قبل " + Math.round(s) + " ث";
    if (s < 3600) return "قبل " + Math.round(s / 60) + " د";
    return "قبل " + (s / 3600).toFixed(1) + " س";
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); return node; }
  function note(node, text) { add(clear(node), el("div", "empty-note", text)); }

  function get(url) {
    return fetch(url, {credentials: "same-origin", cache: "no-store"}).then(function (r) {
      if (r.status === 401) { location.reload(); throw new Error("login"); }
      return r.json();
    });
  }

  // ------------------------------------------------------------ equity chart (plain SVG, no outside scripts)
  function chart(points, start) {
    var box = clear($("chart"));
    if (!points || points.length < 2) { add(box, el("div", "empty", "المنحنى يبدأ يتعبّى مع الوقت (نقطة كل دقيقة)")); return; }
    var W = 600, H = 150, P = 6, NS = "http://www.w3.org/2000/svg";
    var t0 = points[0][0], t1 = points[points.length - 1][0];
    var lo = Infinity, hi = -Infinity;
    points.forEach(function (p) { lo = Math.min(lo, p[1]); hi = Math.max(hi, p[1]); });
    lo = Math.min(lo, start); hi = Math.max(hi, start);
    if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
    var pad = (hi - lo) * 0.12; hi += pad; lo -= pad;
    function x(t) { return P + (W - 2 * P) * (t1 > t0 ? (t - t0) / (t1 - t0) : 1); }
    function y(v) { return P + (H - 2 * P) * (1 - (v - lo) / (hi - lo)); }
    var d = points.map(function (p, i) { return (i ? "L" : "M") + x(p[0]).toFixed(1) + " " + y(p[1]).toFixed(1); }).join(" ");
    var last = points[points.length - 1][1];
    var color = last >= start ? "#22c55e" : "#f05252";
    var svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("preserveAspectRatio", "none");
    var defs = document.createElementNS(NS, "defs");
    var g = document.createElementNS(NS, "linearGradient");
    g.setAttribute("id", "fill"); g.setAttribute("x1", "0"); g.setAttribute("x2", "0"); g.setAttribute("y1", "0"); g.setAttribute("y2", "1");
    [["0", ".28"], ["1", "0"]].forEach(function (s) {
      var st = document.createElementNS(NS, "stop");
      st.setAttribute("offset", s[0]); st.setAttribute("stop-color", color); st.setAttribute("stop-opacity", s[1]);
      g.appendChild(st);
    });
    defs.appendChild(g); svg.appendChild(defs);
    var base = document.createElementNS(NS, "line");
    base.setAttribute("x1", P); base.setAttribute("x2", W - P); base.setAttribute("y1", y(start)); base.setAttribute("y2", y(start));
    base.setAttribute("stroke", "#2a3851"); base.setAttribute("stroke-dasharray", "4 5"); base.setAttribute("stroke-width", "1");
    base.setAttribute("vector-effect", "non-scaling-stroke");
    svg.appendChild(base);
    var area = document.createElementNS(NS, "path");
    area.setAttribute("d", d + " L" + x(t1).toFixed(1) + " " + (H - P) + " L" + x(t0).toFixed(1) + " " + (H - P) + " Z");
    area.setAttribute("fill", "url(#fill)");
    svg.appendChild(area);
    var line = document.createElementNS(NS, "path");
    line.setAttribute("d", d); line.setAttribute("fill", "none"); line.setAttribute("stroke", color);
    line.setAttribute("stroke-width", "2"); line.setAttribute("vector-effect", "non-scaling-stroke");
    line.setAttribute("stroke-linejoin", "round");
    svg.appendChild(line);
    box.appendChild(svg);
  }

  // ------------------------------------------------------------ live state
  function renderLive(p) {
    var L = p.live || {};
    state.live = p;
    var alive = p.engine_age_s !== null && p.engine_age_s < 30;
    $("dot").className = "dot " + (alive ? "ok" : "bad");
    if (L.equity === undefined) { $("equity").textContent = "—"; note($("positions"), "المحرك ما كتب بياناته للحين"); return; }
    $("equity").textContent = money(L.equity);
    var ch = L.equity - L.start_equity;
    var c = $("chg"); c.textContent = money(ch, true) + " (" + pct(ch / L.start_equity) + ")"; c.className = "num " + cls(ch);
    $("feesline").textContent = "رسوم " + money(L.fees) + " · تمويل " + money(L.funding, true);
    $("ddline").textContent = "حد الخسارة اليومية " + (100 * L.daily_limit).toFixed(0) + "%";
    state.nextT = L.next_decision_t || 0;

    // safety chips
    var chips = clear($("safety"));
    function chip(kind, text) { add(chips, el("span", "chip " + kind, text)); }
    chip(alive ? "ok" : "bad", alive ? "المحرك شغّال" : "المحرك متوقف " + ago(p.engine_age_s));
    chip(L.connected ? "ok" : "bad", L.connected ? "متصل بالسوق" : "مقطوع عن السوق");
    chip(p.recorder_age_s !== null && p.recorder_age_s < 90 ? "ok" : "warn",
         p.recorder_age_s !== null && p.recorder_age_s < 90 ? "مسجّل البيانات شغّال" : "مسجّل البيانات: " + ago(p.recorder_age_s));
    chip(L.kill ? "bad" : "ok", L.kill ? "وقف الخسارة: " + L.kill : "وقف الخسارة: مطفي");
    chip(L.safe_mode ? "bad" : "ok", L.safe_mode ? "الوضع الآمن شغّال" : "الوضع الآمن: مطفي");
    chip(p.halt ? "bad" : "ok", p.halt ? "الحارس أوقف: " + (p.halt.reason || p.halt.kind) : "الحارس الخارجي: كل شي تمام");

    // positions
    var pos = clear($("positions"));
    $("exposure").textContent = L.positions && L.positions.length
      ? "إجمالي " + money(L.gross) + " · صافي " + money(L.net, true) : "";
    if (!L.positions || !L.positions.length) note(pos, "ما فيه مراكز مفتوحة. المحرك ينتظر ترند واضح.");
    (L.positions || []).forEach(function (q) {
      var s = q.qty > 0 ? SIDE.buy : SIDE.sell;
      var it = el("div", "item");
      add(it, add(el("div", "title"), el("span", "", q.symbol), el("span", "tag " + s[1], s[0])),
          add(el("div", "val"), num(money(q.upnl, true), cls(q.upnl))),
          add(el("div", "meta"), num(Math.abs(q.qty).toString()), el("span", "", " بسعر "), num(px(q.avg)),
              el("span", "", " · الحين "), num(px(q.mark)), el("span", "", " · قيمة "), num(money(Math.abs(q.notional)))));
      pos.appendChild(it);
    });

    // working orders
    var oc = $("orders-card"), ol = clear($("orders"));
    oc.className = "card" + (L.orders && L.orders.length ? "" : " hidden");
    (L.orders || []).forEach(function (o) {
      var s = SIDE[o.side] || [o.side, ""];
      add(ol, add(el("div", "item"),
        add(el("div", "title"), el("span", "", o.symbol), el("span", "tag " + s[1], s[0]), el("span", "tag", STATUS[o.status] || o.status)),
        add(el("div", "val"), num(o.px ? px(o.px) : "سوق")),
        add(el("div", "meta"), el("span", "", "الكمية "), num(String(o.qty)), el("span", "", " · تنفّذ "), num(String(o.filled)))));
    });

    // markets
    var mk = clear($("markets"));
    var held = {};
    (L.positions || []).forEach(function (q) { held[q.symbol] = 1; });
    (L.markets || []).slice().sort(function (a, b) { return (held[b.symbol] || 0) - (held[a.symbol] || 0) || a.symbol.localeCompare(b.symbol); })
      .forEach(function (m) {
        var v = VIEW[m.view] || ["—", ""];
        var it = el("div", "item");
        add(it, add(el("div", "title"), el("span", "", m.symbol), el("span", "tag " + v[1], v[0]),
                    m.regime ? el("span", "tag reg", REGIME[m.regime] || m.regime) : null),
            add(el("div", "val"), num(px(m.mid))),
            add(el("div", "meta"),
                m.spread_bps !== null && m.spread_bps !== undefined ? el("span", "", "سبريد ") : null,
                m.spread_bps !== null && m.spread_bps !== undefined ? num(m.spread_bps.toFixed(2) + "bps") : null,
                m.confidence ? el("span", "", " · ثقة " + Math.round(100 * m.confidence) + "%") : null,
                m.budget ? el("span", "", " · ميزانية ") : null, m.budget ? num(money(m.budget)) : null,
                m.reason ? el("div", "", m.reason) : null));
        mk.appendChild(it);
      });
    $("foot").textContent = "آخر تحديث " + ago(p.live_age_s) + " · يتحدث كل 3 ثواني · للعرض فقط، ما تقدر تغيّر شي من هنا";
  }

  // ------------------------------------------------------------ history
  function renderHist(h) {
    state.hist = h;
    var L = (state.live && state.live.live) || {};
    chart(h.equity, L.start_equity || (h.equity[0] && h.equity[0][1]) || 0);
    var day0 = Date.now() - Date.now() % 86400000, first = null;
    for (var i = 0; i < h.equity.length; i++) if (h.equity[i][0] >= day0) { first = h.equity[i][1]; break; }
    var t = $("today");
    if (first !== null && L.equity !== undefined) { var dch = L.equity - first; t.textContent = money(dch, true); t.className = "num " + cls(dch); }
    else { t.textContent = "—"; t.className = "num"; }

    var tr = clear($("trades"));
    $("tcount").textContent = h.trades.length ? h.trades.length + " صفقة" : "";
    if (!h.trades.length) note(tr, "ما صارت صفقات للحين. أول ما يدخل المحرك صفقة تطلع هنا وعلى تلقرام.");
    h.trades.forEach(function (x) {
      var s = SIDE[x.side] || [x.side, ""];
      add(tr, add(el("div", "item"),
        add(el("div", "title"), el("span", "", x.symbol), el("span", "tag " + s[1], s[0])),
        add(el("div", "val"), num(money(x.qty * x.px))),
        add(el("div", "meta"), el("span", "", when(x.t) + " · "), num(String(x.qty)), el("span", "", " بسعر "), num(px(x.px)),
            el("span", "", " · انزلاق "), num((x.slip_bps > 0 ? "+" : "") + x.slip_bps.toFixed(1) + "bps"),
            el("span", "", " · رسوم "), num(x.fees_bps.toFixed(1) + "bps"))));
    });

    var dc = clear($("decisions"));
    if (!h.decisions.length) note(dc, "ما تغيّر أي قرار للحين.");
    h.decisions.forEach(function (x) {
      var v = VIEW[x.view] || [x.view, ""];
      add(dc, add(el("div", "item"),
        add(el("div", "title"), el("span", "", x.symbol), el("span", "", "←"), el("span", "tag " + v[1], v[0]),
            x.regime ? el("span", "tag reg", REGIME[x.regime] || x.regime) : null),
        add(el("div", "val muted small"), el("span", "", when(x.t))),
        x.reason ? el("div", "meta", x.reason) : null));
    });
  }

  function tickClock() {
    if (!state.nextT) return;
    var s = Math.max(0, Math.round((state.nextT - Date.now()) / 1000));
    var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
    $("next").textContent = "القرار الجاي بعد " + h + ":" + String(m).padStart(2, "0") + ":" + String(sec).padStart(2, "0");
  }

  function pollLive() { get("/api/live").then(renderLive).catch(function () {}); }
  function pollHist() { get("/api/history").then(renderHist).catch(function () {}); }
  pollLive(); setTimeout(pollHist, 300);
  setInterval(pollLive, 3000);
  setInterval(pollHist, 30000);
  setInterval(tickClock, 1000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { pollLive(); pollHist(); } });
})();
