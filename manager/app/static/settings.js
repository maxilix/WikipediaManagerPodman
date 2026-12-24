// Settings page: server settings (shared by every browser), saved through /api/settings.

import { dateTime, getJson, initPage, post, showError, t, unreachableError } from "./common.js";

let current = null;   // last /api/settings answer
let okKey = null;     // translation key of the confirmation shown next to a button

// The speed is stored in bytes/s and edited in MB/s.
const FIELDS = {
  download_limit: { toInput: v => v / 1e6, fromInput: v => Math.round(v * 1e6) },
  retry_minutes: { toInput: v => v, fromInput: v => v },
  upstream_check_hours: { toInput: v => v, fromInput: v => v },
};

function render() {
  if (!current) return;
  for (const [key, field] of Object.entries(FIELDS)) {
    document.getElementById(key).value = field.toInput(current.values[key]);
  }
  renderUpstream();
}

function renderUpstream() {
  if (!current) return;
  const up = current.upstream;
  let text = t("upstream_status", { when: up.fetched_at ? dateTime(up.fetched_at) : t("never") });
  if (up.error) text += ` · ${up.error}`;
  document.getElementById("upstream-status").textContent = text;
}

function showOk(key) {
  okKey = key;
  document.getElementById("saved").textContent = key ? t(key) : "";
}

async function load() {
  try {
    current = await getJson("api/settings");
    render();
  } catch (e) {
    showError(unreachableError());
  }
}

document.getElementById("settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  const values = {};
  for (const [key, field] of Object.entries(FIELDS)) {
    values[key] = field.fromInput(Number(document.getElementById(key).value));
  }
  const button = document.getElementById("save");
  button.disabled = true;
  showOk(null);
  try {
    current = await post("api/settings", values);
    render();
    showError(null);
    showOk("saved");
  } catch (e) {
    showError(e);
  }
  button.disabled = false;
});

// Any edit hides the "Saved." confirmation.
document.getElementById("settings-form").addEventListener("input", () => showOk(null));

document.getElementById("refresh-now").addEventListener("click", async event => {
  const button = event.currentTarget;
  button.disabled = true;
  document.getElementById("upstream-status").textContent = t("refreshing");
  try {
    current = { ...current, upstream: (await post("api/upstream/refresh")).upstream };
    showError(null);
  } catch (e) {
    showError(e);
  }
  renderUpstream();
  button.disabled = false;
});

initPage({
  onLanguageChange() {
    renderUpstream();
    showOk(okKey);
  },
});
load();
