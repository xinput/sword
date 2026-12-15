// S.W.O.R.D. progressive enhancement; every page works without it.
(function () {
  "use strict";

  document.addEventListener("submit", function (e) {
    var m = e.target.dataset && e.target.dataset.confirm;
    if (m && !confirm(m)) e.preventDefault();
  });

  // navigator.clipboard exists only in secure contexts (https, localhost). On plain http the button selects the
  // text of its data-select field instead, for the user to copy.
  if (!navigator.clipboard) {
    document.querySelectorAll("[data-copy][data-select]").forEach(function (b) { b.textContent = "Select"; });
  }
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-copy]");
    if (!b) return;
    if (navigator.clipboard) {
      navigator.clipboard.writeText(b.dataset.copy).then(function () { b.textContent = "Copied"; });
      return;
    }
    var field = b.dataset.select && document.getElementById(b.dataset.select);
    if (field) { field.focus(); field.select(); }
  });

  // close open menus on outside click or Escape
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.menu[open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll("details.menu[open]").forEach(function (d) {
      d.removeAttribute("open");
      var s = d.querySelector("summary");
      if (s) s.focus();
    });
  });

  // debloat: filter chips, search and the unsaved-changes counter; filtered rows stay in the form
  function debloat(form) {
    var rows = Array.prototype.slice.call(form.querySelectorAll("tbody tr[data-group]"));
    var chips = document.querySelectorAll(".chip[data-filter]");
    var search = document.getElementById("pkg-search");
    var unsaved = document.getElementById("unsaved");
    var savebar = document.getElementById("savebar");
    var filter = "all";

    function apply() {
      var q = search ? search.value.trim().toLowerCase() : "";
      rows.forEach(function (tr) {
        var show = (filter === "all" || tr.dataset.group === filter) && (!q || tr.dataset.search.indexOf(q) !== -1);
        tr.hidden = !show;
      });
    }

    function count() {
      var n = 0;
      rows.forEach(function (tr) {
        var seg = tr.querySelector("fieldset.seg");
        if (!seg) return;
        var checked = seg.querySelector("input:checked");
        var changed = checked && checked.value !== seg.dataset.initial;
        tr.classList.toggle("changed", !!changed);
        if (changed) n++;
      });
      unsaved.textContent = n + " unsaved change" + (n === 1 ? "" : "s");
      // without script the bar always shows; with it, only once something changed
      if (savebar) savebar.hidden = n === 0;
    }

    chips.forEach(function (chip) {
      chip.addEventListener("click", function () {
        filter = chip.dataset.filter;
        chips.forEach(function (c) { c.setAttribute("aria-pressed", c === chip ? "true" : "false"); });
        apply();
      });
    });
    if (search) search.addEventListener("input", apply);
    form.addEventListener("change", count);
    form.addEventListener("reset", function () { setTimeout(count, 0); });
    count();
  }
  var form = document.getElementById("debloat");
  if (form) debloat(form);

  // settings: filter the list of available settings
  var settingSearch = document.getElementById("setting-search");
  if (settingSearch) {
    var settingRows = document.querySelectorAll("#setting-list tbody tr");
    settingSearch.addEventListener("input", function () {
      var q = settingSearch.value.trim().toLowerCase();
      settingRows.forEach(function (tr) { tr.hidden = !!q && tr.dataset.search.indexOf(q) === -1; });
    });
  }

  // run page: live output over SSE, reload when the run ends
  var live = document.getElementById("live");
  if (live && live.dataset.events && "EventSource" in window) {
    var es = new EventSource(live.dataset.events);
    var healthy = false;
    es.onmessage = function (e) {
      if (!healthy) { healthy = true; retries(0); }
      var ev = JSON.parse(e.data), line = document.createElement("div");
      line.className = "lvl-" + ev.level;
      line.textContent = ev.ts.slice(11, 19) + " " + ev.message;
      live.appendChild(line);
      live.scrollTop = live.scrollHeight;
    };
    // consecutive stream failures of this page, kept across reloads so a stream that keeps failing backs off
    var RETRY_KEY = "sword-events-retry:" + location.pathname;
    function retries(n) {
      try {
        if (n === undefined) return parseInt(sessionStorage.getItem(RETRY_KEY) || "0", 10) || 0;
        if (n) sessionStorage.setItem(RETRY_KEY, String(n)); else sessionStorage.removeItem(RETRY_KEY);
      } catch (err) { /* storage blocked: no backoff memory, the delay below still applies */ }
      return n || 0;
    }
    es.addEventListener("end", function () { es.close(); retries(0); location.reload(); });
    var failed = false;
    es.onerror = function () {
      es.close();
      if (failed) return;
      failed = true;
      var n = retries();
      retries(n + 1);
      // a server restart or a network blip ends the stream: once the server answers again, reload so it
      // re-renders the run (its status and log) and opens a fresh stream; a dead login session shows the
      // login page the same way. The probe is a GET: the run page has no HEAD route.
      function probe(delay) {
        setTimeout(function () {
          fetch(location.href, { method: "GET", redirect: "manual", cache: "no-store" }).then(function (r) {
            if (r.status === 401 || r.type === "opaqueredirect" || r.ok) location.reload();
            else probe(Math.min(delay * 2, 30000));
          }).catch(function () { probe(Math.min(delay * 2, 30000)); });
        }, delay);
      }
      probe(Math.min(1000 * Math.pow(2, n), 30000));
    };
  }

  // header tab bars: keep the current tab in view instead of resetting to the first one
  document.querySelectorAll("nav.tabs").forEach(function (nav) {
    var a = nav.querySelector("a[aria-current='page']");
    if (!a) return;
    var n = nav.getBoundingClientRect(), r = a.getBoundingClientRect();
    nav.scrollLeft += r.left - n.left - (n.width - r.width) / 2;
  });

  // a filter form applies a choice made with a pointer at once; a keyboard user moving through the options
  // with the arrow keys gets no page change per key (WCAG 3.2.2) and uses the Filter button
  document.querySelectorAll("form[data-autosubmit]").forEach(function (form) {
    var byPointer = null;
    form.addEventListener("pointerdown", function (e) { byPointer = e.target.closest("select, input"); });
    form.addEventListener("keydown", function () { byPointer = null; });
    form.addEventListener("change", function (e) {
      if (!byPointer || byPointer !== e.target) return;
      byPointer = null;
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    });
  });

  // pull to reload: from the top of the page, pull down past THRESHOLD and release
  var THRESHOLD = 80;
  var startY = null, pulled = 0, ptr = null;
  function scrolledInside(el) {
    for (; el && el !== document.body; el = el.parentElement) if (el.scrollTop > 0) return true;
    return false;
  }
  function indicator() {
    if (!ptr) {
      ptr = document.createElement("div");
      ptr.className = "ptr";
      ptr.setAttribute("aria-hidden", "true");
      document.body.appendChild(ptr);
    }
    return ptr;
  }
  // a pinch-zoomed page pans with the same gesture: no pull to reload then
  function zoomed() {
    var vv = window.visualViewport;
    return !!vv && (vv.scale > 1.01 || vv.offsetTop > 0);
  }
  function cancel() {
    startY = null;
    pulled = 0;
    if (ptr) ptr.style.transform = "";
  }
  document.addEventListener("touchstart", function (e) {
    if (e.touches.length !== 1) { cancel(); return; }  // a second finger: a pinch, not a pull
    startY = window.scrollY <= 0 && !zoomed() && !scrolledInside(e.target) ? e.touches[0].clientY : null;
    pulled = 0;
  }, { passive: true });
  document.addEventListener("touchmove", function (e) {
    if (startY === null) return;
    if (e.touches.length !== 1 || zoomed()) { cancel(); return; }
    pulled = Math.max(0, e.touches[0].clientY - startY);
    if (!pulled) return;
    var p = indicator(), ready = pulled >= THRESHOLD;
    p.textContent = ready ? "Release to reload" : "Pull to reload";
    p.classList.toggle("ready", ready);
    p.style.transform = "translate(-50%, " + (Math.min(pulled, THRESHOLD * 1.5) - 80) + "px)";
  }, { passive: true });
  document.addEventListener("touchend", function () {
    if (startY === null) return;
    startY = null;
    if (pulled >= THRESHOLD) {
      indicator().textContent = "Reloading…";
      location.reload();
    } else if (ptr) {
      ptr.style.transform = "";
    }
  });

  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () {});
    });
  }
})();
