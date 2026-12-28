# Changelog

All notable changes to this integration are documented here.
This project follows [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-27

### Fixed
- **Songs "played" with no sound.** The controller has a playback mode (param 85,
  the routes table) and only mode 10 sends song files to the keys. Web-app
  calibration, practice and record screens switch it (29 = "MIDI Out Adjust"
  sends notes to the MIDI jacks only) and it stays there, even across a power
  cycle. Every play now checks the mode and resets it to 10 first, as the QRS web
  app does, and fails with an error if the controller won't switch.
- A frozen song position is reported as `buffering`, not `playing`.
- Wi-Fi dropouts under 2 minutes keep the last state instead of flipping every
  entity to `unavailable` on one missed poll.

### Changed
- Browse, search, playlists and next / previous offer only songs unlocked on the
  piano. The whole QRS catalog is on the SD card, but the controller stops a
  locked song after a 90 second preview. Playing a locked song by id is refused.

### Added
- Sensors: player status (the controller's own error text) and unlocked songs.
- `player_status` and `playback_mode` attributes on the media player.

## [0.2.2] - 2026-10-04

### Fixed
- `media_position_updated_at` was stamped with the poll time on every poll
  (every 2 s while playing *or paused*), so an idle, paused piano pushed a
  state change to every open dashboard ~30 times a minute. The position and
  its timestamp are now a snapshot that is only re-taken when the player
  state changes or playback drifts more than 2 s from where Home Assistant
  would extrapolate it (seek, track change, stall).

## [0.2.1] - 2026-09-05

### Fixed
- `async_setup_entry` crashed with `FileExistsError` when the
  `.storage/qrs_pno3` directory already existed (i.e. removing and re-adding
  the integration, or a second config entry). The redundant `os.makedirs` call
  passed `True` as `mode` instead of `exist_ok`; directory creation is now left
  to the library layer, which does it correctly.

## [0.2.0] - 2026-09-05

Clean tag that folds in the CI configuration landed after `v0.1.0`; no
integration code changes.

- CI: scope `ruff` to `custom_components/qrs_pno3`; ignore the HACS `brands`
  check (no `home-assistant/brands` entry yet — not required for
  custom-repository installs).
- `ruff.toml`: exclude `research/` (reverse-engineering notes + probe scripts).

## [0.1.0] - 2026-09-05

Initial release.

- `media_player` entity: play / pause / resume / stop / seek, next / previous,
  volume, mute, repeat, shuffle, turn on/off, browse & play by
  playlist / artist / album / genre, `play_media` by musicId or search text.
- Local SQLite mirror of the on-piano catalog (~14k songs) + metadata +
  playlists, built from `music_stream.php` / `tags.php` / `playlist.php` and
  auto-synced when the controller bumps `libraryVersion` / `tagVersion`.
  Independent of Home Assistant's recorder backend.
- Services: `refresh_library`, `play_song`, `send_command`,
  `set_tempo` / `set_transpose` (experimental), `clear_faults`.
- Diagnostic sensors (faults, warnings, library/tag version, song count,
  download progress), rail-power switch, clear-faults / panic-stop /
  refresh-cache buttons, disabled-by-default tempo/transpose numbers.
- Adaptive local polling (~2 s playing, ~30 s idle), config + options flow,
  diagnostics, per-entry cache cleanup on removal.

### Known limitations
- Tempo / transpose writes are accepted by the controller but have no observed
  runtime effect (exposed read-only).
- `turn_off` is best-effort: the controller de-energises the solenoid rails on
  its own idle timer.
- Next / previous is implemented client-side (no server-side command).
