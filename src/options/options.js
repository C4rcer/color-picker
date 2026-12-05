import { wireSupportLinks } from "../shared/support.js";
import { renderMoreAddons } from "../shared/more-addons.js";

const Color = globalThis.PipetteColor;
const Palettes = globalThis.PipettePalettes;
const $ = (id) => document.getElementById(id);
const EXAMPLE = { r: 59, g: 130, b: 246 };
const DEFAULTS = { history: [], settings: { ...Color.DEFAULT_SETTINGS }, palettes: [] };
const IMPORT_MAX = 1024 * 1024; // a palette file is a few hundred bytes; anything this big is something else
let settings = { ...DEFAULTS.settings };
let palettes = [];
let renderWaiting = false; // palettes changed elsewhere while a name was being typed here
let toastTimer = 0;
let msgTimer = 0;

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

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
  palettes = Palettes.clean(got.palettes);
  // Same reason: leave the list alone while one of its boxes is being typed in.
  const at = document.activeElement;
  if (at && at.matches("#paletteList input")) renderWaiting = true;
  else renderPalettes();
}

function save(patch) {
  settings = Color.cleanSettings({ ...settings, ...patch });
  showExamples();
  return browser.storage.local.set({ settings });
}

// ------------------------------------------------------------------ palettes

function toast(message) {
  const t = $("toast");
  t.textContent = message;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 1600);
}

/** A line under the palettes that stays long enough to be read. */
function say(message) {
  $("paletteMsg").textContent = message;
  clearTimeout(msgTimer);
  msgTimer = setTimeout(() => {
    $("paletteMsg").textContent = "";
  }, 8000);
}

async function copy(text, what) {
  try {
    await navigator.clipboard.writeText(text);
    toast("✓ Copied " + what);
  } catch {
    toast("Could not copy " + what);
  }
}

/** Hand a text file to the browser's downloads. */
function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

/** Change the palettes, show the result now, and put the cursor back where the user was working. */
async function change(fn, focus) {
  const out = await Palettes.change(fn);
  palettes = out.list;
  renderWaiting = false;
  renderPalettes();
  if (focus) {
    const node = document.querySelector(focus);
    if (node) node.focus();
  }
  return out;
}

function make(tag, props, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k in node) node[k] = v;
    else node.setAttribute(k, v);
  }
  node.append(...kids.filter((x) => x != null));
  return node;
}

function exportPalette(p, how) {
  const base = "pipette-" + Palettes.fileSlug(p.name);
  if (how === "copy-list") copy(Palettes.toText(p, settings), plural(p.colors.length, "color", "colors"));
  else if (how === "copy-css") copy(Palettes.toCss(p, settings), "the CSS variables");
  else if (how === "json") download(base + ".json", Palettes.toJson([p]), "application/json");
  else if (how === "css") download(base + ".css", Palettes.toCss(p, settings), "text/css;charset=utf-8");
  else if (how === "gpl") download(base + ".gpl", Palettes.toGpl(p), "text/plain;charset=utf-8");
  if (how === "json" || how === "css" || how === "gpl") say(`Saved "${p.name}" as ${base}.${how} in your downloads.`);
}

function paletteBlock(p) {
  const sel = `.palette[data-id="${CSS.escape(p.id)}"]`;

  const name = make("input", { class: "palette-name", type: "text", value: p.name, maxLength: Palettes.NAME_MAX, spellcheck: false, autocomplete: "off", "aria-label": "Palette name" });
  name.addEventListener("change", () => change((all) => ({ list: Palettes.rename(all, p.id, name.value) })));
  name.addEventListener("keydown", (e) => {
    if (e.key === "Enter") name.blur();
    if (e.key === "Escape") {
      name.value = p.name;
      name.blur();
    }
  });

  const out = make("select", { class: "palette-out", "aria-label": `Copy or export "${p.name}"` });
  const first = make("option", { value: "", text: "Copy or export", hidden: true, selected: true });
  out.append(first,
    make("option", { value: "copy-list", text: "Copy as a list" }),
    make("option", { value: "copy-css", text: "Copy as CSS variables" }),
    make("option", { value: "json", text: "Save as JSON (Pipette reads it back)" }),
    make("option", { value: "css", text: "Save as CSS variables (.css)" }),
    make("option", { value: "gpl", text: "Save as GIMP palette (.gpl)" }));
  out.disabled = !p.colors.length;
  out.addEventListener("change", () => {
    const how = out.value;
    out.value = "";
    exportPalette(p, how);
  });

  const del = make("button", { class: "link-btn palette-delete", type: "button", text: "Delete" });
  let armed = 0;
  del.addEventListener("click", () => {
    if (!armed) { // two clicks, as for the history
      del.textContent = "Click again to delete";
      armed = setTimeout(() => {
        armed = 0;
        del.textContent = "Delete";
      }, 3000);
      return;
    }
    clearTimeout(armed);
    change((all) => ({ list: Palettes.remove(all, p.id) }));
  });

  const chips = make("div", { class: "pchips" });
  for (const hex of p.colors) {
    const text = Color.format(hex, settings.format, settings);
    const dot = make("i");
    dot.style.background = hex;
    const pick = make("button", { class: "pchip-copy", type: "button", title: "Copy " + text, "data-hex": hex },
      dot, make("span", { class: "mono", text: Color.format(hex, "hex", settings) }));
    pick.addEventListener("click", () => copy(text, text));
    const x = make("button", { class: "pchip-x", type: "button", title: "Remove from this palette", "aria-label": `Remove ${hex} from "${p.name}"`, text: String.fromCharCode(215) });
    x.addEventListener("click", () => change((all) => ({ list: Palettes.removeColor(all, p.id, hex) })));
    chips.append(make("span", { class: "pchip" }, pick, x));
  }

  const full = p.colors.length >= Palettes.MAX_COLORS;
  const box = make("input", { class: "mono", type: "text", placeholder: "#3B82F6", maxLength: 7, size: 9, spellcheck: false, autocomplete: "off", "aria-label": `A color to add to "${p.name}", as HEX`, disabled: full });
  const add = make("form", { class: "palette-add" }, box, make("button", { class: "plain-btn", type: "submit", text: "Add color", disabled: full }),
    full ? make("span", { class: "muted", text: "This palette is full." }) : null);
  add.addEventListener("submit", async (e) => {
    e.preventDefault();
    const hex = Color.normalizeHex(box.value);
    if (!hex) {
      say(`"${box.value.trim()}" is not a HEX color. Write it like #3B82F6 or #38F.`);
      return;
    }
    const res = await change((all) => Palettes.add(all, p.id, [hex]), sel + " .palette-add input");
    if (!res.added) say(res.left ? "This palette is full." : `${hex} is in this palette already.`);
  });

  return make("div", { class: "palette", "data-id": p.id },
    make("div", { class: "palette-head" }, name,
      make("span", { class: "muted palette-count", text: `${p.colors.length} of ${Palettes.MAX_COLORS}` }), out, del),
    p.colors.length ? chips : make("p", { class: "muted", text: "No colors in it yet." }),
    add);
}

function renderPalettes() {
  $("paletteList").replaceChildren(...palettes.map(paletteBlock));
  $("noPalettes").hidden = palettes.length > 0;
  $("exportPalettes").disabled = !palettes.length;
}

async function importFile(file) {
  if (!file) return;
  if (file.size > IMPORT_MAX) {
    say("That file is too large to be a palette file.");
    return;
  }
  let found = null;
  try {
    found = Palettes.fromJson(await file.text(), file.name.replace(/\.[^.]*$/, ""));
  } catch {
    found = null;
  }
  if (!found) {
    say("No palettes found in that file. Pipette reads the JSON files it saves, and plain JSON lists of HEX colors.");
    return;
  }
  const res = await change((all) => Palettes.merge(all, found));
  const parts = [];
  if (res.added) parts.push(`Imported ${plural(res.added, "palette", "palettes")}.`);
  if (res.same) parts.push(`${plural(res.same, "palette was", "palettes were")} here already.`);
  if (res.left) parts.push(`${plural(res.left, "palette", "palettes")} did not fit: ${Palettes.MAX_PALETTES} is the most.`);
  say(parts.join(" ") || "Nothing new in that file.");
}

/** The popup's "Manage" link leaves a note to come here. */
async function maybeJump() {
  const got = await browser.storage.local.get({ jump: null });
  if (got.jump !== "palettes") return;
  await browser.storage.local.remove("jump");
  $("palettes").scrollIntoView({ block: "start" });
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

$("paletteList").addEventListener("focusout", () => {
  // Wait for the focus to land: moving from one box of the list to another is not leaving it.
  setTimeout(() => {
    const at = document.activeElement;
    if (renderWaiting && !(at && at.matches("#paletteList input"))) {
      renderWaiting = false;
      renderPalettes();
    }
  }, 0);
});
$("newPalette").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await change((all) => Palettes.create(all, $("newPaletteName").value, []));
  if (!res.id) {
    say(`No room for another palette: ${Palettes.MAX_PALETTES} is the most.`);
    return;
  }
  $("newPaletteName").value = "";
  const box = document.querySelector(`.palette[data-id="${CSS.escape(res.id)}"] .palette-add input`);
  if (box) box.focus(); // straight on to its first color
});
$("importPalettes").addEventListener("click", () => $("importFile").click());
$("importFile").addEventListener("change", async (e) => {
  const file = e.target.files && e.target.files[0];
  e.target.value = ""; // the same file can be chosen again
  await importFile(file);
});
$("exportPalettes").addEventListener("click", () => {
  if (!palettes.length) return;
  download("pipette-palettes.json", Palettes.toJson(palettes), "application/json");
  say(`Saved ${plural(palettes.length, "palette", "palettes")} as pipette-palettes.json in your downloads.`);
});

browser.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  if (changes.jump && changes.jump.newValue) maybeJump();
  if (Object.keys(changes).some((k) => k !== "jump")) load();
});

browser.commands.getAll().then((all) => {
  const cmd = all.find((c) => c.name === "pick-color");
  if (cmd && cmd.shortcut) $("shortcut").textContent = cmd.shortcut;
}, () => {});

load().then(maybeJump);
