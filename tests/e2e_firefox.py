"""End-to-end test of Pipette in a real Firefox (Selenium + geckodriver).

  python -m pip install selenium pillow      (once, ideally in a venv)
  python tools/release.py build
  python tests/e2e_firefox.py [main] [dpr2] [dpr125] [dpr175] [rfp] [fpp]

Loads the built zip as a temporary add-on in throwaway profiles, serves
tests/test-page.html on 127.0.0.1:8941 and picks pixels whose color is known.
Every browser runs headless and muted.

Pipette only has activeTab, so nothing works until Firefox sees a real user
action. The test makes those through the browser's own UI (geckodriver
--allow-system-access): it clicks the toolbar button and presses the keyboard
shortcut. Nothing is granted by hand.

Sessions (all run when none is named):
  main    100% screen: popup, shortcut, scrolling, page zoom, formats, history,
          contrast, strict CSP, copy-blocking page, http page, blocked page
  dpr2    high-DPI screen (2 device pixels per CSS pixel)
  dpr125  125% Windows scaling
  dpr175  175% Windows scaling (device pixels do not divide CSS pixels evenly)
  rfp     privacy.resistFingerprinting on (Firefox lies about the screen)
  fpp     canvas randomization on (what private windows and ETP Strict use)
"""
import colorsys
import http.server
import io
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from PIL import Image
from selenium import webdriver
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.actions.wheel_input import ScrollOrigin
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

ROOT = Path(__file__).resolve().parents[1]
ADDON_ID = "pipette-color-picker@c4rcer"
WIDGET_ID = "pipette-color-picker_c4rcer-browser-action"
UUID = "0b7d3c52-51c4-4c8e-9a61-c010a0c0ffee"
PORT = 8941
HOST = f"127.0.0.1:{PORT}"
BASE = f"http://{HOST}/test-page.html"
PLAIN_HOST = "pipette-plain.test"  # mapped to 127.0.0.1; not a secure context, unlike 127.0.0.1 itself
EXT = f"moz-extension://{UUID}"
CSP = "default-src 'none'; style-src 'nonce-pipette-test'; script-src 'nonce-pipette-test'"

BLOCKS = {"b1": "#3B82F6", "b2": "#10B981", "b3": "#F59E0B", "b4": "#123456", "b5": "#000000"}
STRIPES = ["#FF0000", "#00FF00", "#0000FF", "#FFFFFF"]
WHITE, TEAL = "#FFFFFF", "#0E7C86"

CANVAS_NOISE_JS = """
  // Two colors: Firefox leaves single-color canvases alone.
  const c = document.createElement('canvas'); c.width = c.height = 64;
  const g = c.getContext('2d'); g.fillStyle = '#3B82F6'; g.fillRect(0, 0, 64, 64);
  g.fillStyle = '#F59E0B'; g.fillRect(32, 0, 32, 64);
  const d = g.getImageData(0, 0, 64, 64).data; let off = 0;
  for (let i = 0; i < d.length; i += 4) {
    const left = (i / 4) % 64 < 32;
    const want = left ? [0x3B, 0x82, 0xF6] : [0xF5, 0x9E, 0x0B];
    if (d[i] !== want[0] || d[i + 1] !== want[1] || d[i + 2] !== want[2]) off++;
  }
  return off;"""

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    line = ("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail != "" else "")
    print(line.encode("ascii", "replace").decode(), flush=True)  # Windows consoles choke on a check mark


def wait(fn, timeout=8.0, step=0.1):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(step)
    return last


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "tests"), **kwargs)

    def log_message(self, *args):
        pass

    def end_headers(self):
        if "csp=1" in self.path:
            self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def contrast_ratio(a, b):
    """WCAG 2 contrast, written out again here so the add-on's own maths is not marking itself."""
    def lum(hex_):
        out = []
        for i in (1, 3, 5):
            s = int(hex_[i:i + 2], 16) / 255
            out.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
        return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]
    hi, lo = max(lum(a), lum(b)), min(lum(a), lum(b))
    return (hi + 0.05) / (lo + 0.05)


class Fx:
    """One headless Firefox with the built add-on, a page window and a window on an extension page."""

    def __init__(self, unpacked, prefs=None):
        opts = Options()
        opts.binary_location = r"C:\Program Files\Mozilla Firefox\firefox.exe"
        opts.add_argument("-headless")
        opts.set_preference("media.volume_scale", "0.0")
        opts.set_preference("extensions.webextensions.uuids", json.dumps({ADDON_ID: UUID}))
        opts.set_preference("network.dns.localDomains", PLAIN_HOST)
        for k, v in (prefs or {}).items():
            opts.set_preference(k, v)
        self.d = webdriver.Firefox(options=opts, service=Service(service_args=["--allow-system-access"]))
        self.d.set_window_size(1280, 900)
        self.d.execute("INSTALL_ADDON", {"path": str(unpacked), "temporary": True})
        time.sleep(1.0)
        self.page = self.d.current_window_handle
        # The extension page lives in a second window, so looking at storage never hides the test page.
        self.d.switch_to.new_window("window")
        self.ext = self.d.current_window_handle
        self.d.get(f"{EXT}/options/options.html")
        self.to_page()

    def quit(self):
        self.d.quit()

    # ---- windows
    def to_page(self):
        if self.d.current_window_handle != self.page:
            self.d.switch_to.window(self.page)

    def to_ext(self):
        if self.d.current_window_handle != self.ext:
            self.d.switch_to.window(self.ext)

    def js(self, script, *args):
        self.to_page()
        return self.d.execute_script(script, *args)

    def api(self, code):
        """Run async code with the WebExtension API, on the extension page."""
        self.to_ext()
        return self.d.execute_async_script(
            "const done = arguments[arguments.length - 1];"
            f"(async () => {{ {code} }})().then(done, (e) => done('ERR ' + e));")

    def chrome(self, script, *args):
        """Run privileged code in the browser window that holds the test page."""
        self.to_page()
        with self.d.context("chrome"):
            return self.d.execute_script(script, *args)

    # ---- browser UI, the way a user reaches it
    def shortcut(self):
        self.to_page()
        with self.d.context("chrome"):
            ActionChains(self.d).key_down(Keys.ALT).key_down(Keys.SHIFT).send_keys("c") \
                .key_up(Keys.SHIFT).key_up(Keys.ALT).perform()

    def click_toolbar_button(self):
        return self.chrome("""
          const item = document.getElementById(arguments[0]);
          if (!item) return "no toolbar item";
          const where = item.closest("#nav-bar") ? "nav-bar" : (item.closest("panel, toolbar") || {}).id;
          (item.querySelector(".unified-extensions-item-action-button") || item).click();
          return where;
        """, WIDGET_ID)

    def popup_panel(self):
        return self.chrome("""
          const b = document.querySelector("browser.webextension-popup-browser");
          return b && b.currentURI ? b.currentURI.spec : null;
        """)

    def close_popup_panel(self):
        self.chrome("""
          const b = document.querySelector("browser.webextension-popup-browser");
          const p = b && b.closest("panel");
          if (p) p.hidePopup();
        """)

    def has_active_tab(self):
        return self.chrome(
            "return WebExtensionPolicy.getByID(arguments[0]).extension.tabManager.hasActiveTabPermission(gBrowser.selectedTab);",
            ADDON_ID)

    def clipboard(self):
        return self.chrome("""
          try {
            const t = Cc["@mozilla.org/widget/transferable;1"].createInstance(Ci.nsITransferable);
            t.init(null);
            t.addDataFlavor("text/plain");
            Services.clipboard.getData(t, Ci.nsIClipboard.kGlobalClipboard, window.browsingContext.currentWindowContext);
            const out = {};
            t.getTransferData("text/plain", out);
            return out.value.QueryInterface(Ci.nsISupportsString).data;
          } catch (e) { return null; }
        """)

    def in_content(self, code):
        """Run privileged code inside the test page's process (used to pinch-zoom it)."""
        self.chrome("gBrowser.selectedBrowser.messageManager.loadFrameScript('data:,' + encodeURIComponent(arguments[0]), false);", code)

    def clear_clipboard(self):
        self.chrome("Services.clipboard.emptyClipboard(Ci.nsIClipboard.kGlobalClipboard);")

    # ---- picker
    def page_tab_id(self):
        return self.api("""
          const me = await browser.tabs.getCurrent();
          const t = (await browser.tabs.query({ active: true })).find((x) => x.windowId !== me.windowId);
          return t ? t.id : null;""")

    def overlay(self):
        return self.js("return !!document.querySelector('[data-pipette-overlay]')")

    def start(self):
        """Shortcut, then wait for the overlay."""
        self.shortcut()
        return wait(self.overlay, 5) is True

    def stop(self):
        if self.overlay():
            self.to_page()
            ActionChains(self.d).send_keys(Keys.ESCAPE).perform()
            wait(lambda: not self.overlay(), 3)

    def store(self):
        return self.api("return await browser.storage.local.get();")

    def picks(self):
        return (self.store().get("stats") or {}).get("picks", 0)

    def move(self, x, y):
        self.to_page()
        ac = ActionChains(self.d)
        ac.w3c_actions.pointer_action.move_to_location(int(x), int(y))
        ac.perform()

    def pick(self, x, y, keep=True, settle=0.0):
        """Point at a viewport position and click (Shift+click keeps the picker open). Returns the saved color."""
        before = self.picks()
        self.to_page()
        ac = ActionChains(self.d)
        if keep:
            ac.key_down(Keys.SHIFT)
        ac.w3c_actions.pointer_action.move_to_location(int(x), int(y))
        ac.w3c_actions.key_action.pause()
        if settle:
            ac.pause(settle)
        ac.click()
        if keep:
            ac.key_up(Keys.SHIFT)
        ac.perform()
        return self.wait_pick(before)

    def wait_pick(self, before):
        got = wait(lambda: (lambda s: s if (s.get("stats") or {}).get("picks", 0) > before else None)(self.store()), 6)
        return got["history"][0] if isinstance(got, dict) else None

    def keys(self, *keys):
        self.to_page()
        ActionChains(self.d).send_keys(*keys).perform()

    def shift_keys(self, *keys):
        self.to_page()
        ActionChains(self.d).key_down(Keys.SHIFT).send_keys(*keys).key_up(Keys.SHIFT).perform()

    def rect(self, el_id):
        return self.js(
            "const r = document.getElementById(arguments[0]).getBoundingClientRect();"
            "return {left: r.left, top: r.top, right: r.right, bottom: r.bottom, cx: r.left + r.width / 2, cy: r.top + r.height / 2};",
            el_id)

    def viewport(self):
        return self.js("return {w: document.documentElement.clientWidth, h: document.documentElement.clientHeight, dpr: devicePixelRatio}")

    def scroll(self, x, y):
        self.js("window.scrollTo(arguments[0], arguments[1])", x, y)

    def screen_pixel(self, x, y):
        """Color of the pixel the user sees at a viewport position (from a real screenshot, loupe included)."""
        self.to_page()
        img = Image.open(io.BytesIO(self.d.get_screenshot_as_png())).convert("RGB")
        k = img.width / self.js("return window.innerWidth")
        r, g, b = img.getpixel((int(x * k), int(y * k)))
        return f"#{r:02X}{g:02X}{b:02X}"


# ------------------------------------------------------------------ test parts

def accuracy(fx, tag, stripes):
    """Blocks, a fixed box near the far corner (catches any drift in scale), and 1px stripes."""
    vp = fx.viewport()
    wrong = []
    for el_id, color in BLOCKS.items():
        r = fx.rect(el_id)
        if r["right"] > vp["w"] or r["bottom"] > vp["h"]:
            continue
        for x, y in ((r["cx"], r["cy"]), (int(r["left"]) + 2, int(r["top"]) + 2), (int(r["right"]) - 3, int(r["bottom"]) - 3)):
            got = fx.pick(x, y)
            if got != color:
                wrong.append(f"{el_id}@{int(x)},{int(y)}={got}")
    check(f"{tag}: block colors exact (center and corners)", not wrong, ", ".join(wrong))

    fx.scroll(0, 700)  # nothing but white page under the fixed box here, at every zoom
    r = fx.rect("fixed")
    wrong = []
    cases = [
        (math.ceil(r["left"]) + 1, r["cy"], TEAL), (math.floor(r["left"]) - 2, r["cy"], WHITE),
        (math.floor(r["right"]) - 2, r["cy"], TEAL), (math.ceil(r["right"]) + 1, r["cy"], WHITE),
        (r["cx"], math.ceil(r["top"]) + 1, TEAL), (r["cx"], math.floor(r["top"]) - 2, WHITE),
        (r["cx"], math.floor(r["bottom"]) - 2, TEAL), (r["cx"], math.ceil(r["bottom"]) + 1, WHITE),
    ]
    for x, y, color in cases:
        got = fx.pick(x, y)
        if got != color:
            wrong.append(f"{int(x)},{int(y)}={got} want {color}")
    check(f"{tag}: edges of a box at the far corner land within 2px", not wrong, ", ".join(wrong))
    fx.scroll(0, 0)

    if stripes:
        hs, vs = fx.rect("hs"), fx.rect("vs")
        wrong = []
        for i in (0, 1, 2, 3, 4, 17, 30, 62, 63):
            got = fx.pick(hs["left"] + i, hs["top"] + 20)
            if got != STRIPES[i % 4]:
                wrong.append(f"col{i}={got}")
            got = fx.pick(vs["left"] + 20, vs["top"] + i)
            if got != STRIPES[i % 4]:
                wrong.append(f"row{i}={got}")
        check(f"{tag}: 1px stripes, every column and row exact", not wrong, ", ".join(wrong))
        check(f"{tag}: pixel just outside the stripes is the page background",
              fx.pick(hs["left"] - 1, hs["top"] + 20) == WHITE and fx.pick(hs["left"] + 64, hs["top"] + 20) == WHITE)


def scrolling(fx, tag):
    """The scroll happens while the picker is open; the click follows at once, with no wait."""
    fx.clear_clipboard()
    fx.scroll(0, 1700)
    check(f"{tag}: click right after scrolling down gets the new pixel", fx.pick(100, 150) == "#D946EF")
    check(f"{tag}: and that pick, finished after the new screenshot, is still copied",
          wait(lambda: fx.clipboard() == "#D946EF", 3), fx.clipboard())
    for el_id, color, name in (("deeper", "#0EA5E9", "far down the page"), ("far", "#84CC16", "scrolled sideways"),
                               ("corner", "#7C2D12", "scrolled both ways")):
        at = fx.js("document.getElementById(arguments[0]).scrollIntoView({block: 'center', inline: 'center'});"
                   "return [Math.round(scrollX), Math.round(scrollY)]", el_id)
        r = fx.rect(el_id)
        got = fx.pick(r["cx"], r["cy"])
        check(f"{tag}: {name}", got == color and (at[0] > 0 or at[1] > 0), f"{got} at scroll {at}")
    r = fx.rect("fixed")
    check(f"{tag}: fixed element still where it is drawn", fx.pick(r["cx"], r["cy"]) == TEAL)
    fx.scroll(0, 0)
    check(f"{tag}: back at the top", fx.pick(100, 100) == "#3B82F6")


def session_main(unpacked):
    fx = Fx(unpacked)
    d = fx.d
    try:
        fx.to_page()
        d.get(BASE)

        # ---- the toolbar button, clicked for real
        check("no access to the page before the user acts", fx.has_active_tab() is False)
        where = fx.click_toolbar_button()
        check("toolbar button sits in the navigation bar", where == "nav-bar", where)
        url = wait(fx.popup_panel, 5)
        check("clicking it opens the popup", isinstance(url, str) and url.endswith("/popup/popup.html"), url)
        check("and gives activeTab for this tab", fx.has_active_tab() is True)
        fx.close_popup_panel()
        perms = fx.api("return (await browser.permissions.getAll());")
        check("no host permissions at all", perms.get("origins") == [], perms)
        check("permissions are activeTab, scripting, storage",
              sorted(perms.get("permissions", [])) == ["activeTab", "scripting", "storage"], perms.get("permissions"))

        # ---- popup (as a tab in the second window, pointed at the page tab)
        tab_id = fx.page_tab_id()
        check("extension API reachable from the harness", isinstance(tab_id, int), tab_id)
        fx.to_ext()
        d.get(f"{EXT}/popup/popup.html?tab={tab_id}")
        wait(lambda: d.find_element(By.ID, "empty").is_displayed())
        check("popup starts empty with a how-to", d.find_element(By.ID, "empty").is_displayed()
              and not d.find_element(By.ID, "current").is_displayed()
              and not d.find_element(By.ID, "historySection").is_displayed())
        check("popup shows the shortcut", wait(lambda: d.find_element(By.ID, "shortcut").text == "Alt+Shift+C"),
              d.find_element(By.ID, "shortcut").text)
        check("popup has the Ko-fi pill",
              d.find_element(By.CSS_SELECTOR, "header a[data-support]").get_attribute("href") == "https://ko-fi.com/carcer7378")
        check("no thank-you card for a new user", not d.find_element(By.ID, "supportCard").is_displayed())
        fx.clear_clipboard()
        fx.to_ext()
        d.find_element(By.ID, "pick").click()
        check("Pick button starts the picker on the page", wait(fx.overlay, 5) is True)
        r = fx.rect("b1")
        got = fx.pick(r["cx"], r["cy"], keep=False)
        check("click picks the pixel under the cursor", got == "#3B82F6", got)
        check("and copies it as HEX", wait(lambda: fx.clipboard() == "#3B82F6", 3), fx.clipboard())
        check("picker closes itself after the pick", wait(lambda: not fx.overlay(), 4) is True)
        ev = fx.js("return window.pageEvents")
        check("the page saw no click, mousedown or mousemove", ev["click"] == 0 and ev["mousedown"] == 0 and ev["mousemove"] == 0, ev)
        fx.to_ext()
        check("popup shows the new color without reopening",
              wait(lambda: d.find_element(By.CSS_SELECTOR, '.value[data-format="hex"] .v').text == "#3B82F6"))
        check("popup lists RGB and HSL too",
              d.find_element(By.CSS_SELECTOR, '.value[data-format="rgb"] .v').text == "rgb(59, 130, 246)"
              and d.find_element(By.CSS_SELECTOR, '.value[data-format="hsl"] .v').text == "hsl(217, 91%, 60%)",
              d.find_element(By.CSS_SELECTOR, '.value[data-format="hsl"] .v').text)
        rows = {r.get_attribute("data-format"): r.find_element(By.CSS_SELECTOR, ".v").text
                for r in d.find_elements(By.CSS_SELECTOR, ".value")}
        check("and HSV, OKLCH and a CSS variable line: six rows in all",
              len(rows) == 6 and rows.get("hsv") == "hsv(217, 76%, 96%)" and rows.get("oklch") == "oklch(62.3% 0.188 259.8)"
              and rows.get("var") == "--color: #3B82F6;", rows)

        # ---- keyboard shortcut, pressed for real
        check("shortcut starts the picker", fx.start())
        accuracy(fx, "100%", stripes=True)

        # ---- the loupe is what the user sees
        r = fx.rect("b2")
        fx.move(r["cx"], r["cy"])
        time.sleep(0.4)
        check("loupe is drawn around the cursor (white ring over the next block)",
              fx.screen_pixel(r["cx"] + 67, r["cy"]) == WHITE, fx.screen_pixel(r["cx"] + 67, r["cy"]))
        check("its middle cell shows the color that will be picked",
              fx.screen_pixel(r["cx"], r["cy"]) == "#10B981", fx.screen_pixel(r["cx"], r["cy"]))
        b1 = fx.rect("b1")
        fx.move(b1["right"] - 1, b1["cy"])  # last blue column, green starts one pixel to the right
        time.sleep(0.3)
        cell = 12
        check("loupe magnifies neighbours: one cell right is the next block's color",
              fx.screen_pixel(b1["right"] - 1 + cell, b1["cy"] + 3) == "#10B981"
              and fx.screen_pixel(b1["right"] - 1 - cell, b1["cy"] + 3) == "#3B82F6",
              fx.screen_pixel(b1["right"] - 1 + cell, b1["cy"] + 3))

        # ---- the loupe must never be in its own screenshot
        px, py = b1["right"] - 1, b1["cy"]
        check("pick on the block edge", fx.pick(px, py) == "#3B82F6")
        fx.js("document.getElementById('scroller').scrollTop = 1")  # forces a new screenshot with the loupe up
        time.sleep(0.6)
        got = fx.pick(px + 3, py)
        check("new screenshot does not contain the loupe", got == "#10B981", got)
        fx.move(px, py)
        time.sleep(0.2)
        fx.js("document.getElementById('scroller').scrollTop = 0")
        time.sleep(0.6)
        got = fx.pick(px, py + 90)
        check("nor its label", got == WHITE, got)

        # ---- hover styles of the page stay out of it
        h = fx.rect("hoverbox")
        fx.move(h["cx"], h["cy"])
        fx.js("document.getElementById('scroller').scrollTop = 2")
        time.sleep(0.6)
        got = fx.pick(h["cx"], h["cy"])
        check("page is not hovered while picking", got == "#4477AA", got)

        # ---- above anything the page stacks on top, and usable over a modal dialog
        fx.js("""
          const top = document.createElement('div'); top.id = 'ztop';
          top.style.cssText = 'position:fixed;left:600px;top:300px;width:200px;height:200px;background:#B45309;z-index:2147483647';
          document.body.append(top);""")
        time.sleep(0.6)  # the new box moved nothing, so make sure the next picture has it
        fx.js("document.getElementById('scroller').scrollTop = 3")
        time.sleep(0.6)
        z = fx.rect("ztop")
        check("pick on an element with the highest z-index", fx.pick(z["cx"], z["cy"]) == "#B45309")
        check("loupe is drawn above it", fx.screen_pixel(z["cx"] + 67, z["cy"]) == WHITE, fx.screen_pixel(z["cx"] + 67, z["cy"]))
        fx.js("""
          document.getElementById('ztop').remove();
          const dlg = document.createElement('dialog'); dlg.id = 'dlg';
          dlg.style.cssText = 'position:fixed;margin:0;left:900px;top:300px;width:240px;height:200px;border:0;padding:0;background:#065F46';
          const btn = document.createElement('button'); btn.id = 'dlgbtn'; btn.textContent = 'OK';
          btn.style.cssText = 'position:absolute;left:60px;top:60px;width:120px;height:80px;border:0;background:#FDE68A';
          btn.addEventListener('click', () => { window.dialogClicks = (window.dialogClicks || 0) + 1; });
          dlg.append(btn); document.body.append(dlg); dlg.showModal();""")
        fx.js("document.getElementById('scroller').scrollTop = 4")
        time.sleep(0.6)
        b = fx.rect("dlgbtn")
        got = fx.pick(b["left"] + 110, b["top"] + 70)
        check("pick inside a modal dialog (the page makes everything else inert)", got == "#FDE68A", got)
        check("loupe is drawn above the dialog", fx.screen_pixel(b["left"] + 110 + 67, b["top"] + 70) == WHITE,
              fx.screen_pixel(b["left"] + 110 + 67, b["top"] + 70))
        check("the dialog's own button was not pressed", fx.js("return window.dialogClicks || 0") == 0)
        fx.js("document.getElementById('dlg').close(); document.getElementById('dlg').remove(); document.getElementById('scroller').scrollTop = 0")
        time.sleep(0.6)

        # ---- embedded frame from another origin
        f = fx.rect("frame")
        check("frame is cross-origin", fx.js("try { document.getElementById('frame').contentDocument.body; return false } catch (e) { return true }")
              or fx.js("return document.getElementById('frame').contentDocument === null"))
        check("pixel inside a cross-origin frame", fx.pick(f["left"] + 50, f["top"] + 50) == "#FFD700")
        check("frame background", fx.pick(f["left"] + 200, f["top"] + 50) == "#663399")

        # ---- scrolling with the picker open
        scrolling(fx, "100%")
        fx.to_page()
        for _ in range(4):  # a real mouse wheel, turned over the overlay
            ActionChains(d).scroll_from_origin(ScrollOrigin.from_viewport(300, 300), 0, 400).perform()
        wait(lambda: fx.js("return scrollY") > 1000, 4)
        last = [-1]

        def settled():
            y = fx.js("return scrollY")
            done = y == last[0]
            last[0] = y
            return done
        wait(settled, 4, 0.25)
        r = fx.rect("deep")
        got = fx.pick(r["cx"], r["cy"])
        check("mouse wheel scrolls the page while picking, and the pick follows", got == "#D946EF", f"{got} scrollY={last[0]}")
        fx.scroll(0, 0)
        fx.js("document.getElementById('scroller').scrollTop = 520")
        s = fx.rect("scroller")
        check("scrolling a box inside the page", fx.pick(s["left"] + 50, s["top"] + 80, settle=0.5) == "#228833")
        fx.js("document.getElementById('scroller').scrollTop = 0")

        # ---- keyboard: arrows move one pixel, Enter picks, Esc cancels
        hs = fx.rect("hs")
        fx.move(hs["left"], hs["top"] + 20)
        time.sleep(0.5)
        before = fx.picks()
        fx.keys(Keys.ARROW_RIGHT)
        fx.shift_keys(Keys.ENTER)
        check("arrow right, Shift+Enter picks the next pixel", fx.wait_pick(before) == "#00FF00")
        before = fx.picks()
        fx.keys(Keys.ARROW_RIGHT, Keys.ARROW_RIGHT, Keys.ARROW_LEFT)
        fx.shift_keys(Keys.ENTER)
        check("arrows right, right, left", fx.wait_pick(before) == "#0000FF")
        before = fx.picks()
        fx.shift_keys(Keys.ARROW_RIGHT, Keys.ARROW_RIGHT, Keys.ARROW_UP, Keys.ENTER)  # column 2 + 20 = 22
        got = fx.wait_pick(before)
        check("Shift+arrow jumps ten pixels", got == STRIPES[22 % 4], got)
        before = fx.picks()
        fx.keys(*([Keys.ARROW_DOWN] * 35), Keys.ENTER)  # 10 + 35 rows down: below the 40px tall stripes
        check("arrow down out of the stripes, Enter picks and closes",
              fx.wait_pick(before) == WHITE and wait(lambda: not fx.overlay(), 4) is True)
        check("page did not scroll from the arrow keys", fx.js("return [scrollX, scrollY]") == [0, 0])

        before = fx.picks()
        check("shortcut again", fx.start())
        fx.keys(Keys.ESCAPE)
        check("Esc cancels", wait(lambda: not fx.overlay(), 3) is True)
        check("shortcut once more", fx.start())
        fx.shortcut()
        check("pressing the shortcut again switches it off", wait(lambda: not fx.overlay(), 3) is True)
        check("start for right-click", fx.start())
        fx.to_page()
        ac = ActionChains(d)
        ac.w3c_actions.pointer_action.move_to_location(300, 300)
        ac.context_click().perform()
        check("right-click cancels", wait(lambda: not fx.overlay(), 3) is True)
        check("nothing was saved by the cancelled runs", fx.picks() == before)

        # ---- page scrolled before the picker starts
        fx.scroll(0, 1700)
        check("start on a scrolled page", fx.start())
        check("scrolled before start", fx.pick(100, 150) == "#D946EF")
        fx.scroll(0, 0)
        time.sleep(0.3)

        # ---- leaving the tab and coming back
        fx.to_page()
        d.switch_to.new_window("tab")
        other = d.current_window_handle
        d.get(f"http://{HOST}/frame.html")
        time.sleep(0.4)
        d.close()
        d.switch_to.window(fx.page)
        check("picker survives a trip to another tab", fx.overlay() and fx.pick(100, 100, settle=0.6) == "#3B82F6", other)

        # ---- the real popup panel, end to end: toolbar button, then the Pick button inside the panel
        fx.stop()
        before = fx.picks()
        fx.click_toolbar_button()
        wait(fx.popup_panel, 5)
        time.sleep(0.6)
        fx.chrome("""
          const b = document.querySelector("browser.webextension-popup-browser");
          b.messageManager.loadFrameScript("data:," + encodeURIComponent("content.document.getElementById('pick').click();"), false);
        """)
        check("real popup: its Pick button starts the picker on the tab behind it", wait(fx.overlay, 5) is True)
        check("real popup: it closes itself to get out of the way", wait(lambda: fx.popup_panel() is None, 4) is True)
        r = fx.rect("b2")
        check("real popup: the pick lands", fx.pick(r["cx"], r["cy"], keep=False) == "#10B981" and fx.picks() == before + 1)
        wait(lambda: not fx.overlay(), 4)

        # ---- pinch zoom (touchpad or touch screen): the page is magnified without being laid out again
        fx.in_content("content.windowUtils.setResolutionAndScaleTo(2);")
        check("page is pinch-zoomed 2x", wait(lambda: fx.js("return visualViewport.scale") == 2, 4) is True)
        fx.start()
        wrong = [f"{k}={got}" for k, got in ((k, fx.pick(fx.rect(k)["cx"], fx.rect(k)["cy"])) for k in ("b1", "b2", "b4")) if got != BLOCKS[k]]
        hs = fx.rect("hs")
        wrong += [f"col{i}" for i in (0, 1, 2, 3, 30) if fx.pick(hs["left"] + i, hs["top"] + 20) != STRIPES[i % 4]]
        check("pinch zoom: blocks and stripes exact", not wrong, ", ".join(wrong))
        fx.in_content("content.windowUtils.scrollToVisual(300, 60, 0, 0);")
        check("pinch zoom: panned view", wait(lambda: fx.js("return visualViewport.offsetLeft") == 300, 4) is True)
        wrong = [f"{k}={got}" for k, got in ((k, fx.pick(fx.rect(k)["cx"], fx.rect(k)["cy"], settle=0.3)) for k in ("b3", "b4", "b5")) if got != BLOCKS[k]]
        check("pinch zoom: exact after panning", not wrong, ", ".join(wrong))
        fx.in_content("content.windowUtils.setResolutionAndScaleTo(1);")
        # Un-zooming turns the pan into ordinary scrolling, a moment later.
        wait(lambda: fx.js("return visualViewport.scale === 1 && visualViewport.offsetLeft === 0"), 4)
        fx.scroll(0, 0)
        wait(lambda: fx.js("return scrollX === 0 && scrollY === 0"), 3)

        # ---- page zoom (Ctrl +/-), including steps where device pixels do not divide evenly
        tab_id = fx.page_tab_id()
        for zoom, stripes in ((1.5, False), (2, True), (1.1, False), (0.67, False), (0.5, False), (3, False), (1.33, False)):
            fx.api(f"await browser.tabs.setZoom({tab_id}, {zoom}); return true;")
            wait(lambda: abs(fx.js("return devicePixelRatio") - zoom) < 0.05, 3)
            time.sleep(0.3)
            if not fx.overlay():
                fx.start()
            accuracy(fx, f"zoom {int(zoom * 100)}%", stripes)
        scrolling(fx, "zoom 133%")
        fx.api(f"await browser.tabs.setZoom({tab_id}, 1); return true;")
        wait(lambda: abs(fx.js("return devicePixelRatio") - 1) < 0.01, 3)
        fx.stop()
        ev = fx.js("return window.pageEvents")
        check("after all that, the page still saw no mouse events", ev["click"] == 0 and ev["mousedown"] == 0 and ev["mousemove"] == 0, ev)

        # ---- copy formats (options page)
        fx.to_ext()
        d.get(f"{EXT}/options/options.html")
        wait(lambda: d.find_element(By.ID, "shortcut").text == "Alt+Shift+C")
        check("options page shows the shortcut", d.find_element(By.ID, "shortcut").text == "Alt+Shift+C")
        check("options page has the Ko-fi link",
              d.find_element(By.CSS_SELECTOR, "a[data-support]").get_attribute("href") == "https://ko-fi.com/carcer7378")
        check_more_addons(fx.api)
        check_milestone_card(fx.api)
        check_formats(fx)
        egs = {e.get_attribute("data-eg"): e.text for e in d.find_elements(By.CSS_SELECTOR, "[data-eg]")}
        check("settings show an example of each of the six formats",
              egs == {"hex": "#3B82F6", "rgb": "rgb(59, 130, 246)", "hsl": "hsl(217, 91%, 60%)", "hsv": "hsv(217, 76%, 96%)",
                      "oklch": "oklch(62.3% 0.188 259.8)", "var": "--color: #3B82F6;"}, egs)
        d.find_element(By.CSS_SELECTOR, 'input[name="format"][value="rgb"]').click()
        wait(lambda: (fx.store().get("settings") or {}).get("format") == "rgb")
        fx.start()
        r = fx.rect("b3")
        fx.pick(r["cx"], r["cy"], keep=False)
        check("RGB as the default format", wait(lambda: fx.clipboard() == "rgb(245, 158, 11)", 3), fx.clipboard())
        wait(lambda: not fx.overlay(), 4)
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, 'input[name="format"][value="hsl"]').click()
        wait(lambda: (fx.store().get("settings") or {}).get("format") == "hsl")
        fx.start()
        r = fx.rect("b1")
        fx.pick(r["cx"], r["cy"], keep=False)
        check("HSL as the default format", wait(lambda: fx.clipboard() == "hsl(217, 91%, 60%)", 3), fx.clipboard())
        wait(lambda: not fx.overlay(), 4)

        def pick_as(fmt, el_id):
            """Choose a format on the settings page, pick a block with the real picker, return the clipboard."""
            fx.to_ext()
            d.find_element(By.CSS_SELECTOR, f'input[name="format"][value="{fmt}"]').click()
            wait(lambda: (fx.store().get("settings") or {}).get("format") == fmt)
            fx.clear_clipboard()
            fx.start()
            r = fx.rect(el_id)
            fx.pick(r["cx"], r["cy"], keep=False)
            wait(lambda: fx.clipboard(), 3)
            got = fx.clipboard()
            wait(lambda: not fx.overlay(), 4)
            return got

        got = pick_as("hsv", "b3")
        check("HSV as the default format", got == "hsv(38, 96%, 96%)", got)
        got = pick_as("oklch", "b2")
        check("OKLCH as the default format", got == "oklch(69.6% 0.149 162.5)", got)
        got = pick_as("var", "b4")
        check("a CSS variable line as the default format", got == "--color: #123456;", got)
        fx.to_ext()
        name = d.find_element(By.ID, "varName")
        check("settings show the variable's name without the two dashes", name.get_attribute("value") == "color")
        name.send_keys(Keys.CONTROL, "a")
        name.send_keys("--Brand Primary!")
        wait(lambda: (fx.store().get("settings") or {}).get("varName") == "Brand-Primary", 3)
        fx.to_ext()
        eg = d.find_element(By.CSS_SELECTOR, '[data-eg="var"]')
        check("a typed name is tidied into one CSS accepts, and the example follows while typing",
              (fx.store().get("settings") or {}).get("varName") == "Brand-Primary" and eg.text == "--Brand-Primary: #3B82F6;"
              and name.get_attribute("value") == "--Brand Primary!", (eg.text, name.get_attribute("value")))
        fx.to_ext()
        d.execute_script("document.getElementById('varFormat').focus()")
        check("the box shows the tidied name once you leave it", name.get_attribute("value") == "Brand-Primary",
              name.get_attribute("value"))
        d.execute_script("const s = document.getElementById('varFormat'); s.value = 'oklch';"
                         "s.dispatchEvent(new Event('change', {bubbles: true}));")
        wait(lambda: (fx.store().get("settings") or {}).get("varFormat") == "oklch", 3)
        fx.to_ext()
        check("the variable's value can be HEX, RGB, HSL or OKLCH (not HSV, which CSS does not know)",
              [o.get_attribute("value") for o in d.find_elements(By.CSS_SELECTOR, "#varFormat option")] == ["hex", "rgb", "hsl", "oklch"]
              and eg.text == "--Brand-Primary: oklch(62.3% 0.188 259.8);", eg.text)
        got = pick_as("var", "b1")
        check("a pick copies the whole line with that name and value", got == "--Brand-Primary: oklch(62.3% 0.188 259.8);", got)
        fx.to_ext()
        name.send_keys(Keys.CONTROL, "a")
        name.send_keys(Keys.BACKSPACE)
        wait(lambda: (fx.store().get("settings") or {}).get("varName") == "color", 3)
        fx.to_ext()
        check("an empty name falls back to --color", (fx.store().get("settings") or {}).get("varName") == "color"
              and eg.text == "--color: oklch(62.3% 0.188 259.8);", eg.text)
        fx.to_ext()
        d.execute_script("const s = document.getElementById('varFormat'); s.value = 'hex';"
                         "s.dispatchEvent(new Event('change', {bubbles: true}));")
        wait(lambda: (fx.store().get("settings") or {}).get("varFormat") == "hex", 3)

        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, 'input[name="format"][value="hex"]').click()
        d.find_element(By.ID, "lowercase").click()
        wait(lambda: (lambda s: s.get("format") == "hex" and s.get("lowercase") is True)(fx.store().get("settings") or {}))
        fx.start()
        r = fx.rect("b3")
        fx.pick(r["cx"], r["cy"], keep=False)
        check("lower-case HEX option", wait(lambda: fx.clipboard() == "#f59e0b", 3), fx.clipboard())
        wait(lambda: not fx.overlay(), 4)
        fx.to_ext()
        check("which the CSS variable line follows", d.find_element(By.CSS_SELECTOR, '[data-eg="var"]').text == "--color: #3b82f6;",
              d.find_element(By.CSS_SELECTOR, '[data-eg="var"]').text)
        d.find_element(By.ID, "lowercase").click()
        wait(lambda: (fx.store().get("settings") or {}).get("lowercase") is False)

        # ---- history and contrast in the popup
        fx.start()
        for el_id in ("b4", "b2"):
            r = fx.rect(el_id)
            fx.pick(r["cx"], r["cy"])
        r = fx.rect("b5")
        fx.pick(r["cx"], r["cy"])            # black: the text
        fx.pick(r["right"] + 30, r["cy"])    # white: its background
        fx.stop()
        hist = fx.store()["history"]
        check("history is newest first, without repeats",
              hist[:4] == [WHITE, "#000000", "#10B981", "#123456"] and len(hist) == len(set(hist)), hist[:6])
        fx.to_ext()
        d.get(f"{EXT}/popup/popup.html?tab={tab_id}")
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#history .swatch")) == len(hist))
        sw = d.find_elements(By.CSS_SELECTOR, "#history .swatch")
        check("popup shows every history color in order",
              [s.get_attribute("data-hex") for s in sw] == hist, len(sw))
        check("contrast check uses the last two picks", d.find_element(By.ID, "ratio").text == "21.00:1",
              d.find_element(By.ID, "ratio").text)
        check("black on white passes every level",
              [b.get_attribute("class") for b in d.find_elements(By.CSS_SELECTOR, "#badges .badge")] == ["badge pass"] * 4)
        check("sample is drawn in the two colors",
              d.execute_script("const s = getComputedStyle(document.getElementById('sample')); return [s.color, s.backgroundColor]")
              == ["rgb(0, 0, 0)", "rgb(255, 255, 255)"])

        fx.clear_clipboard()
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '#history .swatch[data-hex="#10B981"]').click()
        check("clicking a history color copies it", wait(lambda: fx.clipboard() == "#10B981", 3), fx.clipboard())
        fx.to_ext()
        check("with a visible confirmation", "Copied #10B981" in d.find_element(By.ID, "toast").text
              and "show" in d.find_element(By.ID, "toast").get_attribute("class"), d.find_element(By.ID, "toast").text)
        check("and selects it", d.find_element(By.CSS_SELECTOR, '.value[data-format="rgb"] .v').text == "rgb(16, 185, 129)")
        d.find_element(By.CSS_SELECTOR, '.value[data-format="hsl"]').click()
        check("format rows copy their own format", wait(lambda: fx.clipboard() == "hsl(160, 84%, 39%)", 3), fx.clipboard())
        fx.to_ext()
        mark = wait(lambda: d.execute_script("""
          const row = document.querySelector('.value[data-format="hsl"]');
          return row.classList.contains('copied') && getComputedStyle(row.querySelector('.act'), '::after').content.codePointAt(1);"""), 2)
        check("the row's copy sign turns into a check mark", mark == 0x2713, mark)
        check("and back again", wait(lambda: d.execute_script(
            "return !document.querySelector('.value[data-format=\"hsl\"]').classList.contains('copied')"), 3) is True)
        fx.clear_clipboard()
        fx.to_ext()
        got = {}
        for fmt in ("hsv", "oklch", "var"):
            d.find_element(By.CSS_SELECTOR, f'.value[data-format="{fmt}"]').click()
            wait(lambda: fx.clipboard() not in (None, "") and fx.clipboard() not in got.values(), 3)
            got[fmt] = fx.clipboard()
            fx.to_ext()
        check("the HSV, OKLCH and CSS variable rows copy theirs",
              got == {"hsv": "hsv(160, 91%, 73%)", "oklch": "oklch(69.6% 0.149 162.5)", "var": "--color: #10B981;"}, got)

        d.find_element(By.ID, "slotFg").click()  # green text on white
        want = contrast_ratio("#10B981", WHITE)
        check("Text slot takes the selected color",
              wait(lambda: d.find_element(By.ID, "ratio").text == f"{int(want * 100) / 100:.2f}:1", 3),
              f'{d.find_element(By.ID, "ratio").text} want {want:.4f}')
        cls = [b.get_attribute("class").split()[-1] for b in d.find_elements(By.CSS_SELECTOR, "#badges .badge")]
        check("green on white: fails AA, AA large, AAA, AAA large as WCAG says",
              cls == ["pass" if want >= t else "fail" for t in (4.5, 3, 7, 4.5)], cls)
        check("pinned pair is saved", fx.store().get("contrast") == {"fg": "#10B981", "bg": WHITE}, fx.store().get("contrast"))
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '#history .swatch[data-hex="#123456"]').click()
        d.find_element(By.ID, "slotBg").click()
        want = contrast_ratio("#10B981", "#123456")
        check("Background slot takes the selected color",
              wait(lambda: d.find_element(By.ID, "ratio").text == f"{int(want * 100) / 100:.2f}:1", 3),
              f'{d.find_element(By.ID, "ratio").text} want {want:.4f}')
        d.find_element(By.ID, "swap").click()
        check("swap", wait(lambda: fx.store().get("contrast") == {"fg": "#123456", "bg": "#10B981"}, 3))
        fx.to_ext()
        d.find_element(By.ID, "contrastReset").click()
        check("back to following the latest picks", wait(lambda: d.find_element(By.ID, "ratio").text == "21.00:1", 3))

        d.find_element(By.CSS_SELECTOR, '#format button[data-format="rgb"]').click()
        check("format switch in the popup is saved", wait(lambda: fx.store()["settings"]["format"] == "rgb", 3))
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '#format button[data-format="hex"]').click()
        wait(lambda: fx.store()["settings"]["format"] == "hex", 3)
        fx.to_ext()
        seg = [b.get_attribute("data-format") for b in d.find_elements(By.CSS_SELECTOR, "#format button")]
        check("the popup's format switch offers all six", seg == ["hex", "rgb", "hsl", "hsv", "oklch", "var"], seg)
        d.find_element(By.CSS_SELECTOR, '#format button[data-format="oklch"]').click()
        wait(lambda: fx.store()["settings"]["format"] == "oklch", 3)
        fx.clear_clipboard()
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '#history .swatch[data-hex="#123456"]').click()
        check("a history color is then copied as OKLCH", wait(lambda: fx.clipboard() == "oklch(31.9% 0.072 251.2)", 3), fx.clipboard())
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '#format button[data-format="oklch"]').send_keys(Keys.ARROW_RIGHT)
        step1 = wait(lambda: fx.store()["settings"]["format"] == "var", 3) is True
        fx.to_ext()
        d.switch_to.active_element.send_keys(Keys.ARROW_RIGHT)
        step2 = wait(lambda: fx.store()["settings"]["format"] == "hex", 3) is True
        fx.to_ext()
        check("arrow keys walk the format switch and wrap around: OKLCH, CSS variable, HEX",
              step1 and step2 and d.switch_to.active_element.get_attribute("data-format") == "hex",
              (step1, step2, fx.store()["settings"]["format"]))
        fx.to_ext()
        # ---- the one-time thank-you card (well over 50 picks by now)
        card = d.find_element(By.ID, "supportCard")
        check("thank-you card appears after 50 picks, inside the popup only",
              fx.picks() >= 50 and card.is_displayed() and "picked 50 colors" in card.text, card.text[:60])
        fx.to_ext()
        [b for b in card.find_elements(By.CSS_SELECTOR, "button") if b.text == "Don't ask again"][0].click()
        check("Don't ask again is remembered", wait(lambda: (fx.store().get("supportNudge") or {}).get("optOut") is True, 3))
        fx.to_ext()
        d.refresh()
        wait(lambda: d.find_element(By.ID, "current").is_displayed(), 3)
        time.sleep(0.3)
        check("and the card stays away", not d.find_element(By.ID, "supportCard").is_displayed())

        d.find_element(By.ID, "clear").click()
        time.sleep(0.3)
        check("Clear asks for a second click", len(fx.store()["history"]) == len(hist))
        fx.to_ext()
        d.find_element(By.ID, "clear").click()
        check("second click clears the history", wait(lambda: fx.store()["history"] == [], 3))
        fx.to_ext()
        check("popup is back to its empty state", wait(lambda: d.find_element(By.ID, "empty").is_displayed(), 3))
        check_popup_room(fx, tab_id)

        # ---- strict Content-Security-Policy page
        fx.to_page()
        d.get(BASE + "?csp=1")
        blocked = fx.js("""
          const s = document.createElement('style'); s.textContent = '#b1 { outline: 5px solid red }'; document.head.append(s);
          return getComputedStyle(document.getElementById('b1')).outlineStyle;""")
        check("CSP page really blocks injected styles", blocked == "none", blocked)
        check("picker starts under a strict CSP", fx.start())
        r = fx.rect("b2")
        fx.move(r["cx"], r["cy"])
        time.sleep(0.5)
        check("loupe is styled and visible under a strict CSP",
              fx.screen_pixel(r["cx"] + 67, r["cy"]) == WHITE and fx.screen_pixel(r["cx"], r["cy"]) == "#10B981",
              fx.screen_pixel(r["cx"] + 67, r["cy"]))
        fx.clear_clipboard()
        check("pick under a strict CSP", fx.pick(r["cx"], r["cy"], keep=False) == "#10B981")
        check("copy under a strict CSP", wait(lambda: fx.clipboard() == "#10B981", 3), fx.clipboard())
        wait(lambda: not fx.overlay(), 4)

        # ---- a page that swallows copy events
        fx.to_page()
        d.get(BASE + "?blockcopy=1")
        fx.clear_clipboard()
        fx.start()
        r = fx.rect("b3")
        fx.pick(r["cx"], r["cy"], keep=False)
        check("copy still works when the page blocks copy events", wait(lambda: fx.clipboard() == "#F59E0B", 3), fx.clipboard())
        wait(lambda: not fx.overlay(), 4)

        # ---- plain http page: no navigator.clipboard there
        fx.to_page()
        d.get(f"http://{PLAIN_HOST}:{PORT}/test-page.html")
        check("http page is not a secure context", fx.js("return window.isSecureContext === false && !navigator.clipboard"))
        fx.clear_clipboard()
        fx.start()
        r = fx.rect("b4")
        check("pick on a plain http page", fx.pick(r["cx"], r["cy"], keep=False) == "#123456")
        check("copy on a plain http page", wait(lambda: fx.clipboard() == "#123456", 3), fx.clipboard())
        wait(lambda: not fx.overlay(), 4)

        # ---- a page Firefox keeps add-ons out of
        fx.to_page()
        d.get("about:addons")
        tab_id = fx.page_tab_id()
        fx.to_ext()
        d.get(f"{EXT}/popup/popup.html?tab={tab_id}")
        d.find_element(By.ID, "pick").click()
        check("popup explains when a page is off limits",
              wait(lambda: d.find_element(By.ID, "pickError").is_displayed(), 4) is True
              and "doesn't let add-ons" in d.find_element(By.ID, "pickError").text, d.find_element(By.ID, "pickError").text)
        fx.shortcut()
        check("shortcut on such a page flags the toolbar button",
              wait(lambda: fx.api("return await browser.action.getBadgeText({});") == "!", 3))
        check("and the flag clears itself", wait(lambda: fx.api("return await browser.action.getBadgeText({});") == "", 5))
    finally:
        fx.quit()


def session_screen(unpacked, tag, prefs, stripes):
    """Same accuracy checks on another kind of screen."""
    fx = Fx(unpacked, prefs)
    try:
        fx.to_page()
        fx.d.get(BASE)
        vp = fx.viewport()
        if prefs.get("privacy.resistFingerprinting"):
            off = fx.js(CANVAS_NOISE_JS)
            check(f"{tag}: Firefox scrambles the page's own canvas reads", off > 1000, off)
        check(f"{tag}: picker starts", fx.start(), vp)
        accuracy(fx, tag, stripes)
        scrolling(fx, tag)
        if stripes and abs(vp["dpr"] - 2) < 0.01:
            hs = fx.rect("hs")
            fx.move(hs["left"], hs["top"] + 20)
            time.sleep(0.5)
            got = []
            for _ in range(4):
                before = fx.picks()
                fx.shift_keys(Keys.ENTER)
                got.append(fx.wait_pick(before))
                fx.keys(Keys.ARROW_RIGHT)
            check(f"{tag}: arrow keys step single device pixels (two per stripe)",
                  got == [STRIPES[0], STRIPES[0], STRIPES[1], STRIPES[1]], got)
            fx.scroll(0, 0.5)
            time.sleep(0.2)
            top = fx.rect("vs")["top"]
            if abs(top % 1 - 0.5) < 0.01:
                y = math.ceil(top) + 10
                got = fx.pick(fx.rect("vs")["left"] + 20, y, settle=0.4)
                check(f"{tag}: half-pixel scroll offset", got == STRIPES[int(y - top) % 4], f"{got} top={top}")
            fx.scroll(0, 0)
        fx.stop()
    finally:
        fx.quit()


def session_fpp(unpacked):
    """Canvas randomization: pages get noise in canvas read-backs. The picker must still be exact."""
    fx = Fx(unpacked, {
        "privacy.fingerprintingProtection": True,
        # Only this one protection: with Firefox 147's other defaults left on, no noise is added at all.
        "privacy.fingerprintingProtection.overrides": "-AllTargets,+CanvasRandomization",
    })
    try:
        fx.to_page()
        fx.d.get(BASE)
        noisy = fx.js(CANVAS_NOISE_JS)
        check("fpp: Firefox is adding noise to the page's own canvas reads", noisy > 0, noisy)
        check("fpp: picker starts", fx.start())
        accuracy(fx, "fpp", stripes=True)
        fx.stop()
    finally:
        fx.quit()


SESSIONS = {
    "main": session_main,
    "dpr2": lambda u: session_screen(u, "2x screen", {"layout.css.devPixelsPerPx": "2"}, True),
    "dpr125": lambda u: session_screen(u, "125% screen", {"layout.css.devPixelsPerPx": "1.25"}, False),
    "dpr175": lambda u: session_screen(u, "175% screen", {"layout.css.devPixelsPerPx": "1.75"}, False),
    "rfp": lambda u: session_screen(u, "resistFingerprinting", {"privacy.resistFingerprinting": True}, True),
    "fpp": session_fpp,
}


def check_more_addons(api):
    """Rate pill and "More free add-ons" card on the settings page that is open now.
    The expected list comes from the shared file, so a new round only flips `live` flags."""
    more = wait(lambda: api("""
      const items = [...document.querySelectorAll('#moreAddons .more-item a')];
      if (!items.length) return null;
      const rate = document.querySelector('[data-rate]');
      const all = document.querySelector('[data-more-all]');
      const m = await import('/shared/more-addons.js');
      const me = browser.runtime.id;
      const self = m.ADDONS.find((a) => a.id === me);
      const fake = [{id: 'a', live: true, android: false}, {id: 'b', live: true, android: true},
                    {id: 'self', live: true, android: true}, {id: 'c', live: false, android: true}];
      return {
        names: items.map((a) => a.querySelector('.more-name').textContent),
        expected: m.ADDONS.filter((a) => a.live && a.id !== me).map((a) => a.name),
        left_out: m.ADDONS.filter((a) => !a.live || a.id === me).map((a) => a.name),
        self_slug: self ? self.slug : null, self_live: self ? self.live : null,
        hrefs: items.map((a) => a.href),
        newTab: items.every((a) => a.target === '_blank' && a.rel === 'noopener'),
        rate: rate.hidden ? null : rate.href, rateNewTab: rate.target === '_blank',
        all: all.href,
        androidPick: m.moreAddons('self', 'android', fake).map((x) => x.id),
        desktopPick: m.moreAddons('self', 'win', fake).map((x) => x.id),
      };
    """))
    more = more if isinstance(more, dict) else {}
    check("this add-on is marked live in the shared add-on list", more.get("self_live") is True, more.get("self_slug"))
    check("settings page lists every other live add-on, in order",
          bool(more.get("names")) and more.get("names") == more.get("expected"), (more.get("names"), more.get("expected")))
    check("it leaves out itself and add-ons still in review",
          bool(more.get("names")) and not set(more["names"]) & set(more.get("left_out") or []), more.get("left_out"))
    check("each listed add-on links to its AMO page in a new tab",
          bool(more.get("hrefs")) and all(h.startswith("https://addons.mozilla.org/firefox/addon/") for h in more["hrefs"])
          and more.get("newTab") is True, more.get("hrefs"))
    check("rate link opens this add-on's own AMO page",
          bool(more.get("self_slug")) and more.get("rate") == "https://addons.mozilla.org/firefox/addon/%s/" % more.get("self_slug")
          and more.get("rateNewTab") is True, more.get("rate"))
    check("see-all link opens the author's AMO page",
          more.get("all") == "https://addons.mozilla.org/firefox/user/20013808/", more.get("all"))
    check("list skips itself and unreleased add-ons, and desktop-only ones on Android",
          more.get("desktopPick") == ["a", "b"] and more.get("androidPick") == ["b"],
          (more.get("desktopPick"), more.get("androidPick")))


def check_milestone_card(api):
    """The shared thank-you card, driven directly on the extension page that is open now:
    the first card a user ever gets asks for a rating, later ones for a tip. Leaves storage as it found it."""
    out = api("""
      const m = await import('/shared/support.js');
      const lists = await import('/shared/more-addons.js');
      const self = lists.ADDONS.find((a) => a.id === browser.runtime.id);
      const KEY = 'supportNudge';
      const saved = (await browser.storage.local.get(KEY))[KEY];
      const box = document.createElement('div');
      document.body.append(box);
      box.addEventListener('click', (e) => e.preventDefault(), true);  // a test click must not open AMO or Ko-fi
      const fact = (n) => `Fact ${n}.`;
      const stored = async () => (await browser.storage.local.get(KEY))[KEY];
      const settle = async (pred) => {
        for (let i = 0; i < 60; i++) {
          const s = await stored();
          if (s && pred(s)) return s;
          await new Promise((r) => setTimeout(r, 50));
        }
        return (await stored()) || null;
      };
      const snap = () => {
        const rate = box.querySelector('a[data-rate-ask]');
        const tip = box.querySelector('a[data-support]');
        return {
          text: box.querySelector('p') ? box.querySelector('p').textContent : '',
          rate: rate ? rate.href : null, rateLabel: rate ? rate.textContent.trim() : null,
          rateNewTab: rate ? rate.target === '_blank' && rate.rel === 'noopener' : null,
          tip: tip ? tip.href : null,
          buttons: [...box.querySelectorAll('button')].map((b) => b.textContent),
        };
      };
      const out = { slug: self ? self.slug : null, name: self ? self.name : null };
      try {
        await browser.storage.local.remove(KEY);
        out.early = await m.maybeShowMilestone(box, 4, [5, 50], fact);
        out.shown1 = await m.maybeShowMilestone(box, 5, [5, 50], fact);
        out.first = snap();
        box.querySelectorAll('button')[0].click();  // Not now
        out.after1 = await settle((s) => (s.seen || []).includes(5));
        out.hidden1 = box.hidden;
        out.again = await m.maybeShowMilestone(box, 5, [5, 50], fact);
        out.shown2 = await m.maybeShowMilestone(box, 50, [5, 50], fact);
        out.second = snap();
        box.querySelectorAll('button')[1].click();  // Don't ask again
        out.after2 = await settle((s) => s.optOut === true);
        out.afterOptOut = await m.maybeShowMilestone(box, 500, [5, 50, 500], fact);
        // Someone who saw a tip card under an older version: no rating ask recorded yet.
        await browser.storage.local.set({ [KEY]: { seen: [5], optOut: false } });
        out.shown3 = await m.maybeShowMilestone(box, 50, [5, 50], fact);
        out.third = snap();
        const link = box.querySelector('a[data-rate-ask]');
        if (link) link.click();
        out.after3 = await settle((s) => s.rateAsked === true && (s.seen || []).includes(50));
      } finally {
        if (saved === undefined) await browser.storage.local.remove(KEY);
        else await browser.storage.local.set({ [KEY]: saved });
        box.remove();
      }
      return out;
    """)
    out = out if isinstance(out, dict) else {"error": out}
    amo = "https://addons.mozilla.org/firefox/addon/%s/" % out.get("slug")
    first, second, third = (out.get(k) or {} for k in ("first", "second", "third"))
    check("thank-you card: nothing before the first milestone", out.get("early") is False, out.get("error") or out.get("early"))
    check("thank-you card: the first one a user ever gets asks for a rating, not a tip",
          out.get("shown1") is True and bool(out.get("slug")) and first.get("rate") == amo and first.get("rateNewTab") is True
          and first.get("tip") is None and first.get("rateLabel") == "\u2605 Rate %s" % out.get("name")
          and first.get("text") == "Fact 5. It's free, with no ads and no tracking. If it's useful to you, a rating on Firefox Add-ons helps other people find it."
          and first.get("buttons") == ["Not now", "Don't ask again"], first)
    check("thank-you card: 'Not now' closes it and that milestone never comes back",
          out.get("hidden1") is True and 5 in ((out.get("after1") or {}).get("seen") or [])
          and (out.get("after1") or {}).get("rateAsked") is True and out.get("again") is False, (out.get("after1"), out.get("again")))
    check("thank-you card: the next milestone asks for a tip on Ko-fi",
          out.get("shown2") is True and second.get("tip") == "https://ko-fi.com/carcer7378" and second.get("rate") is None
          and second.get("text") == "Fact 50. It's free, with no ads and no tracking. If that's worth a coffee, tips keep it maintained.", second)
    check("thank-you card: 'Don't ask again' is final",
          (out.get("after2") or {}).get("optOut") is True and out.get("afterOptOut") is False, (out.get("after2"), out.get("afterOptOut")))
    check("thank-you card: someone who saw a tip card under an older version is asked to rate once",
          out.get("shown3") is True and third.get("rate") == amo and third.get("tip") is None
          and (out.get("after3") or {}).get("rateAsked") is True and 50 in ((out.get("after3") or {}).get("seen") or []), (third, out.get("after3")))


def check_formats(fx):
    """The maths behind the newer copy formats, run on the settings page that is open now and held
    against things that are not the add-on's own code: Python's colorsys for HSV, and Firefox's
    own color engine for OKLCH (its conversion of the same color, and a canvas that paints the
    copied text and has the pixel read back)."""
    out = fx.api(r"""
      const C = globalThis.PipetteColor;
      const steps = [0, 1, 2, 3, 5, 8, 13, 21, 34, 55, 89, 128, 144, 200, 233, 252, 254, 255];
      const colors = [];
      for (const r of steps) for (const g of steps) for (const b of steps) colors.push({r, g, b});

      // Firefox's own numbers for the same color.
      const el = document.createElement('i');
      document.body.append(el);
      let apart = 0, compared = 0;
      for (let i = 0; i < colors.length; i += 7) {
        const hex = C.toHex(colors[i]);
        el.style.color = `color-mix(in oklch, ${hex}, ${hex})`;
        const m = /^oklch\(([\d.e-]+) ([\d.e-]+) ([\d.e-]+|none)\)$/.exec(getComputedStyle(el).color);
        if (!m) { apart = 9; break; }
        const k = C.toOklch(colors[i]);
        let dh = m[3] === 'none' ? 0 : Math.abs(k.h - +m[3]);
        if (dh > 180) dh = 360 - dh;
        // The hue difference as a distance, so that the meaningless hue of a gray does not count.
        apart = Math.max(apart, Math.abs(k.l - +m[1]), Math.abs(k.c - +m[2]), dh * Math.PI / 180 * k.c);
        compared++;
      }
      el.remove();

      // Paint every color from a text and read the pixel back.
      const cv = Object.assign(document.createElement('canvas'), {width: 256, height: 256});
      const g2 = cv.getContext('2d', {willReadFrequently: true});
      const paint = (texts) => {
        g2.clearRect(0, 0, 256, 256);
        texts.forEach((t, i) => { g2.fillStyle = '#000'; g2.fillStyle = t; g2.fillRect(i % 256, i >> 8, 1, 1); });
        const px = g2.getImageData(0, 0, 256, 256).data;
        const wrong = [];
        colors.forEach((c, i) => {
          if (px[i * 4] !== c.r || px[i * 4 + 1] !== c.g || px[i * 4 + 2] !== c.b) {
            wrong.push(`${C.toHex(c)} ${texts[i]} -> ${px[i * 4]},${px[i * 4 + 1]},${px[i * 4 + 2]}`);
          }
        });
        return wrong;
      };
      const texts = colors.map((c) => C.format(c, 'oklch'));
      // The same numbers the way they are usually rounded: one decimal, three, one.
      const short = colors.map((c) => {
        const k = C.toOklch(c), ch = +k.c.toFixed(3);
        return `oklch(${+(k.l * 100).toFixed(1)}% ${ch} ${ch ? +k.h.toFixed(1) % 360 : 0})`;
      });
      const wrong = paint(texts), wrongShort = paint(short);
      return {
        n: colors.length, apart, compared, wrong: wrong.length, wrongEx: wrong.slice(0, 3), wrongShort: wrongShort.length,
        shape: texts.every((t) => /^oklch\(\d+(\.\d+)?% \d+(\.\d+)? \d+(\.\d+)?\)$/.test(t)),
        longest: Math.max(...texts.map((t) => t.length)),
        asShort: texts.filter((t, i) => t === short[i]).length,
        hsv: colors.filter((c, i) => i % 5 === 0).map((c) => [c.r, c.g, c.b, C.toHsv(c)]),
        named: ['#000000', '#FFFFFF', '#808080', '#3B82F6', '#00B8C1'].map((h) => [C.format(h, 'hsv'), C.format(h, 'oklch')]),
        vars: [C.format('#3B82F6', 'var'), C.format('#3B82F6', 'var', {lowercase: true}),
               C.format('#3B82F6', 'var', {varName: 'brand', varFormat: 'oklch'}),
               C.format('#3B82F6', 'var', {varName: 'x', varFormat: 'hsv'})],
        names: ['--brand', '  my color ', 'a.b{c};d', '', null, '1st', '---', 'x'.repeat(60)].map(C.cleanVarName),
        junk: C.cleanSettings({format: 'cmyk', lowercase: 1, varName: 7, varFormat: 'hsv'}),
        none: C.cleanSettings(undefined),
        old: C.cleanSettings({format: 'hsl', lowercase: true}),
      };
    """)
    out = out if isinstance(out, dict) else {"error": out}

    off = []
    for r, g, b, k in out.get("hsv") or []:
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        dh = abs(k["h"] - h * 360) % 360
        ints = all(isinstance(k[x], int) for x in "hsv") and 0 <= k["h"] <= 359 and 0 <= k["s"] <= 100 and 0 <= k["v"] <= 100
        if not ints or min(dh, 360 - dh) > 0.5001 or abs(k["s"] - s * 100) > 0.5001 or abs(k["v"] - v * 100) > 0.5001:
            off.append((r, g, b, k))
    check("HSV is Python's own conversion of the same color, rounded to whole numbers",
          len(out.get("hsv") or []) > 1000 and not off, out.get("error") or (len(out.get("hsv") or []), off[:3]))
    check("OKLCH numbers agree with what Firefox itself computes for the color",
          out.get("compared", 0) > 800 and out.get("apart", 9) < 1e-5, (out.get("compared"), out.get("apart")))
    check("every oklch() text, painted by Firefox, is the very color it was made from",
          out.get("n", 0) > 5000 and out.get("wrong") == 0 and out.get("shape") is True, (out.get("n"), out.get("wrong"), out.get("wrongEx")))
    check("rounded the usual way a good part of them would not be, hence the extra decimals for those",
          out.get("wrongShort", 0) > 500, out.get("wrongShort"))
    check("colors that survive the usual rounding keep it, and no text is longer than 30 characters",
          out.get("asShort", 0) > 1000 and out.get("longest", 99) <= 30, (out.get("asShort"), out.get("longest")))
    check("black, white, gray, a blue and a color that needs more decimals read as expected",
          out.get("named") == [["hsv(0, 0%, 0%)", "oklch(0% 0 0)"], ["hsv(0, 0%, 100%)", "oklch(100% 0 0)"],
                               ["hsv(0, 0%, 50%)", "oklch(60% 0 0)"], ["hsv(217, 76%, 96%)", "oklch(62.3% 0.188 259.8)"],
                               ["hsv(183, 100%, 76%)", "oklch(71.186% 0.12105 201.017)"]], out.get("named"))
    check("CSS variable line: name, value format and lower case are followed; HSV is not a value CSS knows",
          out.get("vars") == ["--color: #3B82F6;", "--color: #3b82f6;", "--brand: oklch(62.3% 0.188 259.8);", "--x: #3B82F6;"],
          out.get("vars"))
    check("variable names are tidied: no dashes in front, no spaces or punctuation, 40 characters at most",
          out.get("names") == ["brand", "my-color", "abcd", "color", "color", "1st", "color", "x" * 40], out.get("names"))
    check("settings from an older version, or damaged ones, come out whole",
          out.get("junk") == {"format": "hex", "lowercase": True, "varName": "7", "varFormat": "hex"}
          and out.get("none") == {"format": "hex", "lowercase": False, "varName": "color", "varFormat": "hex"}
          and out.get("old") == {"format": "hsl", "lowercase": True, "varName": "color", "varFormat": "hex"},
          (out.get("junk"), out.get("none"), out.get("old")))


def check_popup_room(fx, tab_id):
    """Firefox shows a popup up to 600px tall and scrolls the rest. With a full history, the
    contrast check and all six formats showing, this one has to fit. Leaves storage as it found it."""
    d = fx.d
    saved = fx.api("return await browser.storage.local.get(['history', 'contrast', 'settings']);")
    colors = ["#%02X%02X%02X" % (i * 8 + 3, 255 - i * 7, i * 5 + 40) for i in range(30)]
    colors[0] = "#00B8C1"  # one of the few colors whose oklch() text is as long as it gets
    long_name = "a-rather-long-name-for-one-single-color"

    def measure(settings):
        fx.api(f"await browser.storage.local.set({{history: {json.dumps(colors)}, contrast: {{fg: null, bg: null}},"
               f" settings: {json.dumps(settings)}}}); return true;")
        d.get(f"{EXT}/popup/popup.html?tab={tab_id}")
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#history .swatch")) == 30, 5)
        time.sleep(0.4)
        return d.execute_script("""
          const sw = [...document.querySelectorAll('#history .swatch')].map((s) => s.getBoundingClientRect());
          const seg = [...document.querySelectorAll('#format button')].map((b) => Math.round(b.getBoundingClientRect().top));
          const rows = {};
          for (const r of document.querySelectorAll('.value')) {
            const v = r.querySelector('.v');
            rows[r.dataset.format] = {text: v.textContent, cut: v.scrollWidth > v.clientWidth, title: r.title};
          }
          return {width: document.body.offsetWidth, height: document.body.offsetHeight,
                  wide: document.documentElement.scrollWidth > document.documentElement.clientWidth,
                  contrast: !document.getElementById('contrastSection').hidden && !document.getElementById('sample').hidden,
                  pitch: Math.min(sw[1].left - sw[0].left, sw[15].top - sw[0].top), swatchRows: new Set(sw.map((r) => Math.round(r.top))).size,
                  segOneLine: new Set(seg).size === 1 && seg.length === 6, rows};""")

    try:
        m = measure({"format": "hex", "lowercase": False})
        check("popup with 30 colors, the contrast check and six formats fits in Firefox's 600px",
              m["height"] <= 600 and m["contrast"] is True and len(m["rows"]) == 6, (m["width"], m["height"]))
        check("none of the six values is cut short, the longest oklch() text included",
              m["rows"]["oklch"]["text"] == "oklch(71.186% 0.12105 201.017)" and not any(r["cut"] for r in m["rows"].values())
              and m["wide"] is False, {k: (r["text"], r["cut"]) for k, r in m["rows"].items()})
        check("the 30 colors take two rows, each swatch still a 24px target with its gap",
              m["swatchRows"] == 2 and m["pitch"] >= 24, (m["swatchRows"], m["pitch"]))
        check("the format switch stays on one line", m["segOneLine"] is True)

        m = measure({"format": "var", "lowercase": False, "varName": long_name, "varFormat": "oklch"})
        line = f"--{long_name}: oklch(71.186% 0.12105 201.017);"
        var = m["rows"]["var"]
        check("a long variable line is cut in its row, not allowed to stretch the popup",
              var["cut"] is True and var["text"] == line and m["width"] == 384 and m["wide"] is False and m["height"] <= 600,
              (var, m["width"], m["height"]))
        check("the row's tooltip has it in full", var["title"] == "Copy " + line, var["title"])
        fx.clear_clipboard()
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '.value[data-format="var"]').click()
        check("and so does the clipboard", wait(lambda: fx.clipboard() == line, 3), fx.clipboard())
    finally:
        saved = saved if isinstance(saved, dict) else {}
        fx.api(f"await browser.storage.local.set({{history: {json.dumps(saved.get('history') or [])},"
               f" contrast: {json.dumps(saved.get('contrast') or {'fg': None, 'bg': None})},"
               f" settings: {json.dumps(saved.get('settings') or {'format': 'hex', 'lowercase': False})}}}); return true;")
        fx.to_ext()
        d.get(f"{EXT}/popup/popup.html?tab={tab_id}")
        wait(lambda: d.find_element(By.ID, "empty").is_displayed(), 3)


def main():
    os.environ.setdefault("SE_AVOID_STATS", "true")  # Selenium Manager: no usage ping
    zips = sorted((ROOT / "dist").glob("*.zip"), key=lambda p: p.stat().st_mtime)
    if not zips:
        sys.exit("build first: python tools/release.py build")
    names = [a for a in sys.argv[1:] if a in SESSIONS] or list(SESSIONS)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    # Install the *built zip*, extracted, by path. Handing geckodriver the zip
    # itself installs from a temp copy it deletes, and scripts then fail to load.
    unpacked = Path(tempfile.mkdtemp(prefix="pipette-e2e-"))
    try:
        with zipfile.ZipFile(zips[-1]) as z:
            z.extractall(unpacked)
        for name in names:
            print(f"--- {name}", flush=True)
            try:
                SESSIONS[name](unpacked)
            except Exception as e:  # noqa: BLE001
                check(f"{name}: session ran to the end", False, repr(e)[:300])
    finally:
        httpd.shutdown()
        shutil.rmtree(unpacked, ignore_errors=True)
        failed = [n for n, ok in results if not ok]
        print(f"\n{len(results) - len(failed)}/{len(results)} passed")
        if failed:
            print("FAILED: " + ", ".join(failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
