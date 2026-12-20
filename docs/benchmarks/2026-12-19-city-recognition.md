# City recognition and menu-loop fix — 19 December 2026

In room cs-voice-9gu0y0, raw Scribe commits repeatedly said “Good, good.” and
“Good girl.” where the user reported saying Coorg. No confirmed Coorg string
reached the city-selection logic. Logs alone cannot establish whether the
microphone/device, browser processing, codec/network path or ASR caused this.

The application had a separate deterministic bug: after any earlier booking
intent, _required_location_question returned the city menu for every later input
until a city matched, bypassing the model even for unrelated questions. It now
only supplies an initial prompt. A real model probe still repeated the menu,
so an output check now replaces repeated city-menu questions with one spelling/
hotel-name clarification and then an offer of human help. Valid city names are
never inferred by rewriting a similar-sounding raw transcript.

Browser microphone capture now requests echo cancellation, noise suppression
and automatic gain. Artificial ventilation noise and mains hum previously
played throughout calls were removed. The selected microphone's actual label
is displayed and actual browser settings are logged. Raw Scribe recognition
still uses no keyterms, previous-text hints or transcript correction.

The console offers catalog-derived city buttons as an explicit fallback. A
selection sends a reliable room data packet to the current agent. The worker
accepts only a valid catalog city from the joined caller, interrupts the old
reply and supplies that explicit city as new user input. The console marks it
“selected”, separate from raw microphone transcript. No voice word such as
“Good” is silently mapped to Coorg.

Validation: 88 Python tests pass. Regression tests cover forwarding unrecognized
raw text to the model, preserving that text and leaving the property unset,
answering later questions instead of forcing the menu, blocking repeated model
menus, selecting a clear Coorg after the greeting, and rejecting invalid or
foreign-participant selection packets.

An isolated headless Brave client with a silent synthetic microphone completed a
real LiveKit call (cs-voice-x03b1h), clicked Coorg and received:
“Perfect, Coorg it is, at Cliffside Saffron Villa. What dates would you like for
your stay?” Actual browser capture settings were 48 kHz mono with echo
cancellation, noise suppression and automatic gain all true. No browser errors.
This validates the selection path and capture configuration, not recognition
accuracy for the user's microphone/accent. That remains unverified.
