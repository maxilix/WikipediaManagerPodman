// Editions page: tracked rows, untracked files, the Add form and the delete dialog.

import {
  bytes, dateTime, duration, esc, getJson, initPage, lang, post, showError, t, timeOfDay,
  unreachableError,
} from "./common.js";

const ACTION_CLASSES = { update: "primary", adopt: "primary", delete: "danger" };
const REFRESH_MS = 2000;

let state = null;  // last /api/state answer

// --- Table ----------------------------------------------------------------------------

function progressCell(row) {
  const p = row.progress;
  if (!p || !p.total) {
    return row.status === "installing" ? `<span class="small">${esc(t("installing_progress"))}</span>` : "";
  }
  const pct = Math.floor((100 * p.done) / p.total);
  let details = `${pct} %`;
  if (row.status === "downloading") {
    details += ` · ${bytes(p.speed)}/s`;
    if (p.eta != null) details += ` · ${t("time_left", { time: duration(p.eta) })}`;
  }
  return `<div class="bar"><div style="width:${pct}%"></div></div><span class="small">${esc(details)}</span>`;
}

function buttons(actions, data) {
  const attributes = Object.entries(data).map(([k, v]) => `data-${k}="${esc(v)}"`).join(" ");
  return actions.map(a =>
    `<button ${attributes} data-action="${a}" class="${ACTION_CLASSES[a] || ""}">${esc(t(`action_${a}`))}</button>`
  ).join(" ");
}

function rowHtml(row) {
  let status = `<span class="status s-${esc(row.status)}">${esc(t(`status_${row.status}`))}</span>`;
  if (row.update_to) status += `<div class="small">${esc(t("version_available", { version: row.update_to }))}</div>`;
  if (row.error) status += `<div class="error-text">${esc(row.error)}</div>`;
  if (row.retry_at) status += `<div class="small">${esc(t("next_retry", { time: timeOfDay(row.retry_at) }))}</div>`;
  return `<tr>
    <td>${esc(row.edition)}</td>
    <td class="file">${esc(row.filename)}</td>
    <td>${esc(row.version)}</td>
    <td>${bytes(row.size)}</td>
    <td>${status}</td>
    <td>${progressCell(row)}</td>
    <td class="actions">${buttons(row.actions, { kind: "row", id: row.id })}</td></tr>`;
}

function untrackedHtml(item) {
  const where = item.location === "incoming" ? "untracked_partial" : "untracked_zim";
  return `<tr>
    <td>${esc(item.edition || "—")}</td>
    <td class="file">${esc(item.filename)}</td>
    <td>${esc(item.version || "")}</td>
    <td>${bytes(item.size)}</td>
    <td><span class="status s-untracked">${esc(t("status_untracked"))}</span>
        <div class="small">${esc(t(where))}</div>
        ${item.readable ? "" : `<div class="error-text">${esc(t("untracked_unreadable"))}</div>
        <code class="command">${esc(item.fix_command)}</code>`}</td>
    <td></td>
    <td class="actions">${buttons(item.actions, { kind: "untracked", location: item.location, file: item.filename })}</td></tr>`;
}

function renderState() {
  if (!state) return;
  const body = document.getElementById("rows");
  const html = state.rows.map(rowHtml).concat(state.untracked.map(untrackedHtml));
  body.innerHTML = html.length ? html.join("")
    : `<tr><td colspan="7" class="small">${esc(t("empty"))}</td></tr>`;

  const warning = document.getElementById("upstream-warning");
  const up = state.upstream;
  if (up.error) {
    const when = up.fetched_at ? dateTime(up.fetched_at) : t("never");
    warning.textContent = t("upstream_down", { when, error: up.error });
  }
  warning.classList.toggle("hidden", !up.error);
  document.getElementById("footer").textContent =
    t("footer_disk", { size: bytes(state.disk_free) }) +
    (up.fetched_at ? ` · ${t("footer_upstream", { when: dateTime(up.fetched_at) })}` : "");
}

let unreachable = false;

async function refresh() {
  try {
    state = await getJson("api/state");
    if (unreachable) { unreachable = false; showError(null); }
    renderState();
  } catch (e) {
    document.getElementById("upstream-warning").classList.add("hidden");
    unreachable = true;
    showError(unreachableError());
  }
}

async function run(button, url, body) {
  button.disabled = true;
  try {
    await post(url, body);
    showError(null);
  } catch (e) {
    showError(e);
  }
  refresh();
}

document.getElementById("rows").addEventListener("click", event => {
  const button = event.target.closest("button[data-action]");
  if (!button || !state) return;
  const { kind, action, id, location, file } = button.dataset;
  if (kind === "row") {
    const row = state.rows.find(r => String(r.id) === id);
    if (action === "delete") { if (row) askDelete({ kind, row }); return; }
    run(button, `api/rows/${id}/${action}`);
  } else {
    const item = state.untracked.find(i => i.location === location && i.filename === file);
    if (action === "delete") { if (item) askDelete({ kind, item }); return; }
    run(button, "api/untracked/adopt", { location, filename: file });
  }
});

// --- Delete: explicit confirmation in a dialog ----------------------------------------

const deleteDialog = document.getElementById("delete-dialog");
let toDelete = null;  // {kind: "row", row} or {kind: "untracked", item}

function explanation(target) {
  if (target.kind === "untracked") {
    const item = target.item;
    const size = item.size ? ` (${bytes(item.size)})` : "";
    return t(item.location === "incoming" ? "del_untracked_partial" : "del_untracked_zim", { size });
  }
  const row = target.row;
  const size = row.size ? ` (${bytes(row.size)})` : "";
  if (row.status === "ready_to_delete") return t("del_old", { size });
  if (row.status === "served" || row.status === "update_available") {
    const fallback = state.rows.some(
      r => r.id !== row.id && r.edition === row.edition && r.status === "ready_to_delete");
    return `${t("del_served", { size })} ${t(fallback ? "del_served_fallback" : "del_served_gone")}`;
  }
  return t("del_partial", { size });
}

function fillDeleteDialog() {
  const filename = toDelete.kind === "row" ? toDelete.row.filename : toDelete.item.filename;
  document.getElementById("delete-file").textContent = filename;
  document.getElementById("delete-explanation").textContent = explanation(toDelete);
}

function askDelete(target) {
  toDelete = target;
  fillDeleteDialog();
  deleteDialog.showModal();
}

document.getElementById("delete-keep").addEventListener("click", () => deleteDialog.close());

document.getElementById("delete-confirm").addEventListener("click", async () => {
  deleteDialog.close();
  const target = toDelete;
  toDelete = null;
  try {
    if (target.kind === "row") {
      await post(`api/rows/${target.row.id}/delete`, { confirm: target.row.filename });
    } else {
      const { location, filename } = target.item;
      await post("api/untracked/delete", { location, filename, confirm: filename });
    }
    showError(null);
  } catch (e) {
    showError(e);
  }
  refresh();
});

// --- Add form: language → selection → flavour, from the upstream list -----------------

let editions = [];

function fillSelect(select, values, preferred) {
  const previous = select.value;
  select.innerHTML = values.map(v => `<option value="${esc(v)}">${esc(v || t("none"))}</option>`).join("");
  const choice = [previous, ...preferred].find(v => values.includes(v));
  if (choice !== undefined) select.value = choice;
}

function unique(list) { return [...new Set(list)]; }

// changed: null (first fill), "lang", "selection", "flavour" or "relabel" (UI language).
function updateForm(changed) {
  const info = document.getElementById("add-info");
  const button = document.getElementById("add-button");
  button.disabled = !editions.length;
  if (!editions.length) { info.textContent = t("editions_unavailable"); return; }
  const langSelect = document.getElementById("lang");
  const selection = document.getElementById("selection");
  const flavour = document.getElementById("flavour");
  if (!changed) {
    fillSelect(langSelect, unique(editions.map(e => e.lang)).sort(), [lang, "fr", "en"]);
  }
  if (!changed || changed === "lang") {
    const selections = unique(editions.filter(e => e.lang === langSelect.value).map(e => e.selection)).sort();
    fillSelect(selection, selections, ["all"]);
  }
  if (!changed || changed === "lang" || changed === "selection" || changed === "relabel") {
    const flavours = editions.filter(e => e.lang === langSelect.value && e.selection === selection.value)
                             .map(e => e.flavour);
    fillSelect(flavour, flavours, ["maxi", "nopic", "mini"]);
  }
  const chosen = editions.find(e => e.lang === langSelect.value && e.selection === selection.value
                                   && e.flavour === flavour.value);
  info.textContent = !chosen ? ""
    : chosen.size ? t("latest_size", { version: chosen.version, size: bytes(chosen.size) })
    : t("latest", { version: chosen.version });
}

for (const id of ["lang", "selection", "flavour"]) {
  document.getElementById(id).addEventListener("change", () => updateForm(id));
}

document.getElementById("add-form").addEventListener("submit", async event => {
  event.preventDefault();
  const button = document.getElementById("add-button");
  button.disabled = true;
  try {
    await post("api/rows", {
      project: "wikipedia",
      lang: document.getElementById("lang").value,
      selection: document.getElementById("selection").value,
      flavour: document.getElementById("flavour").value,
    });
    showError(null);
  } catch (e) {
    showError(e);
  }
  button.disabled = false;
  refresh();
});

// The listing is fetched in the background by the server: until it is there (first
// start without network), try again every 10 s.
async function loadEditions() {
  try {
    editions = (await getJson("api/editions?project=wikipedia")).editions;
  } catch (e) {
    editions = [];
  }
  updateForm(null);
  if (!editions.length) setTimeout(loadEditions, 10000);
}

// --- Start ------------------------------------------------------------------------------

initPage({
  onLanguageChange() {
    renderState();
    updateForm("relabel");
    if (deleteDialog.open && toDelete) fillDeleteDialog();
  },
});
loadEditions();
refresh();
setInterval(refresh, REFRESH_MS);
