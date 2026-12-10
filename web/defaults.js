// Rig defaults from the backend (ct/defaults.py via GET /api/defaults) -- the
// GUI's ONE source for them, shared by every page module. The GUI carries no
// copy of these numbers: a change in ct/defaults.py reaches it unedited.
import { getJ } from './net.js';

let pending = null;

// The defaults, fetched once; null while the backend cannot be read (the next
// call asks again). A caller that needs a value must treat null as "unknown"
// and refuse, never fall back to a number of its own.
export function rigDefaults() {
  if (!pending) {
    pending = getJ('/api/defaults').then((j) => {
      if (j && j.ok) return j;
      pending = null;
      return null;
    });
  }
  return pending;
}
