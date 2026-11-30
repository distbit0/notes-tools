# Decision Log

## Local habit store

- `active_habits.json` owns editable active definitions and `habits_store.json` owns archived definitions and completion history. Both are ignored local runtime data; there is no TickTick synchronization fallback.
- Schema or identity ambiguity is an explicit error. Priority updates merge by habit ID while preserving unrelated records.

## Persisted daily delivery schedule

- Each due habit receives one or more randomly timed triggers from 06:00 through 12:00. `.habit_trigger_schedule` persists each output channel's delivery separately so a pending channel cannot repeat already delivered ones.
- `writeToMd`, desktop notification, and text-to-speech are independent outputs. Completion remains based on all configured daily triggers, not one particular channel.
- Dynamic source-backed habit text and a randomly selected TTS voice are materialized once per trigger and persisted in the ignored daily schedule. All output channels and delivery retries therefore use the same text and voice, while the next trigger gets fresh source sampling, LLM variation, and voice selection.
- Dynamic source sampling uses a random contiguous window rather than shuffled fragments. This keeps local context and source order while allowing every line inside oversized sections to be selected. Generated length remains a prompt-level judgment rather than a post-generation rejection condition.
- Dynamic transformations must represent every supplied source item. Completeness outranks target length and prose quality; the model may combine genuine repetition but must not omit, soften, sanitize, or resolve content according to its own political, moral, factual-quality, or stylistic judgment.

## Audio delivery is gated, not degraded

- Habit audio is exclusively for the XM6 identified by its configured Bluetooth MAC address. A generic Bluetooth check is insufficient: the JBL Clip 5 must be rejected too. Losing the XM6 default sink cancels the current reminder and leaves it pending for replay, rather than continuing on another output. A missing custom audio file is an error and never falls back to generated speech or laptop speakers.
- Habit audio plays only while the user is at the laptop: xfce4-screensaver inactive and the DPMS monitor on. Lock state comes from xfce4-screensaver `GetActive`, not logind's `LockedHint`, which stayed `no` through a 7-hour lock on 30 Nov 2026. DPMS alone is not enough either: the display reported `Monitor is On` throughout that lock. An unreadable state blocks audio, because playing to an absent user is the failure being prevented. A skipped trigger stays pending and plays on a later run once the screen is unlocked, rather than being dropped for that minute.
- Playback-speed configuration applies only to generated TTS. Custom MP3 habit audio always plays at its native 1x speed.
- Playback is sequential under a process lock because the every-minute scheduler can otherwise overlap long batches. Phone audio is paused once around the whole batch and resumed once afterward.
- Project audio-control configuration comes from the ignored `.env`, and generated speech is cached locally to avoid repeated API spend.
- `[[PAUSE]]` is a provider-independent TTS control marker. Each non-empty segment is synthesized and cached independently, then playback inserts the globally configured pause without speaking or displaying the marker.
