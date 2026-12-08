---
name: person-media-merger review UI
description: Duplicate review on a light table — neutral grey for judging photos, lanes decided one key at a time, a hand-drawn vermilion ring on the copy to keep
colors:
  mat: "#2b2b2b"
  chrome: "#222222"
  raised: "#353535"
  raised-hover: "#3e3e3e"
  hover-row: "#303030"
  key: "#424242"
  line: "#3f3f3f"
  line-strong: "#5a5a5a"
  text: "#ececec"
  text-2: "#bdbdbd"
  text-3: "#a3a3a3"
  disabled-text: "#ababab"
  action: "#2f5fb3"
  action-hover: "#284f96"
  keep: "#e5483b"
  warn: "#f0a830"
  error: "#ff6b5e"
  ring: "#8ab4ff"
  tooltip: "#ececec"
  tooltip-text: "#1d1d1d"
  toast: "#3a3a3a"
  well: "#000000"
  white: "#ffffff"
typography:
  title:
    fontFamily: "BIZ UDPGothic, Yu Gothic UI, sans-serif"
    fontSize: "24px"
    fontWeight: 700
  rail-heading:
    fontSize: "18px"
    fontWeight: 700
  value-large:
    fontSize: "18px"
    fontWeight: 700
    fontFeature: "tnum"
  button:
    fontSize: "15px"
    fontWeight: 700
  body:
    fontFamily: "BIZ UDPGothic, Yu Gothic UI, sans-serif"
    fontSize: "14px"
    lineHeight: 1.5
    fontFeature: "palt"
  secondary:
    fontSize: "12.5px"
  path:
    fontFamily: "BIZ UDGothic, BIZ UDPGothic, monospace"
    fontSize: "14px"
rounded:
  key: "4px"
  control: "6px"
  popover: "8px"
  photo: "0"
spacing:
  xs: "4px"
  sm: "8px"
  md: "14px"
  lg: "24px"
  xl: "32px"
components:
  button-primary:
    backgroundColor: "{colors.action}"
    textColor: "#ffffff"
    rounded: "{rounded.control}"
    height: "44px"
  button-secondary:
    backgroundColor: "{colors.raised}"
    rounded: "{rounded.control}"
    height: "36px"
  key:
    backgroundColor: "{colors.key}"
    rounded: "{rounded.key}"
    height: "22px"
  frame:
    rounded: "{rounded.photo}"
---

# Design System: person-media-merger review UI

## Overview

**North star: a light table for your own photos.** The owner judges image quality, so the surround is a neutral grey (`#2b2b2b`) like a photo editor's, and nothing coloured sits next to the pictures except the decision marks. Work happens in three lanes (確実 / 普通 / 要注意), one group at a time; the common case is one key. Operate mode: standard controls, keyboard and mouse, nothing decorative.

The one mark that is the tool's own is the **hand-drawn vermilion ring** around the copy to keep (a china-marker circle on a contact sheet), with a 残す tab. Copies to retreat get a 退避 tab and an underline; they are **never dimmed**, so the comparison stays fair.

Part details (button sizes, key labels, focus ring, checkbox, segmented control, table rows, tooltip, toast, skeleton) follow shadcn/ui and Origin UI (MIT, listed on 21st.dev), rewritten in plain CSS: see `src/pmm/web/static/PARTS-NOTICE.txt`. Icons are Lucide (ISC), inlined from `templates/_icons.html`. Nothing loads from the internet; the fonts ship with Windows 11.

## Colors

Dark only (the light/dark switch is gone: the grey is chosen for judging photos).

- Surfaces: mat `#2b2b2b` (work), chrome `#222222` (sidebar, decision rail), raised `#353535` (secondary buttons, selected rows).
- Lines: `#3f3f3f`, strong `#5a5a5a`.
- Text: `#ececec`, `#bdbdbd` (secondary), `#a3a3a3` (quiet). All pass 4.5:1 on the mat.
- **Action blue `#2f5fb3`**: the primary button only (white text 6.3:1). Kept quieter than the ring.
- **Vermilion `#e5483b`**: the keep ring and the 残す tab only.
- **Amber `#f0a830`**: notes to check (enlarged, bit rate). **Red `#ff6b5e`**: error icons only.
- **Focus ring `#8ab4ff`** (3px, solid): 5.9:1 on raised, 5.1:1 on raised-hover, 6.8:1 on the mat (non-text parts need 3:1). It was a see-through blue that fell to 2.9:1 on raised.

## Typography

BIZ UDPGothic everywhere; BIZ UDGothic for paths and file names only. Sizes 12.5 / 14 / 15 / 18 / 24. Numbers are tabular. No all-caps labels, no labels above headings.

## Layout

Window: sidebar 220px, work area, decision rail 320px (home has no rail). Left aligned. A group shows its copies side by side, drawn at their relative pixel sizes, with a spec sheet below whose columns line up with the photos; facts every copy shares are folded into one line.

## Elevation & Depth

Flat. Only toasts and tooltips float (soft shadow).

## Shapes

Keys 4px, buttons and segmented controls 6px, toasts and tooltips 8px, photos 0.

## Components

Primary / secondary / ghost buttons, key label, segmented control, checkbox (on / off / mixed), table row (hover, focused, excluded), photo choice (radio: keep / retreat, number badge), tooltip (hover and focus, Esc), toast (with undo), skeleton, skip link (本文へ移る: the first Tab stop of every page, shown only when focused), missing picture (a plain raised square where a thumbnail could not load, on every screen, never the browser's broken-image mark). Every part has its hover, focus, disabled and busy states; see the parts page in the mocks.

List view (every lane, beside one group at a time; the certain lane also keeps its bulk table): a **view switch** (segmented links 1件ずつ / 一覧 / まとめて, remembered per lane in a cookie, L cycles) and a **results table** after Video Duplicate Finder: one line per copy, a header line per group (number, title, what differs, state, the suggestion's reason). Columns: keep/retreat mark (a radio; clicking the line chooses it), thumbnail (small / medium / large, remembered in this browser), resolution, size, length and format, place and file name. Values that differ inside a group are bold and bright, equal ones quiet. The kept line has the vermilion tab and a vermilion inset frame on its thumbnail (no ring: it would spill into the next column). Groups over nine copies show eight lines and open the rest on request. Only groups the owner has seen (wholly on screen once) are confirmed. Static files are linked with a content hash (`?v=`), so a browser never keeps an old stylesheet.

## Keys

One key means one thing on every screen; a screen that has no use for a key leaves it unassigned rather than giving it another meaning. The key labels (`<kbd>`) on each screen show these letters.

| Key | Meaning | Where |
| --- | --- | --- |
| Enter | Yes: the main answer (keep this copy, same person, this folder's person, decide the checked tiles, confirm the main people) | every one-at-a-time screen |
| X | No: not duplicates, a different person, none of the tiles, take it out | every one-at-a-time screen, the lumps screen |
| N | Later: decide nothing now and move on (on the list view, again to take it back) | every one-at-a-time screen, the list view |
| Z | Undo the last answer | everywhere answers are given |
| 1–9 | Choose the i-th option (copy, folder kind, person); Shift+1–9 adds or removes a copy to keep | |
| Space | Tick or untick the focused item | |
| Ctrl+Enter | Confirm the rows seen on a page | list view, bulk tables |
| V | Look large (the one-at-a-time screen, or the lumps viewer, which V or Esc closes) | list view, bulk tables, lumps |
| L | Switch the view (1件ずつ / 一覧 / まとめて) | duplicates |
| ← → ↑ ↓ | Move inside the screen: the copies or tiles one by one, the rows, the tree; → on the Pre match screen shows the next candidate (or the first again) | |
| F | Keep this folder's person (a mixed folder with a named person) | people |
| + | Switch the zoom (fit / 100% / 200%; Shift+; on a Japanese keyboard) | duplicates, attention |
| T | Keep only the person shown largest | main people |
| M U S K B | Lumps corrections (another person, unknown, same as, kind, compare); M also a new person on the Pre match screen | lumps, Pre match |
| R | Try again after an error | duplicates |

Enter, Space and → belong to a focused link, button or segmented control. A held key repeats only the arrows.

## Do's and Don'ts

- Do keep one group on screen and the common case to one key or one click.
- Do give a key the same meaning on every screen (see Keys); a new action takes a free letter.
- Do say in words what differs; show only differing values large.
- Do use vermilion only for the keep marks and blue only for the primary action.
- Don't dim or draw over the photos being compared.
- Don't use eyebrow labels, coloured dots, cards in cards, `A · B · C` meta strings, `→` after link text, emoji or Unicode glyphs as icons, web fonts or anything from the internet.
