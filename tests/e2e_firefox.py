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
from selenium.webdriver.support.ui import Select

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
        self.downloads = Path(tempfile.mkdtemp(prefix="pipette-dl-"))  # where exported palettes land
        opts.set_preference("browser.download.folderList", 2)
        opts.set_preference("browser.download.dir", str(self.downloads))
        opts.set_preference("browser.download.useDownloadDir", True)
        opts.set_preference("browser.download.alwaysOpenPanel", False)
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
        shutil.rmtree(self.downloads, ignore_errors=True)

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

    def in_popup(self, code):
        """Run code inside the real popup panel (its window is `content`) and hand back what it returns."""
        self.to_page()
        with self.d.context("chrome"):
            return self.d.execute_async_script("""
              const done = arguments[arguments.length - 1];
              const b = document.querySelector("browser.webextension-popup-browser");
              if (!b) return done("no popup");
              const mm = b.messageManager;
              const name = "pipette-test-" + Math.random();
              mm.addMessageListener(name, function once(m) { mm.removeMessageListener(name, once); done(m.data); });
              mm.loadFrameScript("data:," + encodeURIComponent(
                "sendAsyncMessage(" + JSON.stringify(name) + ", (() => { try { " + arguments[0] + " } catch (e) { return 'ERR ' + e; } })());"), false);
            """, code)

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
              and not d.find_element(By.ID, "swatches").is_displayed())
        check("the list under it is on History, with This page and Palettes next to it",
              [(b.text, b.get_attribute("aria-selected")) for b in d.find_elements(By.CSS_SELECTOR, "#tabs button")]
              == [("HISTORY", "true"), ("THIS PAGE", "false"), ("PALETTES", "false")]
              and d.find_element(By.ID, "listNote").text == "Colors you pick are kept here."
              and not d.find_element(By.ID, "clear").is_displayed() and not d.find_element(By.ID, "saveWrap").is_displayed(),
              [(b.text, b.get_attribute("aria-selected")) for b in d.find_elements(By.CSS_SELECTOR, "#tabs button")])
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
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#swatches .swatch")) == len(hist))
        sw = d.find_elements(By.CSS_SELECTOR, "#swatches .swatch")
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
        d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#10B981"]').click()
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
        d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#123456"]').click()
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
        d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#123456"]').click()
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

        # ---- the colors a page uses, and named palettes
        check_page_colors(fx)
        check_palettes(fx, fx.downloads)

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
        d.find_element(By.ID, "tabPage").click()
        check("and so does its 'This page' list",
              wait(lambda: d.find_element(By.ID, "listNote").text
                   == "Firefox doesn't let add-ons read this page. Open a regular website and try again.", 4) is True
              and not d.find_element(By.ID, "swatches").is_displayed(), d.find_element(By.ID, "listNote").text)
        fx.to_ext()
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
        if prefs.get("privacy.resistFingerprinting"):
            scan_exact(fx, tag)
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
        scan_exact(fx, "fpp")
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


SCAN = f"http://{HOST}/scan-page.html"
# Every color tests/scan-page.html puts on screen, the mixed ones as they look...
SCAN_COLORS = {
    "#FFFFFF", "#222222", "#0B5FFF", "#85AFFF", "#F0F0F0", "#D9480F", "#787878", "#C0C0C0", "#FFCCCC", "#7B2CBF",
    "#3B82F6", "#3300CC", "#112233", "#445566", "#F72585", "#4CC9F0", "#005F73", "#9D0208", "#FFBA08", "#E63946",
    "#1D3557", "#2A9D8F", "#E9C46A", "#6A4C93", "#FFF8E7",
}
# ...and those that are in its source but never drawn, or belong to another site's frame.
SCAN_ABSENT = {"#FF00FF", "#00FFFF", "#ABCDEF", "#FF1493", "#BADA55", "#AAAAAA", "#00FF7F", "#A1B2C3", "#C3B2A1", "#663399", "#FFD700"}


def grant(fx):
    """Click the real toolbar button on the page tab (that is what lets Pipette in), then close the popup again."""
    ok = None
    for _ in range(3):
        fx.click_toolbar_button()
        wait(fx.popup_panel, 5)
        ok = wait(fx.has_active_tab, 3)
        time.sleep(0.5)
        fx.close_popup_panel()
        wait(lambda: fx.popup_panel() is None, 3)
        time.sleep(0.3)
        if ok is True:
            break
    return ok is True


def page_colors(fx):
    """Ask for the page's colors the way the popup does."""
    tab_id = fx.page_tab_id()
    return fx.api(f"return await browser.runtime.sendMessage({{type: 'pipette:scan', tabId: {tab_id}}});")


def open_popup(fx, tab_id):
    d = fx.d
    fx.to_ext()
    d.get(f"{EXT}/popup/popup.html?tab={tab_id}")
    wait(lambda: d.execute_script("return !!document.querySelector('#tabs [aria-selected=\"true\"]')"), 5)
    time.sleep(0.3)


def shown(fx):
    fx.to_ext()
    return fx.d.execute_script("return [...document.querySelectorAll('#swatches .swatch')].map((s) => s.dataset.hex);")


def toast_text(fx):
    fx.to_ext()
    return fx.d.execute_script("return document.getElementById('toast').textContent;")


def tab_on(fx):
    fx.to_ext()
    return fx.d.execute_script("return document.querySelector('#tabs [aria-selected=\"true\"]').dataset.list;")


def save_to(fx, value):
    fx.to_ext()
    Select(fx.d.find_element(By.ID, "saveTo")).select_by_value(value)


def scan_exact(fx, tag):
    """The page-color list under a protection that makes canvases lie: one of its colors goes through a canvas."""
    fx.to_page()
    fx.d.get(SCAN)
    wait(lambda: fx.js("return document.getElementById('same').contentDocument.readyState === 'complete';"), 5)
    time.sleep(0.4)
    ok = grant(fx)
    res = page_colors(fx)
    got = {c["hex"] for c in res.get("colors", [])} if isinstance(res, dict) else set()
    check(f"{tag}: the colors of a page are read exactly, the oklch() one included",
          ok and got == SCAN_COLORS, (ok, sorted(got ^ SCAN_COLORS), res if not got else ""))


def check_page_colors(fx):
    """The popup's "This page" list: the colors a page's styles use."""
    d = fx.d
    fx.to_page()
    d.get(SCAN)
    wait(lambda: fx.js("return document.getElementById('same').contentDocument.readyState === 'complete' && !!document.getElementById('other').src;"), 5)
    time.sleep(0.6)
    picks = fx.picks()
    history = fx.store().get("history") or []
    # The settings page hears the popup's requests too: count the ones that ask for a page's colors.
    fx.to_ext()
    d.get(f"{EXT}/options/options.html")
    d.execute_script("window.scans = 0; browser.runtime.onMessage.addListener((m) => { if (m && m.type === 'pipette:scan') window.scans++; });")
    fx.js("""window.seenChanges = 0;
             new MutationObserver((l) => { window.seenChanges += l.length; })
               .observe(document, {subtree: true, childList: true, attributes: true, characterData: true});""")
    check("page colors: no access to the page before the toolbar button is clicked", fx.has_active_tab() is False)

    # ---- the real popup panel
    fx.click_toolbar_button()
    wait(fx.popup_panel, 5)
    wait(fx.has_active_tab, 3)
    time.sleep(0.8)
    first = fx.in_popup("const d = content.document;"
                        "return [d.querySelector('#tabs [aria-selected=\"true\"]').dataset.list, d.querySelectorAll('#swatches .swatch').length];")
    fx.to_ext()
    check("the popup opens on the history and asks nothing about the page by itself",
          first == ["history", len(history)] and d.execute_script("return window.scans") == 0, (first, len(history)))
    fx.in_popup("content.document.getElementById('tabPage').click(); return true;")
    got = wait(lambda: (lambda v: v if isinstance(v, list) and v else None)(
        fx.in_popup("return [...content.document.querySelectorAll('#swatches .swatch')].map((s) => s.dataset.hex);")), 6)
    check("real popup: 'This page' lists the colors of the page behind it",
          isinstance(got, list) and set(got) == SCAN_COLORS, sorted(set(got or []) ^ SCAN_COLORS))
    fx.to_ext()
    check("and that was the one request for them", d.execute_script("return window.scans") == 1, d.execute_script("return window.scans"))
    fx.close_popup_panel()
    wait(lambda: fx.popup_panel() is None, 3)

    # ---- what is found, and what is left out
    tab_id = fx.page_tab_id()
    res = page_colors(fx)
    colors = res.get("colors", []) if isinstance(res, dict) else []
    by = {c["hex"]: c for c in colors}
    check("every color the page draws is found, and no other", set(by) == SCAN_COLORS and res.get("total") == len(SCAN_COLORS),
          (sorted(set(by) ^ SCAN_COLORS), res.get("total") if isinstance(res, dict) else res))
    check("hidden and never-drawn elements, templates of an icon sheet and a checkbox's text color are left out",
          not (set(by) & SCAN_ABSENT), sorted(set(by) & SCAN_ABSENT))
    check("a frame from another site is not read, a frame of the same site is",
          "#663399" not in by and "#FFD700" not in by and by.get("#6A4C93", {}).get("text") == 1 and by.get("#FFF8E7", {}).get("bg") == 2,
          (by.get("#6A4C93"), by.get("#FFF8E7")))
    check("see-through colors are given as they look: on the background behind them, and faded by opacity",
          {"#787878", "#C0C0C0", "#FFCCCC", "#85AFFF"} <= set(by) and "#000000" not in by and "#FF0000" not in by)
    check("oklch() and color-mix() come out as the color Firefox paints", "#3B82F6" in by and "#3300CC" in by)
    check("text in open and in closed shadow roots is found", by.get("#2A9D8F", {}).get("text") == 1 and by.get("#E9C46A", {}).get("text") == 1)
    check("gradient stops count as backgrounds; text made see-through for a gradient is not a text color",
          by.get("#F72585", {}).get("bg") == 1 and by.get("#4CC9F0", {}).get("bg") == 1 and by.get("#112233", {}).get("bg") == 1 and "#AAAAAA" not in by)
    check("uses are counted by kind",
          by.get("#9D0208") == {"hex": "#9D0208", "text": 3, "bg": 0, "border": 1, "shape": 0}
          and by.get("#FFBA08", {}).get("bg") == 2 and by.get("#E63946", {}).get("shape") == 2 and by.get("#1D3557", {}).get("shape") == 1
          and by.get("#D9480F", {}).get("border") == 1 and by.get("#005F73", {}).get("text") == 1, by.get("#9D0208"))
    order = [c["hex"] for c in colors]
    check("the list is ordered by how much of the page a color covers: the page background first, thin lines late",
          order[:1] == ["#FFFFFF"] and order.index("#0B5FFF") < order.index("#D9480F") and order.index("#222222") < order.index("#C0C0C0"),
          order[:8])
    check("the address is only used for a name to suggest", res.get("host") == "127.0.0.1", res.get("host") if isinstance(res, dict) else res)
    check("reading changed nothing on the page", fx.js("return window.seenChanges") == 0, fx.js("return window.seenChanges"))

    # ---- in the popup
    open_popup(fx, tab_id)
    d.find_element(By.ID, "tabPage").click()
    wait(lambda: len(shown(fx)) == len(SCAN_COLORS), 6)
    check("popup: the swatches are the page's colors, in that order", shown(fx) == order, shown(fx)[:6])
    titles = {s.get_attribute("data-hex"): s.get_attribute("title") for s in d.find_elements(By.CSS_SELECTOR, "#swatches .swatch")}
    dot = "·"
    check("each swatch says how the page uses its color",
          titles.get("#9D0208") == f"#9D0208 {dot} 3 texts, 1 border" and titles.get("#FFBA08") == f"#FFBA08 {dot} 2 backgrounds"
          and titles.get("#E63946") == f"#E63946 {dot} 2 shapes" and titles.get("#2A9D8F") == f"#2A9D8F {dot} 1 text",
          (titles.get("#9D0208"), titles.get("#E63946")))
    check("no note and no cut-off message for a page of 25 colors",
          not d.find_element(By.ID, "listNote").is_displayed() and "most used" not in toast_text(fx), toast_text(fx))
    fx.clear_clipboard()
    fx.to_ext()
    d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#0B5FFF"]').click()
    check("clicking one copies it", wait(lambda: fx.clipboard() == "#0B5FFF", 3), fx.clipboard())
    fx.to_ext()
    check("and puts it in the big card, without adding it to the history",
          d.find_element(By.CSS_SELECTOR, '.value[data-format="rgb"] .v').text == "rgb(11, 95, 255)"
          and d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#0B5FFF"]').get_attribute("aria-pressed") == "true"
          and fx.picks() == picks and (fx.store().get("history") or []) == history)

    # ---- the page's colors as a palette
    fx.to_ext()
    groups = d.execute_script("return [...document.querySelectorAll('#saveTo optgroup')].map((g) => [g.label, [...g.children].map((o) => o.value)]);")
    check("'Save to palette' offers the selected color and the whole list",
          groups == [["Add #0B5FFF to", ["one:new"]], ["Add all 25 colors listed here to", ["all:new"]]], groups)
    save_to(fx, "all:new")
    name = wait(lambda: (lambda e: e if e.is_displayed() else None)(d.find_element(By.ID, "paletteName")), 3)
    check("a new palette of a page's colors is named after the site, ready to be changed",
          bool(name) and name.get_attribute("value") == "127.0.0.1" and d.switch_to.active_element.get_attribute("id") == "paletteName"
          and not d.find_element(By.ID, "listHead").is_displayed(), name.get_attribute("value") if name else None)
    name.send_keys("Scan page", Keys.ENTER)  # the suggestion is selected, so typing replaces it
    made = wait(lambda: next((p for p in fx.store().get("palettes") or [] if p["name"] == "Scan page"), None), 4)
    check("saving it keeps all 25 colors in the page's order", bool(made) and made["colors"] == order, made)
    check("and the popup shows the new palette", tab_on(fx) == "palettes" and shown(fx) == order
          and toast_text(fx) == '✓ Saved "Scan page" with 25 colors', (tab_on(fx), toast_text(fx)))

    # ---- a second click reads the page again
    fx.js("document.querySelector('body > p').style.color = '#0A0B0C';")
    fx.to_ext()
    d.find_element(By.ID, "tabPage").click()
    wait(lambda: len(shown(fx)) == len(SCAN_COLORS), 6)
    fx.to_ext()
    d.find_element(By.ID, "tabPage").click()
    again = wait(lambda: (lambda s: s if "#0A0B0C" in s else None)(shown(fx)), 6)
    check("a second click on 'This page' reads the page again", bool(again) and "#222222" not in again, again and again[:5])

    # ---- more colors than fit
    fx.to_page()
    d.get(SCAN + "?many=1")
    time.sleep(0.6)
    check("a new page needs a new click on the toolbar button", fx.has_active_tab() is False and grant(fx))
    total = page_colors(fx).get("total")
    open_popup(fx, tab_id)
    d.find_element(By.ID, "tabPage").click()
    wait(lambda: len(shown(fx)) == 30, 6)
    many = shown(fx)
    check("a page with more colors shows the 30 that cover most, and says so",
          len(many) == 30 and total == 65 and toast_text(fx) == "65 colors here, the 30 most used are shown", (len(many), total, toast_text(fx)))
    pid = made["id"] if made else "none"
    fresh = [c for c in many if c not in order]
    save_to(fx, f"all:{pid}")
    full = wait(lambda: (lambda p: p if p and len(p["colors"]) == 30 else None)(
        next((p for p in fx.store().get("palettes") or [] if p["id"] == pid), None)), 4)
    check("a list added to a palette brings only the colors it does not have yet",
          len(fresh) == 5 and bool(full) and full["colors"] == order + fresh and toast_text(fx) == '✓ Added 5 colors to "Scan page"',
          (toast_text(fx), len(fresh)))
    # A palette with room for two more.
    almost = ["#A0%02X%02X" % (i, 255 - i) for i in range(28)]
    fx.api("const g = await browser.storage.local.get({palettes: []});"
           f"g.palettes.push({{id: 'almost', name: 'Almost', colors: {json.dumps(almost)}}}); await browser.storage.local.set(g); return true;")
    wait(lambda: fx.d.execute_script("return [...document.querySelectorAll('#saveTo option')].some((o) => o.value === 'all:almost');"), 3)
    save_to(fx, "all:almost")
    topped = wait(lambda: (lambda p: p if p and len(p["colors"]) == 30 else None)(
        next((p for p in fx.store().get("palettes") or [] if p["id"] == "almost"), None)), 4)
    check("a palette stops at 30 colors, and the popup says how many did not fit",
          bool(topped) and topped["colors"] == almost + many[:2] and toast_text(fx) == '✓ Added 2, 28 did not fit in "Almost"', toast_text(fx))
    save_to(fx, "one:almost")
    check("a full palette says it is full",
          wait(lambda: toast_text(fx) == '"Almost" is full (30 colors)', 3) is True
          and len(next(p for p in fx.store()["palettes"] if p["id"] == "almost")["colors"]) == 30, toast_text(fx))

    # ---- a very large page: read up to a limit, and quickly
    fx.to_page()
    d.get(SCAN + "?big=30000")
    wait(lambda: fx.js("return document.getElementById('extra').children.length") == 30000, 15)
    grant(fx)
    open_popup(fx, tab_id)
    t0 = time.time()
    d.find_element(By.ID, "tabPage").click()
    wait(lambda: len(shown(fx)) == len(SCAN_COLORS), 8)
    took = time.time() - t0
    big = page_colors(fx)
    check("a page of 30,000 elements is read whole, in well under two seconds",
          set(shown(fx)) == SCAN_COLORS and took < 2.5 and big.get("partial") is False and big.get("elements", 0) > 30000 and big.get("ms", 9999) < 1500,
          (round(took, 2), big.get("elements"), big.get("ms"), big.get("partial")))
    fx.to_page()
    d.get(SCAN + "?big=130000")
    wait(lambda: fx.js("return document.getElementById('extra').children.length") == 130000, 30)
    grant(fx)
    open_popup(fx, tab_id)
    d.find_element(By.ID, "tabPage").click()
    wait(lambda: len(shown(fx)) > 0, 10)
    huge = page_colors(fx)
    check("a page beyond the limit is read as far as the limit goes, and the popup says so",
          huge.get("partial") is True and huge.get("elements", 0) <= 100000 and len(shown(fx)) > 0
          and toast_text(fx) == "A very large page: only its first part was read", (huge.get("elements"), huge.get("ms"), toast_text(fx)))

    # ---- a dark page without a background of its own
    fx.to_page()
    d.get(f"http://{HOST}/scan-dark.html")
    time.sleep(0.5)
    grant(fx)
    dark = page_colors(fx)
    under = fx.screen_pixel(600, 500)
    check("see-through text on Firefox's own dark page background is mixed with that background",
          under == "#1C1B22" and [c["hex"] for c in dark.get("colors", [])] == ["#49494E"], (under, dark.get("colors")))

    # Leave no palette behind.
    fx.api("await browser.storage.local.remove(['palettes', 'lastPalette']); return true;")


def check_palettes(fx, downloads):
    """Named palettes: made and used in the popup, edited, exported and imported on the settings page."""
    d = fx.d
    fx.to_page()
    d.get(BASE)
    tab_id = fx.page_tab_id()
    saved = fx.api("return await browser.storage.local.get(['history', 'contrast', 'palettes', 'lastPalette']);")
    hist = ["#3B82F6", "#10B981", "#F59E0B", "#123456"]
    fx.api(f"await browser.storage.local.set({{history: {json.dumps(hist)}, contrast: {{fg: null, bg: null}}}});"
           "await browser.storage.local.remove(['palettes', 'lastPalette']); return true;")

    def palettes():
        return fx.store().get("palettes") or []

    def named(name):
        return next((p for p in palettes() if p["name"] == name), None)

    try:
        # ---- popup: making palettes
        open_popup(fx, tab_id)
        d.find_element(By.ID, "tabPalettes").click()
        check("palettes: with none yet, the list explains how to make one",
              "No palettes yet" in d.find_element(By.ID, "listNote").text and not d.find_element(By.ID, "paletteWrap").is_displayed()
              and d.find_element(By.ID, "manage").is_displayed() and shown(fx) == [], d.find_element(By.ID, "listNote").text)
        d.find_element(By.ID, "tabHistory").click()
        groups = d.execute_script("return [...document.querySelectorAll('#saveTo optgroup')].map((g) => [g.label, [...g.children].map((o) => o.value)]);")
        check("the history offers to save the selected color, or all of it",
              groups == [["Add #3B82F6 to", ["one:new"]], ["Add all 4 colors listed here to", ["all:new"]]], groups)
        save_to(fx, "one:new")
        box = d.find_element(By.ID, "paletteName")
        check("a new palette asks for a name in place of the list's head, with one suggested",
              box.is_displayed() and box.get_attribute("value") == "Palette 1" and not d.find_element(By.ID, "listHead").is_displayed()
              and d.switch_to.active_element.get_attribute("id") == "paletteName", box.get_attribute("value"))
        box.send_keys(Keys.ESCAPE)
        check("Esc backs out of it and saves nothing",
              wait(lambda: not d.find_element(By.ID, "nameForm").is_displayed() and d.find_element(By.ID, "listHead").is_displayed(), 3) is True
              and palettes() == [])
        save_to(fx, "one:new")
        d.find_element(By.ID, "paletteName").send_keys("Brand", Keys.ENTER)
        brand = wait(lambda: named("Brand"), 4)
        check("Enter saves the palette with the selected color", bool(brand) and brand["colors"] == ["#3B82F6"] and len(palettes()) == 1, palettes())
        check("the popup then shows it, and says what it saved",
              tab_on(fx) == "palettes" and shown(fx) == ["#3B82F6"] and toast_text(fx) == '✓ Saved "Brand" with 1 color', (tab_on(fx), toast_text(fx)))
        bid = brand["id"] if brand else "none"

        fx.clear_clipboard()
        fx.to_ext()
        d.find_element(By.ID, "tabHistory").click()
        d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#10B981"]').click()
        opts = d.execute_script("return [...document.querySelectorAll('#saveTo optgroup')].map((g) => [...g.children].map((o) => o.textContent));")
        check("an existing palette is offered by name", opts == [["a new palette...", "Brand"], ["a new palette...", "Brand"]], opts)
        save_to(fx, f"one:{bid}")
        check("one color goes into an existing palette",
              wait(lambda: (named("Brand") or {}).get("colors") == ["#3B82F6", "#10B981"], 3) is True
              and toast_text(fx) == '✓ Added #10B981 to "Brand"', toast_text(fx))
        save_to(fx, f"one:{bid}")
        check("a color that is in it already is not added twice",
              wait(lambda: toast_text(fx) == 'Already in "Brand"', 3) is True and named("Brand")["colors"] == ["#3B82F6", "#10B981"], toast_text(fx))
        save_to(fx, "all:new")
        box = d.find_element(By.ID, "paletteName")
        check("the next suggested name is the next free number", box.get_attribute("value") == "Palette 2", box.get_attribute("value"))
        box.send_keys(Keys.ENTER)
        second = wait(lambda: named("Palette 2"), 4)
        check("the whole history becomes a palette, in the history's order", bool(second) and second["colors"] == hist, second)
        fx.to_ext()
        d.find_element(By.ID, "tabHistory").click()
        save_to(fx, f"all:{bid}")
        check("a list added to a palette only brings what is not in it yet",
              wait(lambda: (named("Brand") or {}).get("colors") == hist, 3) is True and toast_text(fx) == '✓ Added 2 colors to "Brand"',
              (toast_text(fx), named("Brand")))
        save_to(fx, f"all:{bid}")
        check("and says so when there is nothing left to add", wait(lambda: toast_text(fx) == 'All of them are in "Brand" already', 3), toast_text(fx))
        save_to(fx, "one:new")
        box = d.find_element(By.ID, "paletteName")
        box.send_keys("x" * 60, Keys.ENTER)
        check("a name is cut at 40 characters", wait(lambda: named("x" * 40), 4) is not None and not named("x" * 41), [p["name"] for p in palettes()])
        fx.to_ext()
        d.find_element(By.ID, "tabHistory").click()
        save_to(fx, "one:new")
        box = d.find_element(By.ID, "paletteName")
        box.send_keys(Keys.CONTROL, "a")
        box.send_keys(Keys.DELETE, Keys.ENTER)
        check("an empty name gets the next free number", wait(lambda: named("Palette 4"), 4) is not None, [p["name"] for p in palettes()])

        # ---- popup: looking at palettes
        fx.to_ext()
        names = d.execute_script("return [...document.getElementById('paletteSel').options].map((o) => o.textContent);")
        check("the Palettes list has a menu of all palettes", names == ["Brand", "Palette 2", "x" * 40, "Palette 4"], names)
        Select(d.find_element(By.ID, "paletteSel")).select_by_value(bid)
        check("choosing one shows its colors and is remembered",
              wait(lambda: shown(fx) == hist, 3) is True and wait(lambda: fx.store().get("lastPalette") == bid, 3) is True, shown(fx))
        fx.clear_clipboard()
        fx.to_ext()
        d.find_element(By.CSS_SELECTOR, '#swatches .swatch[data-hex="#F59E0B"]').click()
        check("a palette color is copied with a click", wait(lambda: fx.clipboard() == "#F59E0B", 3), fx.clipboard())
        fx.to_ext()
        check("and shown in the big card", d.find_element(By.CSS_SELECTOR, '.value[data-format="rgb"] .v').text == "rgb(245, 158, 11)")
        check("in the Palettes list there is 'Manage' instead of 'Save to palette' and 'Clear'",
              d.find_element(By.ID, "manage").is_displayed() and not d.find_element(By.ID, "saveWrap").is_displayed()
              and not d.find_element(By.ID, "clear").is_displayed())
        open_popup(fx, tab_id)
        check("a reopened popup starts on the history again", tab_on(fx) == "history" and shown(fx) == hist)
        d.find_element(By.ID, "tabPalettes").click()
        check("and its Palettes list shows the palette that was open last",
              shown(fx) == hist and d.execute_script("return document.getElementById('paletteSel').value") == bid)
        d.find_element(By.ID, "tabHistory").click()
        d.find_element(By.ID, "tabHistory").send_keys(Keys.ARROW_LEFT)
        check("the arrow keys walk the three lists and wrap around",
              tab_on(fx) == "palettes" and d.switch_to.active_element.get_attribute("id") == "tabPalettes", tab_on(fx))
        tabs_room = d.execute_script("""
          const t = [...document.querySelectorAll('#tabs button')].map((b) => b.getBoundingClientRect());
          const head = document.getElementById('listHead').getBoundingClientRect();
          return {oneLine: new Set(t.map((r) => Math.round(r.top))).size === 1, head: head.height,
                  wide: document.documentElement.scrollWidth > document.documentElement.clientWidth};""")
        check("the list's head stays one low line", tabs_room["oneLine"] and tabs_room["head"] <= 22 and tabs_room["wide"] is False, tabs_room)

        # ---- Manage: over to the settings page, at its palettes
        before = set(d.window_handles)
        fx.to_ext()
        d.find_element(By.ID, "manage").click()
        new = wait(lambda: next(iter(set(d.window_handles) - before), None), 5)
        check("'Manage' opens the settings page", bool(new))
        if new:
            d.switch_to.window(new)
            wait(lambda: d.execute_script("return document.querySelectorAll('#paletteList .palette').length") == 4, 5)
            at = wait(lambda: (lambda v: v if v["jump"] is None and (v["top"] < 200 or v["end"]) else None)(d.execute_async_script("""
              const done = arguments[arguments.length - 1];
              browser.storage.local.get({jump: null}).then((g) => done({
                jump: g.jump, top: document.getElementById('palettes').getBoundingClientRect().top, y: window.scrollY,
                end: window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2}));""")), 4)
            check("scrolled to its palettes", isinstance(at, dict) and at["y"] > 0 and d.current_url.endswith("/options/options.html"), at)
            d.close()
            d.switch_to.window(fx.ext)

        # ---- settings page: the list
        fx.to_ext()
        d.get(f"{EXT}/options/options.html")
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#paletteList .palette")) == 4, 5)

        def block(pid):
            fx.to_ext()
            return d.find_element(By.CSS_SELECTOR, f'#paletteList .palette[data-id="{pid}"]')

        def chips(pid):
            fx.to_ext()
            return d.execute_script("return [...document.querySelectorAll(arguments[0])].map((b) => b.dataset.hex);",
                                    f'#paletteList .palette[data-id="{pid}"] .pchip-copy')

        def msg():
            fx.to_ext()
            return d.find_element(By.ID, "paletteMsg").text

        listed = d.execute_script("""return [...document.querySelectorAll('#paletteList .palette')].map((p) =>
          [p.querySelector('.palette-name').value, p.querySelector('.palette-count').textContent]);""")
        check("settings: every palette with its name and how full it is",
              listed == [["Brand", "4 of 30"], ["Palette 2", "4 of 30"], ["x" * 40, "1 of 30"], ["Palette 4", "1 of 30"]]
              and not d.find_element(By.ID, "noPalettes").is_displayed(), listed)
        check("its colors in order, each with its HEX", chips(bid) == hist
              and [e.text for e in block(bid).find_elements(By.CSS_SELECTOR, ".pchip-copy span")] == hist)

        # rename
        box = block(bid).find_element(By.CSS_SELECTOR, ".palette-name")
        box.send_keys(Keys.CONTROL, "a")
        box.send_keys("Brand colors", Keys.ENTER)
        check("a palette is renamed in place", wait(lambda: named("Brand colors"), 3) is not None and not named("Brand"), [p["name"] for p in palettes()])
        box = block(bid).find_element(By.CSS_SELECTOR, ".palette-name")
        box.send_keys(Keys.CONTROL, "a")
        box.send_keys(Keys.DELETE, Keys.ENTER)
        time.sleep(0.5)
        check("an emptied name falls back to the name it had",
              named("Brand colors") is not None and block(bid).find_element(By.CSS_SELECTOR, ".palette-name").get_attribute("value") == "Brand colors")

        # remove and add colors
        block(bid).find_element(By.CSS_SELECTOR, '.pchip-copy[data-hex="#10B981"] + .pchip-x').click()
        check("the x takes one color out", wait(lambda: named("Brand colors")["colors"] == ["#3B82F6", "#F59E0B", "#123456"], 3), named("Brand colors"))
        add = block(bid).find_element(By.CSS_SELECTOR, ".palette-add input")
        add.send_keys("38f", Keys.ENTER)
        check("a color can be typed in as HEX, short form and without the # included",
              wait(lambda: named("Brand colors")["colors"] == ["#3B82F6", "#F59E0B", "#123456", "#3388FF"], 3), named("Brand colors"))
        fx.to_ext()
        at = d.switch_to.active_element
        check("and the cursor stays in the box for the next one",
              at.get_attribute("aria-label") == 'A color to add to "Brand colors", as HEX' and at.get_attribute("value") == "", at.get_attribute("aria-label"))
        at.send_keys("#3388ff", Keys.ENTER)
        check("a color that is in the palette already is not added twice",
              wait(lambda: "is in this palette already" in msg(), 3) is True and len(named("Brand colors")["colors"]) == 4, msg())
        add = block(bid).find_element(By.CSS_SELECTOR, ".palette-add input")
        add.send_keys(Keys.CONTROL, "a")
        add.send_keys("grass", Keys.ENTER)
        check("something that is no HEX color is refused with a hint",
              wait(lambda: '"grass" is not a HEX color' in msg(), 3) is True and len(named("Brand colors")["colors"]) == 4, msg())
        want = ["#3B82F6", "#F59E0B", "#123456", "#3388FF"]

        # copy
        fx.clear_clipboard()
        block(bid).find_element(By.CSS_SELECTOR, '.pchip-copy[data-hex="#F59E0B"]').click()
        check("settings: a click on a color copies it", wait(lambda: fx.clipboard() == "#F59E0B", 3), fx.clipboard())
        fx.to_ext()
        check("with the same kind of confirmation as in the popup",
              d.execute_script("const t = document.getElementById('toast'); return [t.textContent, t.classList.contains('show')];")
              == ["✓ Copied #F59E0B", True])
        fx.api("const g = await browser.storage.local.get('settings');"
               "await browser.storage.local.set({settings: {...g.settings, format: 'rgb', varName: 'ink', varFormat: 'hsl'}}); return true;")
        wait(lambda: block(bid).find_element(By.CSS_SELECTOR, '.pchip-copy[data-hex="#F59E0B"]').get_attribute("title") == "Copy rgb(245, 158, 11)", 3)
        block(bid).find_element(By.CSS_SELECTOR, '.pchip-copy[data-hex="#F59E0B"]').click()
        check("in the copy format that is set", wait(lambda: fx.clipboard() == "rgb(245, 158, 11)", 3), fx.clipboard())
        fx.clear_clipboard()
        Select(block(bid).find_element(By.CSS_SELECTOR, ".palette-out")).select_by_value("copy-list")
        text = wait(lambda: fx.clipboard(), 3) or ""
        check("'Copy as a list' gives one color per line, in that format",
              text.replace("\r\n", "\n") == "rgb(59, 130, 246)\nrgb(245, 158, 11)\nrgb(18, 52, 86)\nrgb(51, 136, 255)", text)
        fx.clear_clipboard()
        Select(block(bid).find_element(By.CSS_SELECTOR, ".palette-out")).select_by_value("copy-css")
        css = ("/* Brand colors */\n:root {\n  --brand-colors-1: hsl(217, 91%, 60%);\n  --brand-colors-2: hsl(38, 92%, 50%);\n"
               "  --brand-colors-3: hsl(210, 65%, 20%);\n  --brand-colors-4: hsl(215, 100%, 60%);\n}\n")
        text = wait(lambda: fx.clipboard(), 3) or ""
        check("'Copy as CSS variables' names them after the palette and writes them as the CSS variable format is set",
              text.replace("\r\n", "\n") == css, text)

        # files
        def saved_file(name):
            f = wait(lambda: (lambda p: p if p.exists() and p.stat().st_size > 0 else None)(downloads / name), 8)
            time.sleep(0.3)
            return f.read_bytes().decode("utf-8") if f else None

        Select(block(bid).find_element(By.CSS_SELECTOR, ".palette-out")).select_by_value("json")
        got = saved_file("pipette-brand-colors.json")
        check("'Save as JSON' writes the palette's name and colors, nothing else",
              got is not None and json.loads(got) == {"app": "Pipette", "version": 1, "palettes": [{"name": "Brand colors", "colors": want}]}, got)
        check("and says where the file went", msg() == 'Saved "Brand colors" as pipette-brand-colors.json in your downloads.', msg())
        Select(block(bid).find_element(By.CSS_SELECTOR, ".palette-out")).select_by_value("css")
        check("'Save as CSS' writes the same variables to a file", saved_file("pipette-brand-colors.css") == css)
        Select(block(bid).find_element(By.CSS_SELECTOR, ".palette-out")).select_by_value("gpl")
        gpl = saved_file("pipette-brand-colors.gpl")
        check("'Save as GIMP palette' writes a .gpl file with the colors as red, green, blue and their HEX as the name",
              gpl == "GIMP Palette\nName: Brand colors\nColumns: 0\n#\n 59 130 246\t#3B82F6\n245 158  11\t#F59E0B\n 18  52  86\t#123456\n 51 136 255\t#3388FF\n",
              gpl)
        fx.api("const g = await browser.storage.local.get('settings');"
               "await browser.storage.local.set({settings: {...g.settings, format: 'hex', varName: 'color', varFormat: 'hex'}}); return true;")

        # delete, export all, import
        fx.to_ext()
        last = named("Palette 4")["id"]
        block(last).find_element(By.CSS_SELECTOR, ".palette-delete").click()
        time.sleep(0.3)
        check("Delete asks for a second click", named("Palette 4") is not None
              and block(last).find_element(By.CSS_SELECTOR, ".palette-delete").text == "Click again to delete")
        block(last).find_element(By.CSS_SELECTOR, ".palette-delete").click()
        check("the second click deletes the palette", wait(lambda: named("Palette 4") is None and len(palettes()) == 3, 3), [p["name"] for p in palettes()])
        fx.to_ext()
        d.find_element(By.ID, "exportPalettes").click()
        everything = saved_file("pipette-palettes.json")
        kept = [{"name": p["name"], "colors": p["colors"]} for p in palettes()]
        check("'Export all' saves every palette in one file", everything is not None and json.loads(everything)["palettes"] == kept and len(kept) == 3,
              everything and everything[:80])
        fx.api("await browser.storage.local.set({palettes: []}); return true;")
        wait(lambda: d.find_element(By.ID, "noPalettes").is_displayed(), 3)
        check("with no palettes there is nothing to export", d.find_element(By.ID, "exportPalettes").get_attribute("disabled") is not None)

        def choose(path):
            fx.to_ext()
            d.execute_script("document.getElementById('importFile').hidden = false;")
            d.find_element(By.ID, "importFile").send_keys(str(path))
            d.execute_script("document.getElementById('importFile').hidden = true;")

        choose(downloads / "pipette-palettes.json")
        check("importing that file brings them all back, names, colors and order",
              wait(lambda: [{"name": p["name"], "colors": p["colors"]} for p in palettes()] == kept, 4) is True
              and msg() == "Imported 3 palettes.", msg())
        choose(downloads / "pipette-palettes.json")
        check("importing it twice does not double them",
              wait(lambda: msg() == "3 palettes were here already.", 3) is True and len(palettes()) == 3, msg())
        junk = downloads / "notes.json"
        junk.write_text("hello there", encoding="utf-8")
        choose(junk)
        check("a file with no palettes in it is refused in plain words",
              wait(lambda: msg().startswith("No palettes found in that file."), 3) is True and len(palettes()) == 3, msg())
        plain = downloads / "my-colors.json"
        plain.write_text('["#ff0000", "#00f", "not a color"]', encoding="utf-8")
        choose(plain)
        mine = wait(lambda: named("my-colors"), 3)
        check("a plain JSON list of HEX colors becomes a palette named after the file, a word in it left out",
              bool(mine) and mine["colors"] == ["#FF0000", "#0000FF"] and msg() == "Imported 1 palette.", (mine, msg()))
        fx.to_ext()
        shapes = d.execute_script("""
          const P = PipettePalettes;
          return [P.fromJson('[{"name":"Charcoal","hex":"264653","rgb":[38,70,83]},{"name":"Teal","hex":"#2a9d8f"}]', 'objects'),
                  P.fromJson('{"Charcoal":"264653","Teal":"2a9d8f"}', 'map'),
                  P.fromJson('[{"name":"A","colors":["#111111"]},{"colors":[{"hex":"#222222"}]}]', 'two'),
                  P.fromJson('["hello","world"]', 'words'), P.fromJson('[1,2,3]', 'numbers'), P.fromJson('{}', 'empty')];""")
        check("other tools' files are read too: a list of color objects, a name-to-hex map, a list of palettes; words and numbers are not",
              shapes == [[{"name": "objects", "colors": ["#264653", "#2A9D8F"]}], [{"name": "map", "colors": ["#264653", "#2A9D8F"]}],
                         [{"name": "A", "colors": ["#111111"]}, {"name": "two 2", "colors": ["#222222"]}], None, None, None], shapes)

        # a new, empty palette
        fx.to_ext()
        d.find_element(By.ID, "newPaletteName").send_keys("Fresh", Keys.ENTER)
        fresh = wait(lambda: named("Fresh"), 3)
        fx.to_ext()
        at = d.switch_to.active_element
        check("'Create' makes an empty palette and moves on to its first color",
              bool(fresh) and fresh["colors"] == [] and at.get_attribute("aria-label") == 'A color to add to "Fresh", as HEX'
              and d.find_element(By.ID, "newPaletteName").get_attribute("value") == "", at.get_attribute("aria-label"))

        # typing a name while something else changes the palettes (the import gave "Brand colors" a new id)
        bid = named("Brand colors")["id"]
        box = block(bid).find_element(By.CSS_SELECTOR, ".palette-name")
        box.send_keys(" Half")
        fx.api(f"const g = await browser.storage.local.get('palettes');"
               f"g.palettes.find((p) => p.name === 'Fresh').colors.push('#ABCDEF'); await browser.storage.local.set(g); return true;")
        time.sleep(0.6)
        fx.to_ext()
        box = d.switch_to.active_element
        check("a change from elsewhere does not wipe a name that is being typed",
              box.get_attribute("class") == "palette-name" and box.get_attribute("value") == "Brand colors Half" and chips(fresh["id"]) == [],
              (box.get_attribute("value"), chips(fresh["id"])))
        box.send_keys(Keys.ESCAPE)
        check("it shows once the box is left, and Esc put the old name back",
              wait(lambda: chips(fresh["id"]) == ["#ABCDEF"], 3) is True and named("Brand colors") is not None and named("Brand colors Half") is None,
              [p["name"] for p in palettes()])

        # the most there can be
        fifty = [{"id": f"t{i}", "name": f"Test {i}", "colors": ["#010203"]} for i in range(50)]
        fx.api(f"await browser.storage.local.set({{palettes: {json.dumps(fifty)}}}); return true;")
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#paletteList .palette")) == 50, 5)
        d.find_element(By.ID, "newPaletteName").send_keys("One too many", Keys.ENTER)
        check("fifty palettes is the most: the next one is refused with a reason",
              wait(lambda: msg() == "No room for another palette: 50 is the most.", 3) is True and len(palettes()) == 50, msg())
    finally:
        saved = saved if isinstance(saved, dict) else {}
        fx.api(f"await browser.storage.local.set({{history: {json.dumps(saved.get('history') or [])},"
               f" contrast: {json.dumps(saved.get('contrast') or {'fg': None, 'bg': None})}}});"
               "await browser.storage.local.remove(['palettes', 'lastPalette', 'jump']); return true;")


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
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#swatches .swatch")) == 30, 5)
        time.sleep(0.4)
        return d.execute_script("""
          const sw = [...document.querySelectorAll('#swatches .swatch')].map((s) => s.getBoundingClientRect());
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
        # The same room with a full palette on show, and with the name form open.
        fx.api(f"await browser.storage.local.set({{palettes: [{{id: 'room', name: 'A palette with a rather long name, forty', colors: {json.dumps(colors)}}}]}});"
               " return true;")
        fx.to_ext()
        d.find_element(By.ID, "tabPalettes").click()
        wait(lambda: len(d.find_elements(By.CSS_SELECTOR, "#swatches .swatch")) == 30, 4)
        room = d.execute_script("""
          const head = document.getElementById('listHead').getBoundingClientRect();
          const parts = [...document.querySelectorAll('#tabs button, #paletteWrap, #manage')].map((n) => n.getBoundingClientRect());
          return {height: document.body.offsetHeight, wide: document.documentElement.scrollWidth > document.documentElement.clientWidth,
                  oneLine: parts.every((r) => r.top >= head.top - 1 && r.bottom <= head.bottom + 1 && r.right <= head.right + 1), head: head.height};""")
        check("with a full palette on show, its long name in the menu, the popup still fits and the head stays one line",
              room["height"] <= 600 and room["wide"] is False and room["oneLine"] is True, room)
        d.find_element(By.ID, "tabHistory").click()
        Select(d.find_element(By.ID, "saveTo")).select_by_value("all:new")
        wait(lambda: d.find_element(By.ID, "paletteName").is_displayed(), 3)
        named_h = d.execute_script("return document.body.offsetHeight")
        check("and with the name form open as well", named_h <= 600, named_h)
        d.find_element(By.ID, "nameCancel").click()
        fx.api("await browser.storage.local.remove(['palettes', 'lastPalette']); return true;")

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
