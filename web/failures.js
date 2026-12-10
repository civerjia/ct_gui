// A request or read that failed and fell back to "unknown" -- recorded, never
// silent (the GUI's twin of ct/failures.py). The fallback itself stays where it
// is (blank reading, keep the last value, try again next poll); this only makes
// the failure visible in the browser console, once per place per interval with
// the number of repeats, so a backend that is down for a while is one line.

/** Same place's failures are logged at most this often. source: design choice (polls run every 1-10 s). unit: ms. */
const FAILURE_LOG_INTERVAL_MS = 60000;

/** where -> {n: failures since the last line, at: Date.now() of that line}. */
const seen = new Map();

export function noteFailure(where, err) {
  const now = Date.now();
  const s = seen.get(where) || { n: 0, at: null };
  s.n += 1;
  seen.set(where, s);
  if (s.at !== null && now - s.at < FAILURE_LOG_INTERVAL_MS) return;
  const repeats = s.n;
  s.n = 0;
  s.at = now;
  const more = repeats > 1 ? ` (${repeats} times since the last report)` : '';
  console.warn(`${where} failed: ${(err && err.message) || err}${more}`, err);
}
