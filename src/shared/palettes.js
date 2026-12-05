// Named palettes: groups of colors the user wants to keep together. Used by the
// popup (save, look at, copy from) and the options page (edit, export, import).
// A classic script like color.js, loaded after it.
(function (root) {
  "use strict";

  const Color = root.PipetteColor;
  const MAX_PALETTES = 50;
  const MAX_COLORS = 30; // two rows of fifteen in the popup, the same as the history
  const NAME_MAX = 40;

  /** What the user typed as a name -> one line of at most 40 characters (may be empty). */
  function cleanName(text) {
    const name = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
    return Array.from(name).slice(0, NAME_MAX).join("").trim();
  }

  /** Any list -> "#RRGGBB" strings, no repeats, at most 30. */
  function cleanColors(list) {
    const out = [];
    for (const item of Array.isArray(list) ? list : []) {
      const hex = Color.normalizeHex(item);
      if (hex && !out.includes(hex)) out.push(hex);
      if (out.length >= MAX_COLORS) break;
    }
    return out;
  }

  function freshId(list) {
    for (;;) {
      const id = "p" + Math.random().toString(36).slice(2, 10);
      if (!list.some((p) => p.id === id)) return id;
    }
  }

  /** "Palette 3": the first number no palette has yet. */
  function nextName(list) {
    for (let n = list.length + 1; ; n++) {
      const name = "Palette " + n;
      if (!list.some((p) => p.name === name)) return name;
    }
  }

  /** Whatever is in storage -> palettes every part of the add-on can rely on. */
  function clean(raw) {
    const out = [];
    for (const item of Array.isArray(raw) ? raw : []) {
      if (!item || typeof item !== "object") continue;
      const id = typeof item.id === "string" && item.id && !out.some((p) => p.id === item.id) ? item.id : freshId(out);
      out.push({ id, name: cleanName(item.name) || nextName(out), colors: cleanColors(item.colors) });
      if (out.length >= MAX_PALETTES) break;
    }
    return out;
  }

  /** A new palette at the end. `id` is null when there is no room for another. */
  function create(list, name, colors) {
    if (list.length >= MAX_PALETTES) return { list, id: null };
    const id = freshId(list);
    return { list: [...list, { id, name: cleanName(name) || nextName(list), colors: cleanColors(colors) }], id };
  }

  /** Put colors into a palette. Says how many went in, were there already, or did not fit. */
  function add(list, id, colors) {
    const p = list.find((x) => x.id === id);
    if (!p) return { list, added: 0, had: 0, left: 0, missing: true };
    const want = cleanColors(colors);
    const fresh = want.filter((c) => !p.colors.includes(c));
    const fit = fresh.slice(0, Math.max(0, MAX_COLORS - p.colors.length));
    return {
      list: list.map((x) => (x === p ? { ...p, colors: [...p.colors, ...fit] } : x)),
      added: fit.length, had: want.length - fresh.length, left: fresh.length - fit.length, name: p.name,
    };
  }

  const removeColor = (list, id, hex) => list.map((p) => (p.id === id ? { ...p, colors: p.colors.filter((c) => c !== hex) } : p));
  const rename = (list, id, name) => list.map((p) => (p.id === id ? { ...p, name: cleanName(name) || p.name } : p));
  const remove = (list, id) => list.filter((p) => p.id !== id);

  /** A palette's name as part of a file name: plain letters and digits, dashes in between. */
  function fileSlug(name) {
    const s = String(name).normalize("NFKD").replace(/\p{M}+/gu, "").toLowerCase()
      .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40);
    return s || "palette";
  }

  /** A palette's name as the start of its CSS variables. */
  function varPrefix(name) {
    return Color.cleanVarName(String(name).toLowerCase()).replace(/-{2,}/g, "-").replace(/-+$/, "") || "color";
  }

  // ------------------------------------------------------------------ export

  /** One color per line, in the user's copy format (a CSS variable line makes no sense in a list: HEX then). */
  function toText(p, settings) {
    const s = Color.cleanSettings(settings);
    const fmt = s.format === "var" ? s.varFormat : s.format;
    return p.colors.map((c) => Color.format(c, fmt, s)).join("\n");
  }

  /** :root { --name-1: ...; } with the colors written the way the CSS variable format is set up. */
  function toCss(p, settings) {
    const s = Color.cleanSettings(settings);
    const prefix = varPrefix(p.name);
    const lines = p.colors.map((c, i) => `  --${prefix}-${i + 1}: ${Color.format(c, s.varFormat, s)};`);
    return `/* ${p.name.replace(/\*\//g, "* /")} */\n:root {\n${lines.join("\n")}\n}\n`;
  }

  /** A GIMP palette file, which Inkscape, Krita and others read too. */
  function toGpl(p) {
    const lines = p.colors.map((hex) => {
      const c = Color.parseHex(hex);
      return [c.r, c.g, c.b].map((v) => String(v).padStart(3, " ")).join(" ") + "\t" + hex;
    });
    return `GIMP Palette\nName: ${p.name.replace(/[\r\n]+/g, " ")}\nColumns: 0\n#\n${lines.join("\n")}\n`;
  }

  /** The file Pipette reads back in: names and colors, nothing else. */
  function toJson(list) {
    return JSON.stringify({ app: "Pipette", version: 1, palettes: list.map((p) => ({ name: p.name, colors: p.colors })) }, null, 2) + "\n";
  }

  /**
   * Palettes out of a JSON text: Pipette's own file, or the simple shapes other
   * tools write (a list of palettes, one palette, a plain list of colors, or
   * names with a color each). Null when there is nothing usable in it.
   */
  function fromJson(text, fallbackName) {
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      return null;
    }
    const isColor = (v) => typeof v === "string" && !!Color.normalizeHex(v);
    const isMap = (v) => !!v && typeof v === "object" && !Array.isArray(v);
    // A color as a plain text, or as an object with a hex in it ({"name": "Charcoal", "hex": "264653"}).
    const hexOf = (c) => (isMap(c) ? c.hex || c.value || c.color : c);
    const allColors = (item) => {
      const values = Object.values(item);
      return values.length > 0 && values.every(isColor);
    };
    // A list of colors, as against a list of palettes: texts and color objects only, at least one of them a
    // color. A text in it that is no color is left out; it does not spoil the list.
    const colorList = (list) =>
      list.every((v) => typeof v === "string" || (isMap(v) && !Array.isArray(v.colors) && isColor(hexOf(v)) && !allColors(v)))
      && list.some((v) => isColor(hexOf(v)));
    const one = (item, name) => {
      if (Array.isArray(item)) return { name, colors: cleanColors(item.map(hexOf)) };
      if (!isMap(item)) return null;
      if (Array.isArray(item.colors)) {
        return { name: cleanName(item.name) || name, colors: cleanColors(item.colors.map(hexOf)), named: !!cleanName(item.name) };
      }
      return allColors(item) ? { name, colors: cleanColors(Object.values(item)) } : null;
    };
    const base = cleanName(fallbackName) || "Imported";
    let found;
    if (isMap(data) && Array.isArray(data.palettes)) {
      found = data.palettes.map((p, i) => one(p, `${base} ${i + 1}`));
    } else if (Array.isArray(data) && colorList(data)) {
      found = [one(data, base)];
    } else if (Array.isArray(data)) {
      found = data.map((p, i) => one(p, `${base} ${i + 1}`));
    } else {
      found = [one(data, base)];
    }
    // An empty palette comes along only when it has a name of its own (Pipette's own file).
    found = found.filter((p) => p && (p.colors.length || p.named)).map((p) => ({ name: p.name, colors: p.colors }));
    return found.length ? found : null;
  }

  /** Add imported palettes. One that is here already, name and colors alike, is not added twice. */
  function merge(list, incoming) {
    let out = list;
    let added = 0, same = 0, left = 0;
    for (const p of incoming) {
      const colors = cleanColors(p.colors);
      if (out.some((x) => x.name === p.name && x.colors.join() === colors.join())) {
        same++;
        continue;
      }
      let name = cleanName(p.name) || nextName(out);
      for (let n = 2; out.some((x) => x.name === name); n++) name = cleanName(`${cleanName(p.name).slice(0, NAME_MAX - 5)} (${n})`);
      const made = create(out, name, colors);
      if (!made.id) {
        left++;
        continue;
      }
      out = made.list;
      added++;
    }
    return { list: out, added, same, left };
  }

  // ----------------------------------------------------------------- storage

  async function load() {
    const got = await browser.storage.local.get({ palettes: [] });
    return clean(got.palettes);
  }

  let queue = Promise.resolve();

  /**
   * Read, change, write. `fn` gets the palettes and returns an object with the
   * new `list` in it. One change at a time, so two quick clicks can not lose one.
   */
  function change(fn) {
    const run = queue.then(async () => {
      const out = fn(await load());
      await browser.storage.local.set({ palettes: out.list });
      return out;
    });
    queue = run.catch(() => {});
    return run;
  }

  root.PipettePalettes = {
    MAX_PALETTES, MAX_COLORS, NAME_MAX, cleanName, cleanColors, clean, nextName, create, add, removeColor, rename, remove,
    fileSlug, varPrefix, toText, toCss, toGpl, toJson, fromJson, merge, load, change,
  };
})(globalThis);
