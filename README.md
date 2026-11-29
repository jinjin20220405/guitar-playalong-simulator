# Guitar Play-along Simulator (Agent Skill) 2.4

**Turn a guitar score into a web page you can practise along with.**
Give an AI agent an image or PDF of a guitar score (six-line tablature + numbered notation / jianpu). This skill walks it through transcribing the score bar by bar into project data, then a script builds a single self-contained HTML file: the accompaniment and the melody sound together while a cursor follows the beat.

[简体中文说明](README.zh-CN.md)

![A generated player](docs/player.jpg)

## New in 2.4

- **Split View (side-by-side sync)**: a new **Split View** tab pins the current original score strip (with highlight box, beat cursor, and row prev/next buttons) directly above the redrawn tablature so you can proofread without switching tabs.
- **In-page quick proofreading & live audition**: toggle **Edit & Proof** to edit any bar's chords, TAB, or jianpu shorthand right in the browser, validate & re-render live, loop-audition that bar, persist edits locally, and export an updated `score.json` that preserves all shorthand and `patterns`.
- **Technique synthesis, arpeggios & fingerstyle polyphony**:
  - Synthesized playback for hammer-ons (`h`), pull-offs (`p`), slides (`s`), bends (`b`), vibrato (`v`), natural harmonics (`harm`/`n`), and wavy-line arpeggios (`4:a`, `4:au`), plus natural note-tail damping and an audio unlock/test button.
  - Multi-layer polyphonic TAB (`&&`) for solo fingerstyle pieces where bass and melody move in independent rhythms on one guitar.
- **Better `prep`, input formats & octave checks**:
  - `prep` and `staves` directly accept **PDF** (via `pdftoppm`) and **JPG/WEBP** (via `sips`), detect half-note short stems, dots and stemless whole notes, and keep sharp native resolution when staff spacing is already ideal.
  - `check` adds repeated-phrase octave-drift detection and extreme-range outlier warnings.
- **Modular codebase & P0 fixes**: split `gsh.py` into `gsh_core.py`, `gsh_shorthand.py`, `gsh_compiler.py`, and `gsh_vision.py` (standard library only, CLI unchanged); fixed shape-tie merging, `8:vx` muted strums, omitted-duration inheritance, preserving shorthand in exported `DATA.source`, per-beat check continuation, and bar-0 pickup header info.
- **2.4.1**:
  - **Explicit-fret arpeggios** without chord diagrams for fingerstyle TAB (`8:a6f1+4f3+3f2`, `8:au3f2+2f0`), with left-side wavy lines and full in-page editor round-trip support.
  - **Bidirectional same-string legato slides (`s`)** (auto-detecting up `/` vs. down `\` from the adjacent previous note on the same string, skipping pluck transient with smooth crossfade) and centered `H`/`P` legato arcs.
- **2.4.2**:
  - **Zero vertical overlap in original-score row slicing**: `detect_all_bars()` now finds the widest blank horizontal gutter between adjacent systems (`_find_row_gutter`) so consecutive rows share a single clean cut line without slicing through tall beams, trims trailing page whitespace/footers on the last row (`_trim_last_row_bottom`), and `player.html` sets vertical crop padding `My = 0` (`Mx = 6`).
  - **71 automated tests** covering all new features and regressions.

## New in 2.3

- **One-step preparation**: the new `prep` command shrinks the page for embedding, finds single- or two-column TAB staves and every barline, writes each bar's `img.box`, and cuts each row into a labelled crop: the bar number sits on a ruler above the row, and strings 1–6 are numbered at each barline. Two-guitar rows are also cut per guitar. It also pre-reads strings, × plucks, strums, ties and note values from the stems and beams, and writes a `draft.score.json` skeleton. Only fret numbers (`f?`), chords and the jianpu/lyrics are left to fill in.
- **Shorthand syntax** for `score.json`: 6-character chord shapes (`"G": "320003"`), chords by beat (`"1:G 3:D/F#"`), voices as one string per part with `|` between beats (`"8.:3[外] 16:2[面] | …"`), and reusable patterns (`@p1`, `@p1[4=8:x4 8:0]`). `check` verifies every beat separately, so a missed dot or underline is pinned to its beat. `expand` writes out the full form. Existing full-form projects build exactly as before.
- **No macOS tools required**: cropping, shrinking, straightening and staff detection have pure-Python fallbacks, so the scripts run on Windows and Linux too.
- **2.3.1 fixes**:
  - `prep` takes a time signature (`--time 2/4`). It flags any bar whose note values had to be inferred as a key doubt instead of silently padding it.
  - The draft no longer carries a play order that blocked repeats.
  - `prep` stops with an error when it finds no staves.
  - Detection rescales each page to a fixed staff-line spacing. This makes results independent of image size.
  - Short last rows and barlines under volta brackets ("1." "2.") are no longer missed.
  - `shrink` no longer shrinks portrait pages by their height.
  - 60 automated tests.

## New in 2.2

- **Single or both guitars**: when a score has two guitar parts, a "Guitars" selector appears in the main controls: both guitars, guitar I only, or guitar II only. In single mode the other guitar is silent and the redrawn score shows only the chosen one.
- **Keeping two guitars apart while reading**: the new `staves` command finds how many TAB staves each system has and crops each one separately, so the agent reads one guitar at a time; it warns when a system has an unexpected number of staves. `check` flags bars where two guitar parts are identical, which usually means the same staff was read twice.
- **Straightening scans**: the new `deskew` command estimates the tilt of a scanned page and rotates it level, so staff lines and crops are found accurately.
- **2.2.1**: on digitally typeset scores, chord-diagram grid lines are no longer mistaken for TAB staff lines (`staves` tells scans from digital scores and drops short lines).

## New in 2.1

- **Loop song** button.
- **Custom play order**: split the song into segments A, B, C … (first and last bar each) and type an order such as `ABCBD` or `ABACBCD`; the page plays in that order, range and loop follow it, and the score's own order can be restored at any time.
- **Multiple verses of lyrics**: when two or three lines of lyrics are printed under the same notes, the data can hold each verse; the page stacks them and shows the verse matching the current pass of a repeat.
- Lyric translation lines now also break after held notes, one sung line per row.
- 2.1.1: the tabs now sit in the fixed top bar and stay clickable while playing; everyday controls fit on one row, and range, capo and volumes fold into "More controls" to leave more room for the score.
- 2.1.2: an unnumbered pickup (anacrusis) bar can be stored as bar 0, so every later bar keeps the number printed on the score; the play-order tab accepts bar 0 too.
- New reading rule: **the chord name is the general case; the fingering drawn in the diagram and the frets written in the tab are the specific case, and the specific case wins**. Every chord diagram is read string by string instead of assuming the common fingering.

## What changed in 2.0

Version 1.x showed the original image and let the page read the jianpu by itself. That was quick, but users had to fix the reading note by note in the page. 2.0 works differently:

- **Transcribe to data first, then build the page.** The agent reads the image bar by bar and writes tablature, chord shapes, jianpu and lyrics into `score.json`; the script validates it and builds the player. The data is the single source: fix mistakes in the data and rebuild.
- **Anything unreadable becomes a listed doubt**, never a guess. The page has a *Doubts & status* tab and shows a "draft" badge while key doubts are open.
- **Built-in self-checks**: note values per bar, chord shapes, guitar melody vs. jianpu (`pitchcheck`), and warnings for large melodic leaps that usually mean a misread octave dot.
- In-page melody editing is gone; the nine interface languages and lyric translation are kept.

## What the generated page does

- **Redrawn score** in the style of a printed guitar score (tablature, chord diagrams, strum arrows, jianpu, lyrics), for checking bar by bar against the original
- **Original tab**: the original is cut into rows by bar position and re-flowed into columns so it fits one landscape screen; the current bar is highlighted and a line moves with the beat
- Accompaniment and melody as separate parts (plucked-string synthesis, no samples), each with mute, solo and volume; two-guitar scores switch between one guitar and both in one click
- **Speed** 0.5–1.5× (pitch unchanged), **metronome**, **count-in**, **capo** 0–7 (transposes everything)
- **Range loop**, **song loop**, one-click **section loops**, a **custom play order** (e.g. ABACBCD), click any bar to jump, Space to play or pause, left/right arrows to move a bar; repeats are expanded automatically
- **Nine interface languages**: 简体中文, 繁體中文, English, 日本語, 한국어, Español, Français, Deutsch, Português
- **Lyric translation**: users type a translation per line or paste it whole; it appears under the lyrics and the current line is shown at the top while playing; download, load from file, clear; when published as a Claude Artifact it can also be saved to the account
- Speed, volume, language and similar settings are remembered in the browser; light and dark themes; no network needed once generated

## Five principles the skill gives the agent

1. Re-layout is allowed when it makes the sheet easier to use
2. Fit everything on one screen of an ordinary landscape monitor whenever possible
3. Stay faithful to the user's content; apart from layout, change nothing without the user's permission, and say so **before** starting if some part cannot be done
4. Do not make legal determinations (copyright or otherwise) about the user's material on your own; if the agent has limits of its own, it states them as its own limits
5. Keep asking whether every way of making the goal easy for people has been tried

## Requirements

- The agent must be able to **run Python 3** (standard library only; no Pillow or numpy) and **see images**. Chat-only models without code execution cannot use it.
- macOS `sips` is used when present; otherwise pure-Python image code is used (PNG input; convert other formats to PNG first).

## Install

**Claude web / desktop**: download the ZIP from Releases and upload it under *Customize → Skills* (code execution must be on). If 1.x is installed, remove it first.

**Claude Code**: copy the skill folder into your personal skills directory:

```bash
git clone https://github.com/jinjin20220405/guitar-playalong-simulator.git
```

```bash
cp -r guitar-playalong-simulator/guitar-playalong-simulator ~/.claude/skills/
```

**Other agents**: put the `guitar-playalong-simulator/` folder where the agent can read it and tell it: "Read SKILL.md first and follow it."

## Use

Upload a guitar score image and say, for example:

> Turn this guitar score into a play-along simulator.

The agent first says how it will work and what it cannot do. For a long score it transcribes a few bars for you to check, then the whole piece, and hands back one HTML file plus a list of doubts. Check bar by bar against the original and listen; tell it the bar number of anything wrong.

## Scope and limits

- For guitar scores with tablature + jianpu (tablature alone also works); staff notation only is not supported
- Reading is done by the agent looking at the image and is not guaranteed; check every bar, especially on low-resolution scans; octave dots and fret numbers are the most common misreadings
- Guitar techniques (`h`/`p`/`s`/`b`/`v`/`harm`) and arpeggios (`a`/`au`) use synthesized approximations and differ from a real instrument; strums do not model force; accelerando, ritardando and fermatas are not played
- D.S., Coda and similar jumps must be written as a play order in the data
- The interface texts in the eight non-Chinese languages were translated by AI and have not been checked by native speakers; doubts, assumptions and other data are shown in the language they were written in

## Files

| Path | Purpose |
|---|---|
| `guitar-playalong-simulator/SKILL.md` | Instructions for the agent: principles, workflow, reporting |
| `guitar-playalong-simulator/references/` | Data format and reading rules |
| `guitar-playalong-simulator/scripts/` | `gsh.py` CLI entrypoint and modular core (`gsh_core.py`, `gsh_shorthand.py`, `gsh_compiler.py`, `gsh_vision.py`) |
| `guitar-playalong-simulator/template/` | Player template and the nine-language text table |
| `guitar-playalong-simulator/examples/` | A self-made test score and the player built from it (open it in a browser) |
| `guitar-playalong-simulator/tests/` | Automated tests (71 cases) |

## About the scores you use

This repository contains no songs; the only example is a self-made test score. Which score you turn into a simulator is your decision. The skill tells the agent not to make legal determinations about your material on its own and to state up front anything it will not do.

## License

MIT, see [LICENSE](LICENSE).
