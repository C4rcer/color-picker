// Color maths shared by the background, the popup, the options page and the
// in-page picker. A classic script (no modules) so scripting.executeScript can
// load it into a page next to content/picker.js.
(function (root) {
  "use strict";

  const HEX_RE = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i;

  /** "#abc" / "abc" / "#aabbcc" -> {r, g, b}, or null when it is not a color. */
  function parseHex(text) {
    const m = HEX_RE.exec(String(text == null ? "" : text).trim());
    if (!m) return null;
    let h = m[1];
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    const n = parseInt(h, 16);
    return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
  }

  /** {r, g, b} -> canonical "#RRGGBB" (upper case: the form kept in storage). */
  function toHex(c) {
    const n = ((c.r & 255) << 16) | ((c.g & 255) << 8) | (c.b & 255);
    return "#" + n.toString(16).padStart(6, "0").toUpperCase();
  }

  /** Any accepted hex spelling -> canonical "#RRGGBB", or null. */
  function normalizeHex(text) {
    const c = parseHex(text);
    return c ? toHex(c) : null;
  }

  /** Hue in degrees, 0 up to (not including) 360, of channels on the 0..1 scale. */
  function hueOf(r, g, b, max, d) {
    if (d === 0) return 0;
    let h;
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
    return h < 0 ? h + 360 : h;
  }

  /** {r, g, b} -> {h: 0..359, s: 0..100, l: 0..100}, rounded like CSS authors write it. */
  function toHsl(c) {
    const r = c.r / 255, g = c.g / 255, b = c.b / 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b);
    const l = (max + min) / 2;
    const d = max - min;
    const s = d === 0 ? 0 : d / (1 - Math.abs(2 * l - 1));
    return { h: Math.round(hueOf(r, g, b, max, d)) % 360, s: Math.round(s * 100), l: Math.round(l * 100) };
  }

  /** {r, g, b} -> {h: 0..359, s: 0..100, v: 0..100}: the HSV (or HSB) of design tools, in whole numbers like they show it. */
  function toHsv(c) {
    const r = c.r / 255, g = c.g / 255, b = c.b / 255;
    const max = Math.max(r, g, b);
    const d = max - Math.min(r, g, b);
    return { h: Math.round(hueOf(r, g, b, max, d)) % 360, s: Math.round(max === 0 ? 0 : (d / max) * 100), v: Math.round(max * 100) };
  }

  /** One sRGB channel, 0..255 -> linear light, 0..1. */
  function toLinear(v) {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  }

  /** Linear light -> an sRGB channel on the 0..255 scale, not rounded; outside 0..1 is clipped, as browsers do. */
  function fromLinear(v) {
    const c = v <= 0 ? 0 : v >= 1 ? 1 : v;
    return (c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(c, 1 / 2.4) - 0.055) * 255;
  }

  /** {r, g, b} -> OKLCH, not rounded: l 0..1, c 0 to about 0.32, h in degrees (Bjorn Ottosson's Oklab). */
  function toOklch(c) {
    const r = toLinear(c.r), g = toLinear(c.g), b = toLinear(c.b);
    const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
    const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
    const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
    const A = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s;
    const B = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s;
    const h = Math.atan2(B, A) * 180 / Math.PI;
    return { l: 0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s, c: Math.hypot(A, B), h: h < 0 ? h + 360 : h };
  }

  /** OKLCH -> sRGB channels on the 0..255 scale, not rounded: the color a browser makes of those numbers. */
  function fromOklch(l, c, h) {
    const A = c * Math.cos(h * Math.PI / 180), B = c * Math.sin(h * Math.PI / 180);
    const x = Math.pow(l + 0.3963377774 * A + 0.2158037573 * B, 3);
    const y = Math.pow(l - 0.1055613458 * A - 0.0638541728 * B, 3);
    const z = Math.pow(l - 0.0894841775 * A - 1.2914855480 * B, 3);
    return {
      r: fromLinear(4.0767416621 * x - 3.3077115913 * y + 0.2309699292 * z),
      g: fromLinear(-1.2684380046 * x + 2.6097574011 * y - 0.3413193965 * z),
      b: fromLinear(-0.0041960863 * x - 0.7034186147 * y + 1.7076147010 * z),
    };
  }

  // Decimals for lightness (in percent), chroma and hue, shortest first.
  const OKLCH_DECIMALS = [[1, 3, 1], [2, 4, 2], [3, 5, 3], [4, 6, 4]];
  // How far, in 8-bit steps, the text may land from the color it stands for.
  // Half a step would still round to the right color here; the rest is room
  // for a browser that does the same sums in a slightly different order.
  // Firefox gives every color back with this. Chrome's own conversion is a
  // step off for some colors however many decimals it gets (see the README).
  const OKLCH_SLACK = 0.4;

  /**
   * oklch() text for a color, with the fewest decimals that still give the
   * very same color back. Rounded the way most people write it (62.3% 0.188
   * 259.8), more than one color in five comes back a step or more off in some
   * channel, mostly where a channel is close to 0. Those get more decimals.
   */
  function oklchText(c) {
    const k = toOklch(c);
    let text = "";
    for (const [lp, cp, hp] of OKLCH_DECIMALS) {
      const l = Number((k.l * 100).toFixed(lp));
      const ch = Number(k.c.toFixed(cp));
      let h = ch === 0 ? 0 : Number(k.h.toFixed(hp)); // a gray has no hue; 0 reads better than noise
      if (h >= 360) h = 0;
      text = `oklch(${l}% ${ch} ${h})`;
      const back = fromOklch(l / 100, ch, h);
      const off = Math.max(Math.abs(back.r - c.r), Math.abs(back.g - c.g), Math.abs(back.b - c.b));
      if (off <= OKLCH_SLACK) break;
    }
    return text;
  }

  // The order the popup and the options page list them in.
  const FORMATS = ["hex", "rgb", "hsl", "hsv", "oklch", "var"];
  // What can stand after the colon of a CSS variable. Not HSV: CSS has no such notation.
  const VAR_FORMATS = ["hex", "rgb", "hsl", "oklch"];
  const DEFAULT_SETTINGS = { format: "hex", lowercase: false, varName: "color", varFormat: "hex" };

  /** What the user typed as a variable name -> a name CSS accepts, without the two dashes in front. */
  function cleanVarName(text) {
    const name = String(text == null ? "" : text).trim().replace(/^-+/, "").replace(/\s+/g, "-").replace(/[^\p{L}\p{N}_-]/gu, "");
    return Array.from(name).slice(0, 40).join("") || DEFAULT_SETTINGS.varName;
  }

  /** Whatever is in storage -> settings every part of the add-on can rely on. */
  function cleanSettings(raw) {
    const s = raw && typeof raw === "object" ? raw : {};
    return {
      format: FORMATS.includes(s.format) ? s.format : DEFAULT_SETTINGS.format,
      lowercase: !!s.lowercase,
      varName: cleanVarName(s.varName),
      varFormat: VAR_FORMATS.includes(s.varFormat) ? s.varFormat : DEFAULT_SETTINGS.varFormat,
    };
  }

  /** Text that goes on the clipboard for a color in the given format. */
  function format(color, fmt, opts) {
    const c = typeof color === "string" ? parseHex(color) : color;
    if (!c) return "";
    if (fmt === "rgb") return `rgb(${c.r}, ${c.g}, ${c.b})`;
    if (fmt === "hsl") {
      const k = toHsl(c);
      return `hsl(${k.h}, ${k.s}%, ${k.l}%)`;
    }
    if (fmt === "hsv") {
      const k = toHsv(c);
      return `hsv(${k.h}, ${k.s}%, ${k.v}%)`;
    }
    if (fmt === "oklch") return oklchText(c);
    if (fmt === "var") { // a whole declaration, ready to paste into a stylesheet
      const s = cleanSettings(opts);
      return `--${s.varName}: ${format(c, s.varFormat, s)};`;
    }
    const hex = toHex(c);
    return opts && opts.lowercase ? hex.toLowerCase() : hex;
  }

  /** WCAG 2.x relative luminance of an sRGB color, 0 (black) to 1 (white). */
  function luminance(c) {
    return 0.2126 * toLinear(c.r) + 0.7152 * toLinear(c.g) + 0.0722 * toLinear(c.b);
  }

  /** WCAG contrast ratio between two colors, 1 to 21. */
  function contrast(a, b) {
    const la = luminance(a), lb = luminance(b);
    const hi = Math.max(la, lb), lo = Math.min(la, lb);
    return (hi + 0.05) / (lo + 0.05);
  }

  /**
   * Pass/fail for the four WCAG 2.x text levels. The ratio is compared
   * unrounded, and shown cut (never rounded up) to two decimals, so a 4.499
   * can not read as a passing 4.5.
   */
  function wcag(a, b) {
    const ratio = contrast(a, b);
    return {
      ratio,
      text: (Math.floor(ratio * 100 + 1e-9) / 100).toFixed(2) + ":1",
      aaNormal: ratio >= 4.5,
      aaLarge: ratio >= 3,
      aaaNormal: ratio >= 7,
      aaaLarge: ratio >= 4.5,
    };
  }

  /** Black or white, whichever reads better on top of the color. */
  function inkOn(color) {
    const c = typeof color === "string" ? parseHex(color) : color;
    if (!c) return "#000000";
    return contrast(c, { r: 0, g: 0, b: 0 }) >= contrast(c, { r: 255, g: 255, b: 255 }) ? "#000000" : "#FFFFFF";
  }

  root.PipetteColor = {
    FORMATS, VAR_FORMATS, DEFAULT_SETTINGS, parseHex, toHex, normalizeHex, toHsl, toHsv, toOklch, fromOklch,
    cleanVarName, cleanSettings, format, luminance, contrast, wcag, inkOn,
  };
})(globalThis);
