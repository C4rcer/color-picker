# Pipette: Color Picker & Eyedropper

Firefox add-on (desktop) that picks any pixel on a page with a zoomed loupe,
copies it as HEX, RGB, HSL, HSV, OKLCH or a CSS variable line, lists the colors
a page's styles use, keeps a history and named palettes, and checks WCAG
contrast between two colors. Free, every feature unlocked, no ads, no
tracking, optional Ko-fi tip.

Why this one: people search AMO for a color picker a lot, and the choice is thin.
ColorZilla has 133k daily users, Colorpick Eyedropper 17k (last update 2023),
Color Picker 12k at 2.4 stars. Pipette uses only `tabs.captureVisibleTab` and a
canvas, so there are no site-specific parts to break.

Separate from YouTube/Twitch Enhancer on purpose: YTE only runs on youtube.com
and twitch.tv and has no color tools, and a color picker has to work everywhere.

Desktop only: see [Android](#android).

## Features

- **Loupe**: an 11 x 11 pixel magnifier follows the cursor; the framed middle cell
  is the pixel that gets picked, and the label under it shows the color in the
  chosen format.
- **Copy**: a click copies the color and shows "Copied" at that spot. Shift+click
  keeps the picker open for the next color.
- **Keyboard**: `Alt+Shift+C` starts (and stops) picking; arrow keys move one
  screen pixel (ten with Shift), Enter picks, Esc or a right-click cancels.
- **Formats**: HEX, RGB, HSL, HSV (the HSB of design tools), OKLCH, and a CSS
  variable line (`--color: #3B82F6;`) with a name of your own and the color as
  HEX, RGB, HSL or OKLCH. The default is set in the popup or the options page;
  the popup always offers all six. Optional lower-case HEX. See
  [OKLCH text](#oklch-text) for how many decimals it gets.
- **History**: the last 30 colors, newest first, no repeats. Clicking one copies
  it again.
- **This page**: the popup's second list shows the colors the page's styles use
  for text, backgrounds, borders and SVG shapes, the ones that cover most of
  the page first. See [Colors on this page](#colors-on-this-page).
- **Palettes**: "Save to palette" puts the selected color, the whole history or
  a page's colors under a name. The popup's third list shows a palette and
  copies from it; the settings page renames, adds and removes colors, copies a
  palette as a list or as CSS variables, saves it as JSON, CSS or a GIMP
  palette (`.gpl`, which Inkscape and Krita read too), and imports JSON: its
  own files, and the plain shapes other tools write (a list of HEX colors, a
  list of color objects with a `hex` in them, a name-to-HEX map). Up to 50
  palettes of 30 colors each.
- **Contrast check**: WCAG 2 ratio between two colors with pass/fail for AA and
  AAA at normal and large text sizes and a live sample. It follows the last two
  picks (text first, then background) until you put a color in a slot yourself.

## How the picking works

Firefox has no `EyeDropper` API, so the picker reads from a screenshot.

1. The popup button or the shortcut makes the background inject
   `content/picker.js` into the tab (`scripting.executeScript`, top frame only).
2. The picker asks the background for a picture. The background calls
   `tabs.captureVisibleTab` with `scale = devicePixelRatio / tab zoom`. Firefox
   multiplies the scale by the tab zoom itself, so the image has exactly
   `devicePixelRatio` pixels per CSS pixel: the page's real device pixels at any
   zoom level and on any screen. The cursor is then mapped with
   `floor(clientX * devicePixelRatio)`.
3. The PNG is decoded by hand (base64 to bytes to `createImageBitmap`) into a
   canvas that never enters the DOM. Colors are read one pixel at a time.
4. Anything that moves the page under the picture (scroll, resize, zoom, coming
   back to the tab) throws the picture away and takes a new one. The overlay is
   hidden for that moment so the loupe is never in its own screenshot. A click
   that lands in between waits for the new picture.

Things that were measured in Firefox 147 while building it:

- `captureVisibleTab` works with `activeTab` alone (Firefox 126+), and the
  permission survives switching to another tab and back.
- Without an explicit scale Firefox renders at `window DPR * zoom`, which is not
  the page's real pixel grid whenever `60 / scale` is not a whole number (110%,
  133%, 175% screens...). The image is then a slightly different size than the
  screen. Asking for `devicePixelRatio / zoom` avoids that.
- With pinch zoom (touchpad, touch screen) the capture is still the whole layout
  viewport and mouse coordinates are still layout coordinates, so nothing
  special is needed.
- Picks stay exact with `privacy.resistFingerprinting` on (which scrambles a
  page's own canvas reads and lies about the screen) and with canvas
  randomization on. The picker does not need `devicePixelRatio` to be the real
  screen scale: it only needs the image to be `devicePixelRatio` times the
  viewport, and that is what it asks for.
- `layout.css.devPixelsPerPx = 1.6` really gives 1.579 (Firefox snaps to
  `60 / whole number`). The screenshot script uses 1.5, which is exact.

## Colors on this page

The eyedropper answers "what color is this pixel". The "This page" list answers
"which colors does this site use", without clicking through the page.

Opening that list makes the background inject `content/scan.js` into the tab
(`scripting.executeScript`, under the same `activeTab` grant the toolbar click
gave). It walks the elements that are drawn and reads their computed styles:

- text color, for elements that have text of their own (or are a text field);
- background color, and the stops of background gradients;
- border colors, for sides that have a width;
- fill and stroke of SVG shapes and SVG text.

A see-through color is reported the way it looks: mixed with the nearest solid
background behind it, and faded by any `opacity` on the way up. `rgba(0, 0, 0,
0.5)` text on an `#F0F0F0` card is listed as `#787878`. Colors written as
`oklch()`, `color-mix()` and the like come out of the style engine in their own
notation; those are painted once on a 1 x 1 canvas and read back, which gives
the color Firefox would paint. Plain `rgb()` values are parsed directly.

It goes into open and closed shadow roots (Firefox lets add-ons see closed
ones) and into frames of the same site. It leaves out: anything with
`display: none`, `visibility: hidden` or no size; elements that have a text
color but no text; SVG templates (`<defs>`, `<symbol>`) and icon sheets of no
size; frames of other sites, which `activeTab` does not open and whose colors
are not guessed; pictures, videos and canvases, which is what the picker is
for.

The order is by cover: each use adds roughly the area it fills, in CSS pixels
(a background its box, text half an em square per letter, a border its length
times its width, a shape 60% of its bounding box). The popup shows the 30
colors that cover most and says when there were more; each swatch's tooltip
says how the page uses the color ("3 texts, 1 border"). A second click on
"This page" reads the page again.

Reading stops after 0.8 seconds or 100,000 elements and reports what it has
by then; the popup says so. A test page of 30,000 elements takes about a
quarter of a second.

Measured in Firefox 147: the list is exact with `privacy.resistFingerprinting`
and with canvas randomization on (an add-on's own canvas reads are not
scrambled). Firefox's page background where a page asks for a dark color
scheme and sets no background is `#1C1B22`; the reader uses that value for
see-through colors on such a page, and the E2E checks it against a screenshot.

Not read: `::before` and `::after`, hover and focus states, shadows,
outlines, and the colors of text decorations.

## OKLCH text

`oklch()` is the one format where rounding matters. Written the way most
people write it (`oklch(62.3% 0.188 259.8)`: one decimal, three, one), more
than one color in five (22%) comes back from a browser a step or more off in
some channel, up to 9 steps of 255 where a channel is close to 0. For a tool
whose point is the exact pixel, that is not good enough.

So `shared/color.js` writes the fewest decimals that still give the very same
color back: it tries 1/3/1, then 2/4/2, 3/5/3 and 4/6/4 decimals, converts each
text back to sRGB and stops at the first that lands within 0.4 of an 8-bit step
in every channel (0.5 would do; the rest is room for a browser that does the
sums in another order). 71% of all colors keep the short form, nearly all the
rest need 2/4/2, one in 400 needs 3/5/3, none needs more; the longest text is
30 characters. Grays get `0` for chroma and hue.

Measured, not assumed: in Firefox 147 every one of the 16,777,216 colors was
painted on a canvas from its text and read back, and all came out as the color
they were made from. The numbers themselves agree with Firefox's own
`color-mix(in oklch, ...)` to its sixth digit. The E2E repeats both on 5,832
colors, and also shows that the short rounding alone gets 2,458 of those wrong.

Chrome is the limit of that promise. The same canvas test in Chrome 153 gives
155,034 colors (0.9%) back one step off in one channel, never more. That is
mostly Chrome's own conversion, not the rounding: with eight decimals it still
misses 75,421, and its CSS engine puts `oklch()` of `#017008` at red 0.897
where Firefox and the reference sums say 1. The short rounding misses
3,738,424 there (22%). So: exact in Firefox, within one step in Chrome, and
nothing Pipette writes can do better there.

HSL and HSV stay whole numbers, the way they are usually written. Those are
not exact either (`hsl(217, 91%, 60%)` is `#3C83F6`, not `#3B82F6`); HEX, RGB
and OKLCH are the formats to use when the exact color matters.

## Privacy and permissions

- `activeTab`, `scripting`, `storage`. No host permissions, so Firefox shows no
  permission prompt at install and the add-on can not see any page until the
  user presses its button or shortcut there.
- The screenshot lives in memory in the tab's content script while picking and
  is dropped afterwards. The background refuses to capture for a tab that is
  not in front, and drops a capture if the front tab changed meanwhile.
- The overlay sits in a closed shadow root (the page can not read the loupe) and
  is styled only through the CSSOM, so it also works under a strict
  Content-Security-Policy. It is shown as a popover (top layer), so it is above
  any z-index. Its listeners sit on the window, so it still works when a page's
  modal dialog makes everything else inert.
- Copying uses the click's own user gesture (`execCommand("copy")` with a copy
  listener, then `navigator.clipboard` if a page swallows copy events), so no
  `clipboardWrite` permission is needed and it works on http pages too.
- The page's style colors are read only when the user opens the popup's "This
  page" list, never on opening the popup. The reader adds nothing to the page
  and changes nothing on it (the E2E watches the page for mutations), and the
  tab's address is used for one thing: its host name is the suggested name
  when the list is saved as a palette.
- Palettes are kept in `storage.local` like the history. Export and import are
  files the user saves or chooses; nothing is uploaded.
- `data_collection_permissions: none`. No network requests at all.

## Android

Not listed for Firefox for Android in 0.1.0, and the manifest has no
`gecko_android` block:

- `tabs.captureVisibleTab` exists there (MDN: since Firefox 54), but `commands`
  (the shortcut) and `tabs.getZoom` do not.
- The loupe follows a mouse pointer. Touch needs its own design (drag with an
  offset loupe, pick on release).
- There was no Android device or emulator on the build machine, so none of it
  could be tested. An untested listing would be a bad first impression.

## Layout

```
src/                       everything that ships
  manifest.json
  background.js            starts the picker, takes the screenshot, saves history
  content/picker.js        the in-page loupe (injected on demand)
  content/scan.js          reads the colors a page's styles use (injected on demand, read-only)
  popup/                   toolbar popup: pick button, formats, the three lists (history, this page, palettes), contrast
  options/                 copy format, palettes, shortcut help, history, support
  shared/color.js          hex/rgb/hsl/hsv/oklch, settings clean-up and WCAG maths (classic script, used everywhere)
  shared/palettes.js       palettes: clean-up, add/remove, export (text, CSS, GPL, JSON), import (classic script)
  shared/support.*         Ko-fi pill + one-time milestone card: a rating ask first, tips later (from the template)
  shared/more-addons.*     "More free add-ons" card + rate link (same file in every add-on; set `live: true` as listings are approved)
store-assets/listing.json  AMO listing text, category, Ko-fi contributions_url
store-assets/screenshots/  1280x800 listing images (made by tests/screenshots.py)
tests/                     real-Firefox E2E, test pages, screenshot generator
tools/release.py           build / lint / submit / status / contrib / screenshots
```

Storage keys (`browser.storage.local`): `history` (up to 30 `#RRGGBB` strings,
newest first), `settings` (`format`, `lowercase`, `varName`, `varFormat`; read
through `cleanSettings()`, so settings saved by an older version are fine),
`contrast` (`fg`, `bg`, both null while it follows the latest picks), `stats`
(`picks`, for the milestone card), `supportNudge`, `palettes` (up to 50 of
`{id, name, colors}`, read through `PipettePalettes.clean()`), `lastPalette`
(the id of the palette the popup showed last), `jump` (set by the popup's
"Manage" link, removed by the settings page once it has scrolled to its
palettes).

The popup is 384px wide and, with 30 colors, the contrast check and six format
rows, 584px tall. Firefox shows a popup up to 600px and scrolls the rest, so
anything added to it has to find its room first (the E2E checks the height).
That is why the history, the page's colors and the palettes share one list
with a three-way switch as its heading, why a palette holds 30 colors (two
rows, like the history), and why renaming, editing and exporting palettes
live on the settings page.

## Develop and test

```powershell
python tools/release.py lint                 # build + web-ext lint the zip (expect 0/0/0)
python -m pip install selenium pillow        # once, ideally in a venv, for the tests
python tests/e2e_firefox.py                  # 329 checks in headless Firefox, about 5 min
python tests/e2e_firefox.py main             # one session only: main dpr2 dpr125 dpr175 rfp fpp
python tests/screenshots.py                  # regenerate store screenshots
```

The E2E installs the extracted built zip and picks pixels of known color on
`tests/test-page.html`. Because the add-on only has `activeTab`, the test goes
through Firefox's own UI to get it (geckodriver `--allow-system-access`): it
clicks the real toolbar button, clicks Pick inside the real popup panel, and
presses the real shortcut. Nothing is granted by hand. The clipboard is read
back from Firefox itself; headless Firefox has its own clipboard, so the test
does not touch yours.

What it covers: block colors and 1px stripes at 100%, on 125%, 175% and 2x
screens, at page zoom 50% to 300% and with pinch zoom; the edges of a fixed box
at the far corner (catches any drift in scale); scrolling down, sideways and
inside a scroll box with the picker open, including a click right after the
scroll; a half-pixel scroll offset; a cross-origin frame; the loupe not showing
up in its own screenshot; page hover styles staying out; arrow keys, Enter,
Esc, right-click, the shortcut as a toggle; the page seeing no mouse events;
all six formats as the pick default and from the popup rows, lower-case HEX,
the CSS variable's name and value; HSV against Python's `colorsys`, OKLCH
against Firefox's own color engine; the popup's height with everything
showing; history order; contrast numbers against a second
implementation of the WCAG formula; the milestone card and its opt-out; a
strict CSP page, a page that blocks copy events, a plain http page, a page
add-ons can not enter; `privacy.resistFingerprinting` and canvas randomization.

For the page-color list, `tests/scan-page.html` holds 25 colors that must be
found (see-through text, opacity, `oklch()`, `color-mix()`, gradients, SVG,
open and closed shadow roots, a same-site frame) and 11 that must not
(hidden, never drawn, templates, another site's frame). The test goes through
the real popup panel once, checks that opening the popup asks nothing of the
page, that reading leaves the page untouched, the order, the tooltips, a page
with more than 30 colors, pages of 30,000 and 130,000 elements, and a dark
page. For palettes: making them from one color, the history and a page; adding
to one; the full and the already-there cases; names; the settings page's
rename, add, remove, copy, the three export files, import (its own file, a
plain list with a word in it, the shapes other tools write, a file with
nothing in it, the same file twice), the limit of 50, and a name being typed
while the list changes from elsewhere.

Manual: `about:debugging#/runtime/this-firefox` → Load Temporary Add-on → `src/manifest.json`.

## Known limits

- The picture is a still. On a playing video or an animation the color is the
  one from the frame that was captured, which is the frame the loupe shows.
- Scrolling by wheel moves the page, not a scroll box under the cursor (the
  overlay takes the pointer). Scroll the box first, or use its scrollbar.
- Standalone SVG or XML documents are not supported (the popup says so).
- "This page" reads styles, not pictures: the colors of photos, videos and
  canvases are not in it. Neither are `::before` and `::after`, hover states
  and shadows. On a page with more than 30 colors the list shows the 30 that
  cover most, so a rarely used accent color can be missing: pick that one.
- A palette holds 30 colors and keeps them in the order they were added;
  there is no reordering yet.

## Release

Submitted to AMO on 2026-11-10: add-on id 3124270, slug `pipette-color-picker`,
version 0.1.0, waiting for review. Screenshots, captions and the Ko-fi
Contribute link are on the listing.

```powershell
python tools/release.py status               # review state
python tools/release.py submit --notes "What changed"   # later versions
```

Bump `version` in `src/manifest.json` for every later submit.

AMO reads the listing description as Markdown and shows HTML tags as plain
text, so `store-assets/listing.json` uses `**Heading**`, not `<b>Heading</b>`.
`release.py` only sends the description when it creates the listing; a later
text change needs a PATCH of `description` on `/addons/addon/<gecko id>/`.
