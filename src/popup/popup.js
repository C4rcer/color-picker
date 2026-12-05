import { wireSupportLinks, maybeShowMilestone } from "../shared/support.js";

const Color = globalThis.PipetteColor;
const Palettes = globalThis.PipettePalettes;
const $ = (id) => document.getElementById(id);

// ?tab=<id> drives the popup from a normal tab (the E2E and the listing screenshots).
const params = new URLSearchParams(location.search);
const forcedTab = params.has("tab") ? Number(params.get("tab")) : null;

const DEFAULTS = {
  history: [],
  settings: { ...Color.DEFAULT_SETTINGS },
  contrast: { fg: null, bg: null },
  stats: { picks: 0 },
  palettes: [],
  lastPalette: null,
};
let state = structuredClone(DEFAULTS);
let selected = null; // the color in the big card: the latest pick, or a swatch the user clicked
let newest = null;
let toastTimer = 0;
let clearArmed = 0;
const copiedTimers = new WeakMap(); // format row -> the timer that takes its check mark away again

// The swatches show one of three lists.
let list = "history"; // "history", "page" (the colors this page's styles use) or "palettes"
let paletteId = null; // the palette on show
let page = null; // this page's colors once they were read: { colors, total, host, partial }, or { error }
let pageBusy = false;
let naming = null; // while the name form is open: { colors } that will go into the new palette

const show = (color, format) => Color.format(color, format, state.settings);
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

// --------------------------------------------------------------------- state

async function load() {
  const got = await browser.storage.local.get(DEFAULTS);
  const history = (Array.isArray(got.history) ? got.history : []).map(Color.normalizeHex).filter(Boolean);
  const settings = Color.cleanSettings(got.settings);
  const c = got.contrast || {};
  const contrast = { fg: Color.normalizeHex(c.fg), bg: Color.normalizeHex(c.bg) };
  const palettes = Palettes.clean(got.palettes);
  state = { history, settings, contrast, stats: { picks: (got.stats && got.stats.picks) || 0 }, palettes };
  if (!paletteId && typeof got.lastPalette === "string") paletteId = got.lastPalette;
  // A fresh pick takes over the big card; otherwise keep what the user was looking at.
  const fresh = (history[0] || null) !== newest;
  const known = !!selected && (history.includes(selected) || listed().includes(selected));
  if (fresh || !known) selected = history[0] || null;
  newest = history[0] || null;
  render();
}

function palette() {
  return state.palettes.find((p) => p.id === paletteId) || state.palettes[0] || null;
}

/** The colors the swatches show right now. */
function listed() {
  if (list === "page") return page && page.colors ? page.colors.slice(0, Palettes.MAX_COLORS).map((c) => c.hex) : [];
  if (list === "palettes") return palette() ? palette().colors : [];
  return state.history;
}

/** The two colors being compared: pinned by the user, or simply the last two picks. */
function pair() {
  const { fg, bg } = state.contrast;
  if (fg && bg) return { fg, bg, pinned: true };
  const h = state.history;
  return { fg: h[1] || null, bg: h[0] || null, pinned: false }; // text first, then what it sits on
}

// -------------------------------------------------------------------- render

function render() {
  const has = !!selected;
  $("current").hidden = !has;
  $("empty").hidden = has;
  if (has) {
    $("bigSwatch").style.background = selected;
    for (const row of document.querySelectorAll(".value")) {
      const text = show(selected, row.dataset.format);
      row.querySelector(".v").textContent = text;
      row.title = "Copy " + text; // in full: a long variable name can be cut short in the row
      row.classList.toggle("is-default", row.dataset.format === state.settings.format);
    }
  }
  for (const b of $("format").children) {
    const on = b.dataset.format === state.settings.format;
    b.setAttribute("aria-checked", String(on));
    b.tabIndex = on ? 0 : -1;
  }
  renderList();
  renderContrast();
}

/** "12 texts, 3 backgrounds": how the page uses one of its colors. */
function uses(c) {
  const parts = [];
  if (c.text) parts.push(plural(c.text, "text", "texts"));
  if (c.bg) parts.push(plural(c.bg, "background", "backgrounds"));
  if (c.border) parts.push(plural(c.border, "border", "borders"));
  if (c.shape) parts.push(plural(c.shape, "shape", "shapes"));
  return parts.join(", ");
}

/** What to say where the swatches would be, when there are none (or not yet). */
function listNote(colors) {
  if (list === "page") {
    if (pageBusy) return "Reading this page's colors...";
    if (!page) return "";
    if (page.error === "blocked") return "Firefox doesn't let add-ons read this page. Open a regular website and try again.";
    if (page.error) return "Pipette can't read the colors of this kind of document.";
    return colors.length ? "" : "This page's styles set no colors of their own.";
  }
  if (list === "palettes") {
    if (!state.palettes.length) return "No palettes yet. Under History or This page, \"Save to palette\" makes one.";
    return colors.length ? "" : "This palette is empty. \"Save to palette\" puts colors in it.";
  }
  return colors.length ? "" : "Colors you pick are kept here.";
}

function option(text, value) {
  const o = document.createElement("option");
  o.textContent = text;
  o.value = value;
  return o;
}

/**
 * Firefox makes a menu as wide as its longest choice. These two look like links with a small arrow after
 * them, so each is given the width of the text it shows; a long name still ends in an ellipsis (max-width).
 */
const ruler = document.createElement("span");
ruler.className = "mini-select";
ruler.style.cssText = "position: absolute; left: -9999px; top: 0; max-width: none; visibility: hidden; white-space: pre;";
function fit(sel) {
  if (!ruler.isConnected) document.body.append(ruler);
  const shown = sel.selectedOptions[0];
  ruler.textContent = shown ? shown.textContent : "";
  sel.style.width = Math.ceil(ruler.getBoundingClientRect().width) + 1 + "px";
}

function fillSaveTo(colors) {
  const wanted = list !== "palettes" && (!!selected || colors.length > 0);
  $("saveWrap").hidden = !wanted;
  if (!wanted) return;
  const sel = $("saveTo");
  sel.replaceChildren();
  const first = option("Save to palette", ""); // what the closed menu reads; not a choice in it
  first.hidden = true;
  first.selected = true;
  sel.append(first);
  const group = (label, key) => {
    const g = document.createElement("optgroup");
    g.label = label;
    g.append(option("a new palette...", key + ":new"));
    for (const p of state.palettes) g.append(option(p.name, key + ":" + p.id));
    sel.append(g);
  };
  if (selected) group(`Add ${show(selected, "hex")} to`, "one");
  if (colors.length > 1 || (colors.length === 1 && colors[0] !== selected)) {
    group(`Add ${colors.length === 1 ? "the color" : `all ${colors.length} colors`} listed here to`, "all");
  }
  fit(sel);
}

function fillPaletteSel() {
  const wanted = list === "palettes" && state.palettes.length > 0;
  $("paletteWrap").hidden = !wanted;
  if (!wanted) return;
  const sel = $("paletteSel");
  const now = palette();
  sel.replaceChildren();
  for (const p of state.palettes) {
    const o = option(p.name, p.id);
    o.selected = p === now;
    sel.append(o);
  }
  fit(sel);
}

function renderList() {
  for (const t of $("tabs").children) {
    const on = t.dataset.list === list;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
  }
  $("listHead").hidden = !!naming;
  $("nameForm").hidden = !naming;
  const colors = listed();
  $("clear").hidden = list !== "history" || !state.history.length;
  $("manage").hidden = list !== "palettes";
  fillSaveTo(colors);
  fillPaletteSel();

  const box = $("swatches");
  box.replaceChildren();
  const info = list === "page" && page && page.colors ? new Map(page.colors.map((c) => [c.hex, c])) : null;
  for (const hex of colors) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "swatch";
    b.style.background = hex;
    b.dataset.hex = hex;
    b.title = show(hex, state.settings.format) + (info && info.get(hex) ? " · " + uses(info.get(hex)) : "");
    b.setAttribute("aria-label", b.title);
    b.setAttribute("aria-pressed", String(hex === selected));
    box.append(b);
  }
  box.hidden = !colors.length;
  box.setAttribute("aria-labelledby", { history: "tabHistory", page: "tabPage", palettes: "tabPalettes" }[list]);
  const note = listNote(colors);
  $("listNote").textContent = note;
  $("listNote").hidden = !note;
}

function renderContrast() {
  const p = pair();
  const section = $("contrastSection");
  section.hidden = !state.history.length && !p.pinned;
  const ready = !!(p.fg && p.bg);
  for (const node of section.querySelectorAll(".slots, #sample, .result")) node.hidden = !ready;
  $("contrastReset").hidden = !p.pinned;
  $("contrastMode").textContent = ready && !p.pinned ? "· your last two picks" : "";
  $("contrastHint").textContent = ready
    ? "Click Text or Background to put the selected color there."
    : "Pick one more color to check the contrast between the two.";
  if (!ready) return;
  for (const [id, hex] of [["slotFg", p.fg], ["slotBg", p.bg]]) {
    $(id).querySelector(".chip").style.background = hex;
    $(id).querySelector(".slot-hex").textContent = show(hex, "hex");
  }
  const sample = $("sample");
  sample.style.background = p.bg;
  sample.style.color = p.fg;
  const w = Color.wcag(Color.parseHex(p.fg), Color.parseHex(p.bg));
  $("ratio").textContent = w.text;
  const badges = $("badges");
  badges.replaceChildren();
  for (const [name, pass] of [["AA", w.aaNormal], ["AA large", w.aaLarge], ["AAA", w.aaaNormal], ["AAA large", w.aaaLarge]]) {
    const s = document.createElement("span");
    s.className = "badge " + (pass ? "pass" : "fail");
    s.dataset.level = name;
    s.textContent = (pass ? "✓ " : "✕ ") + name;
    s.title = name + (pass ? ": passes" : ": fails") + " (WCAG 2 text contrast)";
    badges.append(s);
  }
}

function toast(message) {
  const t = $("toast");
  t.textContent = message;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), message.length > 30 ? 2600 : 1500);
}

// ------------------------------------------------------------------- actions

async function copy(text, row) {
  let ok = true;
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    ok = false;
  }
  toast(ok ? "✓ Copied " + text : "Could not copy " + text);
  if (ok && row) { // the row's copy sign turns into a check mark for a moment
    row.classList.add("copied");
    clearTimeout(copiedTimers.get(row));
    copiedTimers.set(row, setTimeout(() => row.classList.remove("copied"), 1300));
  }
}

async function currentTabId() {
  if (forcedTab != null) return forcedTab;
  const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
  return tab ? tab.id : null;
}

async function startPicking() {
  const btn = $("pick");
  const err = $("pickError");
  err.hidden = true;
  btn.disabled = true;
  let res;
  try {
    res = await browser.runtime.sendMessage({ type: "pipette:begin", tabId: await currentTabId() });
  } catch {
    res = { ok: false, error: "gone" };
  }
  btn.disabled = false;
  if (res && res.ok) {
    if (forcedTab == null) window.close(); // out of the way: the page is the picker now
    return;
  }
  err.textContent = res && res.error === "unsupported"
    ? "Pipette can't pick from this kind of document. It works on regular web pages."
    : "Firefox doesn't let add-ons work on this page. Open a regular website and try again.";
  err.hidden = false;
}

function setContrast(next) {
  state.contrast = next;
  renderContrast();
  return browser.storage.local.set({ contrast: next });
}

/** Ask for the colors of the page behind the popup. Only ever runs because the user opened "This page". */
async function readPage() {
  pageBusy = true;
  page = null;
  renderList();
  let res;
  try {
    res = await browser.runtime.sendMessage({ type: "pipette:scan", tabId: await currentTabId() });
  } catch {
    res = null;
  }
  pageBusy = false;
  page = res && res.ok ? res : { error: (res && res.error) || "gone" };
  renderList();
  if (list !== "page" || !page.colors) return;
  if (page.partial) toast("A very large page: only its first part was read");
  else if (page.total > Palettes.MAX_COLORS) toast(`${page.total} colors here, the ${Palettes.MAX_COLORS} most used are shown`);
}

function setList(next) {
  const again = next === list;
  list = next;
  naming = null;
  // The first look reads the page; a second click on the tab reads it again.
  if (list === "page" && !pageBusy && (!page || again)) readPage();
  else renderList();
}

async function addTo(id, colors) {
  const out = await Palettes.change((all) => Palettes.add(all, id, colors));
  if (out.missing) toast("That palette is not there any more");
  else if (out.added && out.left) toast(`✓ Added ${out.added}, ${out.left} did not fit in "${out.name}"`);
  else if (out.added) toast(`✓ Added ${colors.length === 1 ? show(colors[0], "hex") : plural(out.added, "color", "colors")} to "${out.name}"`);
  else if (out.left) toast(`"${out.name}" is full (${Palettes.MAX_COLORS} colors)`);
  else toast(colors.length === 1 ? `Already in "${out.name}"` : `All of them are in "${out.name}" already`);
}

function openNameForm(colors, suggestion) {
  naming = { colors };
  renderList();
  const input = $("paletteName");
  input.value = Palettes.cleanName(suggestion) || Palettes.nextName(state.palettes);
  input.focus();
  input.select();
}

function closeNameForm() {
  naming = null;
  renderList();
}

// -------------------------------------------------------------------- wiring

wireSupportLinks();

$("btnOptions").addEventListener("click", () => {
  browser.runtime.openOptionsPage();
  if (forcedTab == null) window.close();
});
$("pick").addEventListener("click", startPicking);

for (const row of document.querySelectorAll(".value")) {
  row.addEventListener("click", () => {
    if (selected) copy(show(selected, row.dataset.format), row);
  });
}

$("format").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-format]");
  if (!b || b.dataset.format === state.settings.format) return;
  state.settings = { ...state.settings, format: b.dataset.format };
  render();
  browser.storage.local.set({ settings: state.settings });
});
$("format").addEventListener("keydown", (e) => {
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
  if (!step) return;
  e.preventDefault();
  const i = Color.FORMATS.indexOf(state.settings.format);
  const next = $("format").children[(i + step + Color.FORMATS.length) % Color.FORMATS.length];
  next.click();
  next.focus();
});

$("tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-list]");
  if (b) setList(b.dataset.list);
});
$("tabs").addEventListener("keydown", (e) => {
  const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
  if (!step) return;
  e.preventDefault();
  const tabs = [...$("tabs").children];
  const next = tabs[(tabs.findIndex((t) => t.dataset.list === list) + step + tabs.length) % tabs.length];
  setList(next.dataset.list);
  next.focus();
});

$("swatches").addEventListener("click", (e) => {
  const b = e.target.closest(".swatch");
  if (!b) return;
  selected = b.dataset.hex;
  render();
  copy(show(selected, state.settings.format));
});

$("clear").addEventListener("click", () => {
  const btn = $("clear");
  if (!clearArmed) { // two clicks, so a slip of the mouse does not wipe the list
    btn.textContent = "Click again to clear";
    clearArmed = setTimeout(() => {
      clearArmed = 0;
      btn.textContent = "Clear";
    }, 3000);
    return;
  }
  clearTimeout(clearArmed);
  clearArmed = 0;
  btn.textContent = "Clear";
  browser.storage.local.set({ history: [], contrast: { fg: null, bg: null } });
});

$("saveTo").addEventListener("change", (e) => {
  const value = e.target.value;
  e.target.value = "";
  const cut = value.indexOf(":");
  if (cut < 0) return;
  const colors = value.slice(0, cut) === "one" ? [selected].filter(Boolean) : listed();
  const id = value.slice(cut + 1);
  if (!colors.length) return;
  // A page's colors are best named after the page.
  if (id === "new") openNameForm(colors, colors.length > 1 && list === "page" && page ? page.host : "");
  else addTo(id, colors);
});

$("paletteSel").addEventListener("change", (e) => {
  paletteId = e.target.value;
  browser.storage.local.set({ lastPalette: paletteId });
  renderList();
});

$("manage").addEventListener("click", async () => {
  await browser.storage.local.set({ jump: "palettes" }); // the settings page scrolls to its palettes
  browser.runtime.openOptionsPage();
  if (forcedTab == null) window.close();
});

$("nameForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!naming) return;
  const { colors } = naming;
  const out = await Palettes.change((all) => Palettes.create(all, $("paletteName").value, colors));
  naming = null;
  if (!out.id) {
    renderList();
    toast(`No room for another palette: ${Palettes.MAX_PALETTES} is the most`);
    return;
  }
  // Show what was just made.
  state.palettes = out.list;
  paletteId = out.id;
  list = "palettes";
  browser.storage.local.set({ lastPalette: paletteId });
  render();
  const made = palette();
  toast(`✓ Saved "${made.name}" with ${plural(made.colors.length, "color", "colors")}`);
});
$("nameCancel").addEventListener("click", closeNameForm);
$("paletteName").addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    e.preventDefault(); // Esc would close the whole popup
    closeNameForm();
  }
});

$("slotFg").addEventListener("click", () => {
  const p = pair();
  if (selected) setContrast({ fg: selected, bg: p.bg });
});
$("slotBg").addEventListener("click", () => {
  const p = pair();
  if (selected) setContrast({ fg: p.fg, bg: selected });
});
$("swap").addEventListener("click", () => {
  const p = pair();
  setContrast({ fg: p.bg, bg: p.fg });
});
$("contrastReset").addEventListener("click", () => setContrast({ fg: null, bg: null }));

browser.storage.onChanged.addListener((changes, area) => {
  if (area === "local") load();
});

browser.commands.getAll().then((all) => {
  const cmd = all.find((c) => c.name === "pick-color");
  if (cmd && cmd.shortcut) {
    $("shortcut").textContent = cmd.shortcut;
    $("shortcut").hidden = false;
  }
}, () => {});

load().then(() =>
  maybeShowMilestone($("supportCard"), state.stats.picks, [50, 500], (m) =>
    `You've picked ${m} colors with Pipette.`));
