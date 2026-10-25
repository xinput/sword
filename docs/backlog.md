# Backlog

Ideas and follow-ups that are not scheduled yet. Phase 3 scope is in the v1 spec's phase table.

## Phase 3

### Allow the Android TV remote IME bridge as a temporary keyboard

Typing on the TV from a phone (Google TV app, iPhone Control Center remote) switches the default IME to
`com.google.android.tv.remote.service/.ImeBridgeService`. It often stays active afterwards.

sword then plans `set_ime` back to the profile keyboard. Seen on Deck on 2026-10-25: 1 planned, before = the bridge,
after = LeanKey. With `drift_schedule` on, every phone input would show up as drift and send a ntfy message.

Idea:

- A list of tolerated temporary IMEs, default `com.google.android.tv.remote.service/.ImeBridgeService`, configurable
  in `config.yaml`.
- While one of them is active:
  - **check:** not drift, at most an info line.
  - **plan/apply:** still sets the profile keyboard, so the next weekly apply restores LeanKey.
- Tests: planner, `drift.classify`, notices.
