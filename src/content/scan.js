// Injected on demand (scripting.executeScript) when the popup's "This page" list
// is opened. Reads the colors the page's styles put on screen: text, backgrounds,
// borders and SVG shapes. Pictures, videos and canvases are not looked at: that
// is what the picker is for.
//
// It only reads. Nothing is added to the page, nothing on it is changed, and
// nothing leaves the browser: the last expression below is the result that
// scripting.executeScript hands back to the add-on.
//
// A see-through color is reported as it looks: mixed with the nearest solid
// background behind it, and faded by any opacity on the way up.
(() => {
  "use strict";

  const LIMIT_MS = 800; // stop reading after this long and report what was found
  const MAX_ELEMENTS = 100000;
  const MAX_OUT = 200; // colors handed back, most used first
  const SVG_NS = "http://www.w3.org/2000/svg";
  const XHTML = "http://www.w3.org/1999/xhtml";
  const SHAPES = new Set(["path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan", "textPath"]);
  const CONTROLS = new Set(["input", "textarea", "select"]); // draw text that is not a text node
  const NO_TEXT_INPUTS = new Set(["checkbox", "radio", "range", "color", "file", "image", "hidden"]);
  // Parts of an SVG that are only templates for something else: never drawn where they stand.
  const SVG_TEMPLATES = new Set(["defs", "symbol", "clipPath", "mask", "pattern", "marker", "linearGradient", "radialGradient", "filter"]);
  const SIDES = ["Top", "Right", "Bottom", "Left"].map((s) => ["border" + s + "Width", "border" + s + "Color"]);
  const WHITE = { r: 255, g: 255, b: 255 };
  const DARK = { r: 28, g: 27, b: 34 }; // Firefox's page background where the page asks for a dark scheme

  const started = performance.now();

  // ------------------------------------------------- colors as the engine writes them

  const RGB = /^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*(?:,\s*([\d.eE+-]+)\s*)?\)$/;
  const ALPHA = /\s*\/\s*([\d.eE+-]+)(%?)\s*\)\s*$/;
  const IN_IMAGE = /(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\([^()]*\)/g;
  const seen = new Map(); // text of a color -> {r, g, b, a} or null
  let ctx = null;

  /** Anything that is not plain rgb(): let the browser paint it once and read the pixel. */
  function viaCanvas(text) {
    let a = 1;
    let solid = text;
    const m = ALPHA.exec(text);
    if (m) { // paint it solid: reading a see-through pixel back loses precision
      a = Number(m[1]) / (m[2] ? 100 : 1);
      solid = text.slice(0, m.index) + ")";
    }
    if (!(a > 0)) return { r: 0, g: 0, b: 0, a: 0 };
    if (ctx === null) {
      try {
        const c = typeof OffscreenCanvas === "function" ? new OffscreenCanvas(1, 1) : document.createElementNS(XHTML, "canvas");
        c.width = c.height = 1;
        ctx = c.getContext("2d", { willReadFrequently: true }) || false;
      } catch {
        ctx = false;
      }
    }
    if (!ctx) return null;
    ctx.fillStyle = "#010203";
    ctx.fillStyle = solid;
    if (ctx.fillStyle === "#010203") return null; // not a color the canvas knows
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillRect(0, 0, 1, 1);
    const d = ctx.getImageData(0, 0, 1, 1).data;
    return d[3] ? { r: d[0], g: d[1], b: d[2], a: Math.min(1, a) } : null;
  }

  function parse(text) {
    if (!text) return null;
    let c = seen.get(text);
    if (c !== undefined) return c;
    const m = RGB.exec(text);
    if (m) c = { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]), a: m[4] === undefined ? 1 : Math.max(0, Math.min(1, Number(m[4]))) };
    else if (text === "transparent" || text === "none") c = null;
    else c = viaCanvas(text);
    if (c && !(c.a > 0)) c = null;
    seen.set(text, c);
    return c;
  }

  /** `top` at strength `a` over the solid color `under`. */
  const mix = (top, a, under) => (a >= 1 ? top : {
    r: top.r * a + under.r * (1 - a), g: top.g * a + under.g * (1 - a), b: top.b * a + under.b * (1 - a),
  });

  /** A color painted inside faded groups, as it ends up on screen. */
  function shown(c, groups) {
    for (let g = groups; g; g = g.next) c = mix(c, g.o, g.under);
    return c;
  }

  // ---------------------------------------------------------------- the tally

  // "#RRGGBB" -> how many texts, backgrounds, borders and shapes have the color,
  // and `cover`: roughly how much of the page it fills, in CSS pixels squared.
  // That one number is what the list is ordered by.
  const found = new Map();
  const TEXT_COVER = 0.5; // a letter fills about half an em square, spacing included
  const SHAPE_COVER = 0.6; // of its bounding box

  function entry(c) {
    const n = (Math.round(c.r) << 16) | (Math.round(c.g) << 8) | Math.round(c.b);
    const hex = "#" + n.toString(16).padStart(6, "0").toUpperCase();
    let e = found.get(hex);
    if (!e) found.set(hex, e = { hex, text: 0, bg: 0, border: 0, shape: 0, cover: 0 });
    return e;
  }

  const textCover = (chars, cs) => {
    const em = parseFloat(cs.fontSize) || 16;
    return chars * em * em * TEXT_COVER;
  };

  // --------------------------------------------------------------- the reading

  /** How many characters of text the element itself holds (not its children). */
  function ownText(el) {
    let n = 0;
    for (let node = el.firstChild; node; node = node.nextSibling) {
      if (node.nodeType === 3) {
        const t = node.data.trim();
        if (t) n += Math.min(t.length, 2000);
      }
    }
    return n;
  }

  function pageBase(doc, view) {
    try {
      const root = doc.documentElement;
      const meta = doc.querySelector('meta[name="color-scheme" i]');
      const scheme = ((root && view.getComputedStyle(root).colorScheme) || "") + " " + ((meta && meta.content) || "");
      if (!/\bdark\b/.test(scheme)) return WHITE;
      return !/\blight\b/.test(scheme) || view.matchMedia("(prefers-color-scheme: dark)").matches ? DARK : WHITE;
    } catch {
      return WHITE;
    }
  }

  let elements = 0;
  let partial = false;
  const stack = []; // [element, backdrop behind it, faded groups it sits in]

  function push(parent, bg, groups) {
    // Children in reverse, so they come off the stack in document order.
    for (let c = parent.lastElementChild; c; c = c.previousElementSibling) stack.push([c, bg, groups]);
  }

  function readFrame(frame, bg, groups) {
    let doc = null;
    try {
      doc = frame.contentDocument; // null for a frame from another site
    } catch {
      doc = null;
    }
    if (doc && doc.documentElement) stack.push([doc.documentElement, bg, groups]);
  }

  function read(el, bg, groups) {
    const view = el.ownerDocument.defaultView;
    if (!view || el.hasAttribute("data-pipette-overlay")) return; // Pipette's own loupe
    const cs = view.getComputedStyle(el);
    if (!cs || !cs.display || cs.display === "none") return; // not drawn, and neither is anything inside
    const o = Number(cs.opacity);
    if (o < 1) {
      if (!(o > 0.005)) return; // invisible, with everything in it
      groups = { o, under: bg, next: groups }; // the whole element is laid over what is behind it at this strength
    }
    const visible = cs.visibility === "visible"; // a hidden element can still hold visible ones
    const name = el.localName;
    const svg = el.namespaceURI === SVG_NS;

    if (svg && name !== "svg") {
      if (SVG_TEMPLATES.has(name)) return;
      if (visible && SHAPES.has(name)) {
        const letters = name === "text" || name === "tspan" || name === "textPath";
        const chars = letters ? ownText(el) : 0;
        const fill = parse(cs.fill);
        const fo = Number(cs.fillOpacity);
        const stroke = parse(cs.stroke);
        const so = Number(cs.strokeOpacity);
        const line = parseFloat(cs.strokeWidth) || 0;
        const r = (fill && fo > 0) || (stroke && so > 0 && line > 0) ? el.getBoundingClientRect() : null;
        if (r && fill && fo > 0 && (letters ? chars > 0 : name !== "line")) {
          const e = entry(shown(mix(fill, fill.a * fo, bg), groups));
          e.shape++;
          e.cover += letters ? textCover(chars, cs) : Math.min(r.width * r.height * SHAPE_COVER, 4e7);
        }
        if (r && stroke && so > 0 && line > 0 && (!letters || chars > 0)) {
          const e = entry(shown(mix(stroke, stroke.a * so, bg), groups));
          e.shape++;
          e.cover += Math.min(2 * (r.width + r.height) * line, 4e7);
        }
      }
      push(el, bg, groups);
      return;
    }

    let box = null; // measured only when something would be painted on it
    let wide = 0, high = 0;
    const size = () => {
      if (box === null) {
        const r = el.getBoundingClientRect();
        wide = r.width;
        high = r.height;
        box = wide > 0 && high > 0 ? Math.min(wide * high, 4e7) : 0;
      }
      return box;
    };

    // Background color, then gradients on top of it.
    const back = parse(cs.backgroundColor);
    if (back && visible && size() > 0) {
      bg = mix(back, back.a, bg);
      const e = entry(shown(bg, groups));
      e.bg++;
      e.cover += box;
    }
    const image = cs.backgroundImage;
    if (visible && image && image.includes("gradient(") && size() > 0) {
      const stops = [...new Set(image.match(IN_IMAGE) || [])].map(parse).filter(Boolean);
      for (const stop of stops) {
        const e = entry(shown(mix(stop, stop.a, bg), groups));
        e.bg++;
        e.cover += box / stops.length;
      }
    }

    // Borders: each color once per element, however many sides have it.
    if (visible) {
      let sides = null;
      for (let i = 0; i < 4; i++) {
        const thick = parseFloat(cs[SIDES[i][0]]);
        if (!(thick > 0)) continue;
        const c = parse(cs[SIDES[i][1]]);
        if (!c || !(size() > 0)) continue;
        const e = entry(shown(mix(c, c.a, bg), groups));
        e.cover += thick * (i % 2 ? high : wide); // top and bottom run along the width
        if (!sides) sides = new Set();
        if (!sides.has(e)) {
          sides.add(e);
          e.border++;
        }
      }
    }

    // Text: only where this element has text of its own to draw.
    if (visible) {
      const chars = CONTROLS.has(name) ? (name === "input" && NO_TEXT_INPUTS.has(el.type) ? 0 : 8) : ownText(el);
      if (chars > 0) {
        // -webkit-text-fill-color wins over color where a page sets it (see-through for gradient text).
        const fillText = cs.getPropertyValue("-webkit-text-fill-color");
        const c = fillText ? parse(fillText) : parse(cs.color);
        if (c) {
          const e = entry(shown(mix(c, c.a, bg), groups));
          e.text++;
          e.cover += textCover(chars, cs);
        }
      }
    }

    if (name === "iframe" || name === "frame") readFrame(el, bg, groups);
    else if (svg && size() === 0) return; // an icon sheet tucked away at no size
    else {
      const shadow = el.openOrClosedShadowRoot || el.shadowRoot; // Firefox shows add-ons closed ones too
      push(el, bg, groups);
      if (shadow) push(shadow, bg, groups);
    }
  }

  let result;
  try {
    const top = document.documentElement;
    if (!top) throw new Error("empty document");
    stack.push([top, pageBase(document, window), null]);
    while (stack.length) {
      const [el, bg, groups] = stack.pop();
      read(el, bg, groups);
      if (++elements % 400 === 0 && (elements >= MAX_ELEMENTS || performance.now() - started > LIMIT_MS)) {
        partial = stack.length > 0;
        break;
      }
    }

    // Most used first: by how much of the page each color covers.
    const colors = [...found.values()];
    colors.sort((a, b) => b.cover - a.cover
      || (b.text + b.bg + b.border + b.shape) - (a.text + a.bg + a.border + a.shape)
      || (a.hex < b.hex ? -1 : 1));
    result = {
      ok: true,
      colors: colors.slice(0, MAX_OUT).map(({ cover, ...c }) => c),
      total: colors.length,
      elements,
      partial,
      ms: Math.round(performance.now() - started),
    };
  } catch (e) {
    result = { ok: false, error: "unsupported", detail: String((e && e.message) || e) };
  }
  return result;
})();
