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
  // Videos being checked: ask the server quietly, and reload only once a check finishes.
  var watch = (document.body.dataset.watch || "").split(",").filter(Boolean);
  if (watch.length) {
    var tick = function () {
      fetch("/status/videos?ids=" + watch.join(","), { cache: "no-store" }).then(function (r) { return r.json(); })
        .then(function (s) {
          var busy = watch.filter(function (id) { return s[id] === "queued" || s[id] === "checking"; });
          var changed = watch.some(function (id) { return document.querySelector('[data-status="' + id + '"]') && document.querySelector('[data-status="' + id + '"]').dataset.value !== s[id]; });
          if (busy.length < watch.length) { location.reload(); return; }
          if (changed) {
            watch.forEach(function (id) {
              document.querySelectorAll('[data-status="' + id + '"]').forEach(function (el) {
                el.dataset.value = s[id]; el.className = "pill " + s[id]; el.textContent = s[id] === "checking" ? "checking" : "in line";
              });
            });
          }
          setTimeout(tick, 2500);
        }).catch(function () { setTimeout(tick, 5000); });
    };
    setTimeout(tick, 2500);
  }
  // "Fill sample" buttons put demo values into a form (nothing is submitted).
  window.fillSample = function (form, data) {
    Object.keys(data).forEach(function (k) {
      var el = form.elements[k];
      if (!el) return;
      el.value = data[k];
      el.dispatchEvent(new Event("input"));
      el.animate && el.animate([{ background: "#fff2d6" }, { background: "#fff" }], { duration: 900 });
    });
  };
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
