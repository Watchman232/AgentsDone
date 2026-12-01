# Changelog

## Unreleased

- DeepSeek Harness desktop builds (bundle id `dsh-tauri`) jump back correctly; the bundled DSH Tauri runtime is also found for approval reminders
- An empty `bundleId` no longer overwrites a known one
- `CodexWatcher` adds a lightweight 1.5s polling fallback alongside `FSEventStream` so long-lived appended Codex Desktop logs are never missed
- The panel follows the screen where the cursor is (fixing stacked multi-display placement on macOS 26 so clicking on a secondary display no longer jumps to the main display)
- UI & product polish: native app icons for installed agents (with monogram fallback), Action Needed / Running section grouping, inline single-item dismiss, pulsing running indicator, muted/snoozed banner, Markdown preview cleanup, and `.regularMaterial` panel & pill styling

## 0.3.21

- The whole interface is localized: English by default, Chinese when the system language is Chinese
- `AGENTSDONE_LANG=zh|en` forces a language (used for the screenshots)
- Screenshots in both languages: `docs/` for English, `docs/zh/` for Chinese

## 0.3.20

- Configurable completion sound (Glass / Ping / Tink / Submarine / none)
- "Snooze 30 minutes" for meetings
- Option+Command+A opens the panel from anywhere (Carbon hotkey, no accessibility permission)
- Nothing pops up or rings while the screen is locked; sessions still land in the list
- Added CHANGELOG and an issue template

## 0.3.19

- Completion pills queue instead of overwriting each other when several sessions finish together
- Pills are clickable and jump back to that session (the panel now accepts the first mouse click)
- Settings gained "try a reminder", which pops two samples so you can check the sound and the pill
- Settings gained Diagnostics: per agent, whether its data is readable, copyable in one click
- `--diagnose` prints the same summary from the command line
- Install output now leads with the self-check and warns that Claude Code needs a new session
- English README

## 0.3.18

- Antigravity support
- "Time to rest" empty state
- Configurable data directories; hardcoded paths removed

## 0.3.17

- Session titles in the list (Codex from its state database, DSH from its cache)
- Remote SSH support: tails remote logs incrementally, the script arrives over stdin and never touches disk
