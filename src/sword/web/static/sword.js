// S.W.O.R.D. progressive enhancement; every page works without it.
(function () {
  "use strict";

  document.addEventListener("submit", function (e) {
    var m = e.target.dataset && e.target.dataset.confirm;
    if (m && !confirm(m)) e.preventDefault();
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

  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () {});
    });
  }
})();
