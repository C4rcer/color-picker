import { wireSupportLinks } from "../shared/support.js";
import { renderMoreAddons } from "../shared/more-addons.js";

const Color = globalThis.PipetteColor;
const $ = (id) => document.getElementById(id);
const EXAMPLE = { r: 59, g: 130, b: 246 };
const DEFAULTS = { history: [], settings: { ...Color.DEFAULT_SETTINGS } };
let settings = { ...DEFAULTS.settings };

function showExamples() {
  for (const eg of document.querySelectorAll("[data-eg]")) eg.textContent = Color.format(EXAMPLE, eg.dataset.eg, settings);
  $("lowerEg").textContent = Color.format(EXAMPLE, "hex", { lowercase: true });
}

async function load() {
  const got = await browser.storage.local.get(DEFAULTS);
  settings = Color.cleanSettings(got.settings);
  for (const input of document.querySelectorAll('input[name="format"]')) input.checked = input.value === settings.format;
  $("lowercase").checked = !!settings.lowercase;
  // Not while it is being typed in: the saved name is the cleaned-up one, and
  // writing that back would move the cursor.
  if (document.activeElement !== $("varName")) $("varName").value = settings.varName;
  $("varFormat").value = settings.varFormat;
  showExamples();
  const n = Array.isArray(got.history) ? got.history.length : 0;
  $("count").textContent = String(n);
  $("countWord").textContent = n === 1 ? "color" : "colors";
  $("clear").disabled = n === 0;
}

function save(patch) {
  settings = Color.cleanSettings({ ...settings, ...patch });
  showExamples();
  return browser.storage.local.set({ settings });
}

wireSupportLinks();
renderMoreAddons(document.getElementById("moreAddons")).catch(() => {});

$("format").addEventListener("change", (e) => {
  if (e.target.name === "format" && Color.FORMATS.includes(e.target.value)) save({ format: e.target.value });
});
$("lowercase").addEventListener("change", (e) => save({ lowercase: e.target.checked }));
$("varName").addEventListener("input", (e) => save({ varName: e.target.value }));
$("varName").addEventListener("blur", (e) => {
  e.target.value = settings.varName; // show what was kept of it
});
$("varFormat").addEventListener("change", (e) => save({ varFormat: e.target.value }));
$("clear").addEventListener("click", () => browser.storage.local.set({ history: [], contrast: { fg: null, bg: null } }));

browser.storage.onChanged.addListener((changes, area) => {
  if (area === "local") load();
});

browser.commands.getAll().then((all) => {
  const cmd = all.find((c) => c.name === "pick-color");
  if (cmd && cmd.shortcut) $("shortcut").textContent = cmd.shortcut;
}, () => {});

load();
