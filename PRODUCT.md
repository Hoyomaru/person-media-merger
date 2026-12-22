# Product

## Platform

Windows 11 desktop app (Rust + GPUI), with a Python worker for the analysis.

## Users

One person: the owner of a large private photo and video collection (on the order of 100,000 files, several TB) on a NAS at home, organised by person. They work on a Windows 11 PC with an ordinary monitor (about 24 inch, Full HD), using both keyboard and mouse and expecting both to be fast. Japanese is the working language. They work in short sessions spread over many days, often with Explorer open beside the app.

## Product Purpose

person-media-merger (`pmm`) keeps the collection at one folder per person. It finds the faces in every photo and video, proposes who is in a file, and moves the file when the owner says so. It also finds two persons who may be one, files that do not look like their person, and pictures that are only a frame cut out of a video. Success: a new file reaches the right person's folder in one key press, a wrong move is noticed and taken back at once, and nothing is ever lost.

It does not look for duplicates in general (czkawka and Video Duplicate Finder do that), and it does not tag or rate.

## Positioning

Nothing moves on the tool's judgement alone: the tool proposes, the owner decides. Moves are renames inside one share, each recorded, and can be undone operation by operation. The tool never deletes or overwrites a photo or a video.

## Operating Context

- `pmm.exe` with a main window and a small window that stays on top and follows Explorer. No network access beyond the NAS.
- New files come in by Explorer. A nightly run (or one button) scans, analyses and makes the candidates; the owner then sorts.
- The category folders between the person root and the persons are the owner's own and may be more than one level deep.

## Capabilities and Constraints

- Screens: sorting, persons, folder roles, merge candidates, outliers, frame grabs, search by a picture, the record, and the jobs (design doc 6.3).
- The person folders themselves are the truth: a person is a folder, and the database can be made again from the files. What the owner decided (roles, merges, "not the same person") is kept in the database.
- Only one job uses the GPU at a time, and nothing moves while a scan runs.

## Evidence on Hand

- Real data is private and must not be shown outside the PC; design and testing use made-up media only (`pmm-worker demo`).
- In production since 2026-12-17.

## Product Principles

1. The owner decides; the tool proposes and shows why (the two faces side by side, how alike they are).
2. A wrong move must be hard to make and easy to undo.
3. Fewest actions: the common case is one key or one click, and the keyboard alone is enough to the end.
4. Photos first: large pictures on a dark, colourless background, small text, the keys always shown at the bottom.

## Accessibility & Inclusion

Keyboard and mouse must both cover every action; focus must be visible; Japanese text at comfortable reading size on a Full HD monitor.
