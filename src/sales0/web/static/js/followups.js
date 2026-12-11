/* SMA-203: the follow-up section of the company page (pipeline/_followups.html).
 * Everything works as plain forms without this file; it adds the prototype's behaviour:
 *  - the New follow-up form closes on Cancel; "Today · change" reveals the date; "Other" shows its text box;
 *  - picking a person fills that person's last medium (unless a medium was picked by hand);
 *  - Save stays off while a part is incomplete, with a line saying what is missing;
 *  - the Next follow-up box and "Pick date" show when chosen; the reviewer list leaves out the person it is for;
 *  - one row panel open at a time; Everyone / Mine filter; History filters and "Show all".
 * All handlers are delegated, so the section can be swapped by htmx at any time. */
(function () {
  "use strict";

  function q(root, sel) { return root ? root.querySelector(sel) : null; }
  function qa(root, sel) { return root ? Array.prototype.slice.call(root.querySelectorAll(sel)) : []; }
  function section() { return document.getElementById("follow-ups"); }
  function checked(form, name) { return qa(form, 'input[name="' + name + '"]:checked').map(function (i) { return i.value; }); }

  function missing(form) {
    var kind = form.getAttribute("data-fs-form");
    var note = q(form, "[data-note]");
    var noteText = note ? note.value.trim() : "";
    var nextOn = q(form, "[data-fs-next]");
    var planNext = nextOn && nextOn.checked;
    if (kind === "review") return noteText ? "" : "Add your review notes.";
    var problems = [];
    var parts = [];
    var logging = kind === "done" || noteText;
    if (logging) {
      var person = q(form, "[data-person]");
      if (!noteText) problems.push("Write what happened.");
      else if (person && !person.value) problems.push("Pick the person you are logging this for.");
      else if (kind === "new" && q(form, "[data-fs-date]") && !q(form, "[data-fs-date]").value) problems.push("Pick the date it happened.");
      else if (!checked(form, "mediums").length) problems.push("Pick a medium for the log.");
      else parts.push(kind === "done" ? "mark it done" : "the log");
    }
    if (planNext) {
      var text = q(form, "[data-next-text]");
      var pick = q(form, "[data-fs-pick]");
      var date = pick && pick.checked ? q(form, "[data-fs-pick-date]") : q(form, "[data-next-date]");
      if (!text || !text.value.trim()) problems.push("Say what to do next.");
      else if (date && !date.value) problems.push("Pick a date.");
      else if (!checked(form, "for_member").length) problems.push("Pick who it is for.");
      else parts.push("the next follow-up");
    }
    if (problems.length) return problems[0];
    if (!parts.length) return kind === "new" ? "Fill in any one part, or both." : "";
    return { ok: "Saves " + parts.join(" + ") + "." };
  }

  function refresh(form) {
    if (!form) return;
    var save = q(form, "[data-fs-save]");
    var line = q(form, "[data-fs-summary]");
    var m = missing(form);
    var ok = typeof m === "object";
    if (save) save.disabled = !ok && m !== "";
    if (line) line.textContent = ok ? m.ok : m;
    qa(form, "[data-other]").forEach(function (box) {
      var other = q(form, 'input[data-medium="other"]');
      box.hidden = !(other && other.checked);
    });
    var nextOn = q(form, "[data-fs-next]");
    var nextBox = q(form, "[data-fs-next-box]");
    if (nextBox) nextBox.hidden = !(nextOn && nextOn.checked);
    var pick = q(form, "[data-fs-pick]");
    var pickDate = q(form, "[data-fs-pick-date]");
    if (pickDate) pickDate.hidden = !(pick && pick.checked);
    var forWho = checked(form, "for_member")[0];
    qa(form, "[data-reviewer]").forEach(function (chip) {
      var same = chip.getAttribute("data-reviewer") === forWho;
      chip.hidden = same;
      if (same) { var r = q(chip, "input"); if (r && r.checked) { r.checked = false; var none = q(form, 'input[name="reviewer"][value=""]'); if (none) none.checked = true; } }
    });
  }

  function setup(root) {
    if (!root) return;
    var date = q(root, "[data-fs-date]");
    var toggle = q(root, "[data-fs-date-toggle]");
    if (date && toggle) { date.hidden = true; toggle.hidden = false; }
    qa(root, "form[data-fs-form]").forEach(refresh);
    var more = qa(root, ".fs-log--more");
    var showAll = q(root, "[data-fs-show-all]");
    if (more.length && showAll) { more.forEach(function (el) { el.hidden = true; }); showAll.hidden = false; }
  }

  function applyHistoryFilters(root) {
    var person = q(root, '[data-fs-filter="person"]');
    var medium = q(root, '[data-fs-filter="medium"]');
    var showAll = q(root, "[data-fs-show-all]");
    var all = showAll ? showAll.getAttribute("data-all") === "1" : true;
    var shown = 0;
    var matched = 0;
    qa(root, ".fs-log").forEach(function (row) {
      var ok = (!person || !person.value || row.getAttribute("data-person") === person.value)
        && (!medium || !medium.value || (row.getAttribute("data-media") || "").split(",").indexOf(medium.value) > -1);
      if (ok) matched += 1;
      var visible = ok && (all || shown < 4);
      if (visible) shown += 1;
      row.hidden = !visible;
    });
    var empty = q(root, "[data-fs-history-empty]");
    if (empty) empty.hidden = matched > 0 || !qa(root, ".fs-log").length;
    if (showAll) { showAll.hidden = matched <= 4; showAll.textContent = all ? "Show fewer" : "Show all " + matched; }
  }

  document.addEventListener("input", function (evt) {
    var form = evt.target.closest && evt.target.closest("#follow-ups form[data-fs-form]");
    if (form) refresh(form);
  });

  document.addEventListener("change", function (evt) {
    var t = evt.target;
    var root = section();
    if (!root || !root.contains(t)) return;
    var form = t.closest("form[data-fs-form]");
    if (t.matches("[data-medium]") && form) form.setAttribute("data-media-touched", "1");
    if (t.matches("[data-person]") && form && !form.getAttribute("data-media-touched")) {
      var map = {};
      try { map = JSON.parse(root.getAttribute("data-per-person") || "{}"); } catch (e) { map = {}; }
      var media = map[t.value] || [];
      qa(form, "input[data-medium]").forEach(function (box) { box.checked = media.indexOf(box.value) > -1; });
      var filled = q(form, "[data-fs-filled]");
      if (filled) filled.hidden = true;
    }
    if (t.matches("[data-fs-filter]")) applyHistoryFilters(root);
    if (form) refresh(form);
  });

  document.addEventListener("click", function (evt) {
    var t = evt.target;
    var root = section();
    if (!root || !root.contains(t)) return;
    var el;
    if ((el = t.closest("[data-fs-date-toggle]"))) {
      var date = q(root, "[data-fs-date]");
      el.hidden = true;
      if (date) { date.hidden = false; date.focus(); }
    } else if ((el = t.closest("[data-fs-close]"))) {
      var details = el.closest("details");
      var form = el.closest("form");
      if (form) { form.reset(); form.removeAttribute("data-media-touched"); }
      if (details) details.open = false;
      setup(root);
    } else if ((el = t.closest("[data-fs-cancel]"))) {
      var panel = el.closest("details");
      if (panel) panel.open = false;
    } else if ((el = t.closest("[data-fs-mine]"))) {
      var mine = el.getAttribute("data-fs-mine") === "1";
      qa(root, "[data-fs-mine]").forEach(function (b) { b.setAttribute("aria-pressed", String(b === el)); });
      var visible = 0;
      qa(root, ".fs-task").forEach(function (row) {
        var show = !mine || row.getAttribute("data-mine") === "1";
        row.hidden = !show;
        if (show) visible += 1;
      });
      qa(root, ".fs-group").forEach(function (g) {
        var next = g.nextElementSibling;
        var any = false;
        while (next && next.classList.contains("fs-task")) { if (!next.hidden) any = true; next = next.nextElementSibling; }
        g.hidden = !any;
      });
      var empty = q(root, "[data-fs-mine-empty]");
      if (empty) empty.hidden = !(mine && visible === 0 && qa(root, ".fs-task").length);
    } else if ((el = t.closest("[data-fs-show-all]"))) {
      el.setAttribute("data-all", el.getAttribute("data-all") === "1" ? "0" : "1");
      applyHistoryFilters(root);
    }
  });

  // one row panel (Done / Review / ⋯ / Add review) open at a time; opening one closes the New follow-up form
  document.addEventListener("toggle", function (evt) {
    var d = evt.target;
    if (!(d instanceof HTMLDetailsElement) || !d.open) return;
    var root = section();
    if (!root || !root.contains(d)) return;
    qa(root, "details").forEach(function (other) { if (other !== d) other.open = false; });
    var focus = q(d, "textarea, input[type=text]");
    if (focus) focus.focus();
  }, true);

  document.addEventListener("DOMContentLoaded", function () { setup(section()); });
  document.addEventListener("htmx:load", function (evt) {
    var el = evt.detail && evt.detail.elt;
    if (el && (el.id === "follow-ups" || (el.querySelector && el.querySelector("#follow-ups")))) setup(section());
  });
})();
