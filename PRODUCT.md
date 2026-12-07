# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

One person: the owner of a large private photo and video collection (on the order of 100,000 files, several TB) on a TrueNAS at home, organised by person but with many duplicate and scattered person folders. They review on a Windows 11 PC with an ordinary monitor (about 24 inch, Full HD), using both keyboard and mouse and expecting both to be fast. Japanese is the working language. They review in sessions spread over several days.

## Product Purpose

person-media-merger (`pmm`) consolidates the collection: first it finds duplicates and frames cut from videos and lets the owner retreat them (stage 1a); then it groups faces into people (stage 1b), builds a new one-folder-per-person structure with feature tags and search (stage 1c), and settles every file of the unsorted Pre folder into a person or "unknown" (the lumps layer). All of these are built (as of 2026-11-26). Success for the review UI: the owner gets through thousands of duplicate groups quickly, never retreats a file by mistake, and always knows what has been decided and what happens next.

## Positioning

Nothing moves on the tool's judgement alone: the tool proposes (which copy to keep, which to retreat) and the owner confirms every group. Moves are renames inside one ZFS dataset, journaled, and can be undone batch by batch; nothing is ever deleted by the tool.

## Operating Context

- Local web page served by `pmm serve` on 127.0.0.1 only; opened in the PC's browser. No network access beyond the NAS.
- Work happens in this order: scan and analyse (hours, command line) → `pmm dups` / `pmm framegrab` → review in the browser → preview the moves → take a TrueNAS snapshot → run a batch → check → undo if needed.
- Review volume: thousands of groups; kinds are exact copies, visually same images, same videos, partly matching videos, and frame grabs (an image cut from a video).
- Per file the owner needs: a thumbnail (videos: a grid of frames), resolution, file size, duration, where it is (root and relative path), and the tool's notes (enlarged copy with its real size, abnormal bit rate, matched video frame and time for frame grabs).

## Capabilities and Constraints

- Screens today: home (progress, counts and the next step), duplicate review (by kind, paged), moves (preview, batch, run, undo, resolve) and history, people (proposals, bulk accept, decisions, view and fix), Pre (groups, faceless, matching, main person, scenes), new structure (assignment, main person, person moves), search; plus the lookup window that follows Explorer (`pmm watch`).
- Every changing request carries the per-launch token and is checked for origin; the page must stay usable without any external resources (no CDN, no web fonts from the internet).
- Roles per member: keep / retreat / undecided. A group can be confirmed, dismissed (not duplicates) or left open; decisions can be changed until a move runs.
- Oversize visual groups (more than 20) get no automatic suggestion and must be reviewed one by one.

## Evidence on Hand

- Real data is private and must not be shown outside the PC; design and testing use generated demo media only.
- Test-folder run on the NAS worked end to end (detect → confirm → move → undo).

## Product Principles

1. The owner decides; the tool proposes and explains why.
2. A wrong retreat must be hard to make and easy to undo.
3. Fewest actions per group: the common case (accept the suggestion) is one key or one click.
4. Always show where the owner is and what comes next (counts left, the next step in the workflow).

## Accessibility & Inclusion

Keyboard and mouse must both cover every action; focus must be visible; Japanese text at comfortable reading size on a Full HD monitor.
