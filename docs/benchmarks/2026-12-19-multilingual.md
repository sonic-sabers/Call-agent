# Hindi–English voice and numbers — 19 December 2026

Scribe v3 Live uses multilang_mode=true, primary language en and secondary language
hi, retaining existing semantic turns, Krisp BVC, raw verbatim output and Zara.
The compatibility adapter sends realtime secondary_languages query values, not
the batch-only secondary_language_codes/numbers_format fields. Raw transcripts
may contain number words or digits; no application transcript conversion occurs.

Voice instructions follow English, Hindi or Hinglish. Hindi input adds an explicit
per-turn Hindi reply directive after a phone-only test initially answered in
English. Hindi sentence punctuation (।) now releases completed sentences to TTS.
Clear catalog city selections can acknowledge in Hindi when the prior turn was
Hindi. Realtime alternate-mode instructions no longer force English; its optional
transcription language pin is omitted in multilingual mode. Alternate realtime
speech was not separately tested; live measurements below use Scribe/Zara cascade.

Number policy requires ISO dates, integer counts and Latin digit-string phones
in tool arguments, preserving identifiers and asking about ambiguous values.
Written tool-grounded money uses INR with numerals. TTS reads Hindi/English phone
numbers digit by digit (including +91), treats amounts separately from phone
identifiers, and renders currency fractions as rupees/paise. Hindi dates/counts
remain numerals for native Hindi speech. Numeric money guards normalize Hindi
and Latin digits with decimal precision, check Hindi rupee suffixes, and reject
unverified amounts. Hindi/Hinglish paid-confirmation claims remain gated on
actual successful payment. Existing privacy, card and dispatch gates remain.

## Live checks

- Mixed Hindi/English booking: raw transcript retained “Coors”, 27 December,
  29 December and Hindi “दो लोगों”. The availability proposal correctly supplied
  city Coorg, check_in 2026-12-27, check_out 2026-12-29, occupancy 2, rooms_count 1.
  The resulting reply was Hindi/Hinglish and audio reached the RTC receiver.
  Coorg was still not transcribed exactly; this does not establish proper-name
  accuracy. One additional “हाँ...” segment also appeared in this replay.
- Hindi spoken phone digits: Scribe returned the complete synthetic number once
  as digits and once as Hindi number words; both represented 9876543210. The final
  Hindi reply read it back and asked for confirmation. A subsequent model-only
  confirmation probe produced one correct digit sequence without duplication:
  “आपका नंबर नौ आठ सात छह पाँच चार तीन दो एक शून्य है, यह सही है?”
- English regression: “Who’s this?” still transcribed correctly and used the
  cached identity answer.

Observed received-audio latency: 4.408 s for booking, 5.525 s for the final Hindi
phone check, and 1.580 s for English identity. This feature does not establish
one-second Hindi/dynamic replies. Phone STT delay in the final replay was 2.219 s.
An initial probe immediately after restarting the API hit a startup connection
race; it was repeated after /health returned 200.

Validation: 97 Python tests cover multilingual wire parameters, raw input
preservation, Hindi per-turn language selection, digit and country-code reading,
rupees/paise, Hindi sentence streaming, unverified money and unpaid confirmation
rejection. These are synthetic calls and functional checks, not accuracy claims
for the user's accent, noisy room or microphone. No holds or payments were made.

[Full results](2026-12-19-multilingual.json).
[Realtime language options](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/language-options),
[batch-only number formatting](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/batch/number-and-language-options).
