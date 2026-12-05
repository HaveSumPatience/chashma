// Small touches: active nav link, numbers that count up, busy buttons on slow actions.
(function () {
  var path = location.pathname;
  document.querySelectorAll("header nav a").forEach(function (a) {
    var h = a.getAttribute("href");
    if (h !== "/" && path.indexOf(h) === 0) a.classList.add("on");
  });
  if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    document.querySelectorAll(".stat .n").forEach(function (el) {
      var node = el.firstChild;
      if (!node || node.nodeType !== 3) return;
      var m = node.textContent.match(/^(\s*₹?)([\d,]+(?:\.\d+)?)(.*)$/);
      if (!m || /^[:\d]/.test(m[3])) return;
      var target = parseFloat(m[2].replace(/,/g, "")), decimals = (m[2].split(".")[1] || "").length;
      if (!target) return;
      var start = null, dur = 900;
      function step(ts) {
        if (!start) start = ts;
        var p = Math.min(1, (ts - start) / dur), e = 1 - Math.pow(1 - p, 3);
        var v = (target * e).toLocaleString("en-IN", { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
        node.textContent = m[1] + v + m[3];
        if (p < 1) requestAnimationFrame(step);
      }
      requestAnimationFrame(step);
    });
  }
  // Any form whose button says data-busy, or any POST form, shows a spinner while the next page loads.
  document.querySelectorAll("form").forEach(function (f) {
    f.addEventListener("submit", function (ev) {
      if (ev.defaultPrevented) return;
      var b = ev.submitter || f.querySelector("button");
      if (!b || f.method.toLowerCase() !== "post") return;
      setTimeout(function () {
        b.classList.add("busy");
        if (b.dataset.busy) b.textContent = b.dataset.busy;
      }, 0);
    });
  });
})();
