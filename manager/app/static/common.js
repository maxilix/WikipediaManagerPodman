// Shared by every page: banner (navigation, library link, language, theme),
// translations, formatting, API calls and the error banner.
//
// The language and theme are per-browser preferences (localStorage); the server knows
// nothing about them. Server settings live on the Settings page.

import { MESSAGES } from "./i18n.js";

const LANGUAGES = Object.keys(MESSAGES);

// --- Preferences ---------------------------------------------------------------

function readPref(key) {
  try { return localStorage.getItem(key); } catch (e) { return null; }
}

function writePref(key, value) {
  try { localStorage.setItem(key, value); } catch (e) { /* storage disabled */ }
}

// Saved choice, else the browser's language (fr-CA → fr), else English.
function initialLanguage() {
  const saved = readPref("lang");
  if (LANGUAGES.includes(saved)) return saved;
  for (const tag of navigator.languages || [navigator.language || ""]) {
    const base = tag.toLowerCase().split("-")[0];
    if (LANGUAGES.includes(base)) return base;
  }
  return "en";
}

export let lang = initialLanguage();

// --- Translation ------------------------------------------------------------------

export function t(key, params) {
  let text = MESSAGES[lang][key];
  if (text === undefined) text = MESSAGES.en[key];
  if (text === undefined) return key;
  return text.replace(/\{(\w+)\}/g, (all, name) =>
    params && params[name] != null ? String(params[name]) : "");
}

function applyStaticTexts() {
  document.documentElement.lang = lang;
  for (const el of document.querySelectorAll("[data-i18n]")) el.textContent = t(el.dataset.i18n);
  const titleKey = document.body.dataset.titleKey;
  document.title = titleKey ? `${t(titleKey)} · ${t("title")}` : t("title");
  const picker = document.getElementById("ui-lang");
  picker.value = lang;
  picker.title = picker.ariaLabel = t("ui_language");
  updateThemeButton();
}

// --- Theme: follows the system until the user flips the switch ---------------------

function currentTheme() { return document.documentElement.dataset.theme; }

function updateThemeButton() {
  const button = document.getElementById("theme-toggle");
  const dark = currentTheme() === "dark";
  button.textContent = dark ? "☀" : "☾";
  button.title = button.ariaLabel = t(dark ? "theme_to_light" : "theme_to_dark");
}

// --- Formatting -------------------------------------------------------------------

export function esc(text) {
  const div = document.createElement("div");
  div.textContent = text == null ? "" : String(text);
  return div.innerHTML;
}

function number(n, digits = 0) {
  return new Intl.NumberFormat(lang, {
    minimumFractionDigits: digits, maximumFractionDigits: digits }).format(n);
}

export function bytes(n) {
  if (n == null) return "";
  const units = MESSAGES[lang].size_units;
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return `${number(n, n < 10 && i > 0 ? 1 : 0)} ${units[i]}`;
}

export function duration(s) {
  if (s == null) return "";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h} h ${m} min` : m ? `${m} min` : `${s} s`;
}

export function dateTime(epoch) {
  return new Date(epoch * 1000).toLocaleString(lang);
}

export function timeOfDay(epoch) {
  return new Date(epoch * 1000).toLocaleTimeString(lang, { hour: "2-digit", minute: "2-digit" });
}

// --- API ----------------------------------------------------------------------------

class ApiError extends Error {
  constructor(data, fallback) {
    super(data.error || fallback);
    this.code = data.code;
    this.params = data.params || {};
  }
}

export async function getJson(url) {
  const response = await fetch(url);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(data, response.statusText);
  return data;
}

export async function post(url, body) {
  const response = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(data, response.statusText);
  return data;
}

// --- Errors: translated from code + params, English text as fallback ---------------

function settingBound(key, value) {
  if (key === "download_limit") return `${number(value / 1e6, 1)} ${t("unit_speed")}`;
  return `${value} ${t(key.endsWith("_hours") ? "unit_hours" : "unit_minutes")}`;
}

function errorText(error) {
  if (!error) return "";
  if (!error.code || MESSAGES.en[`err_${error.code}`] === undefined) return error.message;
  const raw = error.params || {};
  const p = { ...raw };
  if (error.code === "disk_space") {
    for (const k of ["needed", "available", "free", "reserved", "to_free"]) p[k] = bytes(raw[k]);
    p.reserved = raw.reserved ? t("err_disk_space_reserved", p) : "";
  } else if (error.code === "wrong_status") {
    p.status = t(`status_${raw.status}`);
  } else if (error.code === "invalid_setting" && raw.min != null) {
    p.setting = t(`setting_${raw.key}`);
    p.min = settingBound(raw.key, raw.min);
    p.max = settingBound(raw.key, raw.max);
    p.zero = raw.zero_allowed ? t("err_invalid_setting_zero") : "";
  }
  return t(`err_${error.code}`, p);
}

let shownError = null;  // kept so that a language switch translates it again

export function showError(error) {
  shownError = error;
  const box = document.getElementById("message");
  box.textContent = errorText(error);
  box.classList.toggle("hidden", !error);
}

export function unreachableError() {
  return { code: "unreachable", params: {}, message: MESSAGES.en.err_unreachable };
}

// --- Page set-up --------------------------------------------------------------------

// onLanguageChange: called after a language switch, to redraw the dynamic parts.
export function initPage({ onLanguageChange = () => {} } = {}) {
  const page = document.body.dataset.page;
  for (const link of document.querySelectorAll("header nav a[data-nav]")) {
    link.classList.toggle("active", link.dataset.nav === page);
  }

  applyStaticTexts();

  document.getElementById("ui-lang").addEventListener("change", event => {
    lang = event.target.value;
    writePref("lang", lang);
    applyStaticTexts();
    if (shownError) showError(shownError);
    onLanguageChange();
  });

  document.getElementById("theme-toggle").addEventListener("click", () => {
    const theme = currentTheme() === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = theme;
    writePref("theme", theme);
    updateThemeButton();
  });

  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", event => {
    if (readPref("theme")) return;  // the user's choice wins over the system
    document.documentElement.dataset.theme = event.matches ? "dark" : "light";
    updateThemeButton();
  });

  getJson("api/info")
    .then(info => { document.getElementById("kiwix-link").href = info.kiwix_url; })
    .catch(() => { /* the link stays inert; the page shows its own error */ });
}
