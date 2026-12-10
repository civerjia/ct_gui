# API reference — constructor, connection, active list, filament order

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

## API reference

### Constructor

**`CTClient(host="localhost", port=8770, client_id="ct_simple_control", timeout=5.0, record=True, record_dir=None, keepalive=True)`**
— Create a client bound to one backend instance. Creating a `CTClient` does
NOT connect to hardware by itself — the backend must separately connect a
controller to the ESP32 bridge (via the GUI, or `ct.connect(...)` — see
[Connection](#connection) right below).

```python
from ct_simple_control import CTClient

# host is backend.py's own "shared API" IP (its startup banner) — NOT the
# ESP32's IP. Only needed when your script runs on a different machine;
# same-machine scripts can just use CTClient() (defaults to localhost:8770).
ct = CTClient(host="192.168.50.112", port=8770,
              client_id="soak-test-script", timeout=5.0)
```

- `host` / `port`: where the **backend** (not the ESP32) is listening —
  see [Starting the backend](../CT_SIMPLE_CONTROL_README.md#starting-the-backend) for how to read this
  off its startup banner.
- `client_id`: identifies this script in the backend's client list and
  lease log — pick something descriptive so operators can tell your script
  apart from the GUI or other scripts (see `GET /api/clients`).
- `timeout`: default per-request timeout in seconds; some calls
  (`fire_single_pulse`, `idle_all`, `hv_grid_set_all`) override this with
  a longer built-in timeout since they take longer on real hardware.
- `record`: append every call this script makes, with its **full result**, to
  `logs/client/ct_client_YYYY-MM-DD.jsonl` next to `ct_simple_control.py`
  (`ct.record_path` is today's file). This is the only place results computed
  here — `emission_ma`, pulse events, verdicts — are kept after the script
  exits; `backend.log` records only what was commanded. `record_dir` moves it,
  `record=False` turns it off. See "Logs" in [GUI_REFERENCE.md](../GUI_REFERENCE.md#logs).
- `keepalive`: renew the backend's dead-man watchdog while this client has
  something energised — see `safety()`.

### Connection

Binding a controller to the ESP32 bridge is separate from creating a
`CTClient` — do this once per backend process lifetime (it survives until
the backend restarts, or `disconnect()` is called). Skip this section
entirely if the GUI (or another script) already connected the controller
you need — `status()` tells you either way.

**`connect(controller, host)`** — Bind `controller` (1 or 2) to the ESP32
bridge at `host`. `host` here is the **ESP32's own IP** (e.g.
`192.168.50.173`) — different from `CTClient`'s own `host` argument, which
is `backend.py`'s address (see [Constructor](#constructor) above; don't mix
these up). Does not raise — check `"ok"`; `False` if the ESP32 is
unreachable or its single TCP client slot is already held by someone else.

```python
r = ct.connect(1, "192.168.50.173")
if not r["ok"]:
    print(f"connect failed: {r['error']}")
```

**`disconnect(controller)`** — Release the bridge connection, freeing the
ESP32's single-client TCP slot so another host (or the GUI) can connect.

```python
ct.disconnect(1)
```

**`status()`** — Check what's currently connected before doing anything
else. Good first call in any script.

```python
s = ct.status()
print(s)
# {"controllers": {"1": {"connected": True, "host": "192.168.50.173", ...},
#                   "2": {"connected": False, "host": None, ...}},
#  "master": 1, "lock": {"held": False, ...}, "you": "ct_simple_control"}
if not s.get("controllers", {}).get("1", {}).get("connected"):
    ct.connect(1, "192.168.50.173")
```

**`present_filaments()`** — Live-scan every connected controller for
physically-present boards and return the filaments found, **in your own
numbering (USER_INDEX)** like every other read on this client. The dead
mask is **physical** (see [dead mask](api_lease_and_safety.md#dead-mask)), so cross the list with
`ct.to_physical(...)` before it becomes a dead-mask entry.
**Slow** (a few seconds per controller — it sleeps every board to power the
presence-sense rail, then re-scans I2C) and leaves touched boards at SLEEP
afterward, so run it once at setup, not in a polling loop. This pairs
naturally with the [dead mask](api_lease_and_safety.md#dead-mask) — auto-populate it from what's
actually plugged in instead of hand-maintaining a list:

```python
present = set(ct.to_physical(ct.present_filaments()))   # physical numbers
# Everything not physically present, marked as do-not-energise. NOTE this is
# YOU deciding to disable those slots, not an automatic link: the entries
# persist and will NOT clear themselves when a board is re-seated, because
# dead is about the filament and presence is about the board. Re-seated a
# board? remove_dead() those indices.
ct.set_dead(set(range(96)) - present,
            reason="no board present at scan time")
print(f"{len(present)}/96 filaments present; dead mask: {sorted(ct.dead)[:10]}...")
```

### Active-list mapping

Which global filament (0–95) sits at which physical power slot — the
host-owned "active-list" model every other method's filament→board
resolution is built on. Every filament is assigned to controller 1, 2, or
left unassigned; within a controller, filaments pack into power slots
(`channel*8 + position`) in **ascending filament order** — this model does
not support an arbitrary custom slot order, only which controller a
filament lands on. Changing this mapping is a structural change to the
whole rig's board layout — everything downstream (currents cache, HV grid
addressing, schedules) depends on it, so `download()` again after changing
it, before firing anything.

**`get_mapping()`** — Read the current mapping.

```python
m = ct.get_mapping()
mp = m["mapping"]
print(mp["counts"])          # {"1": 48, "2": 48} — filaments per controller
print(mp["group_size"])      # alternating-group size (default layout)
print(mp["overflow"])        # {"1": [...], "2": [...]} — assigned past slot 63, can't fire
for row in mp["filaments"][:3]:
    print(row)
    # {"filament": 0, "controller": 0, "slot": 0, "channel": 0, "position": 0}
    # controller is 0-based (0 or 1) here, or None if unassigned
```

**`set_mapping(assignment=None, group_size=None, skip_channels=None, upload=True)`**
— Edit the mapping. Pass any combination of:

- `assignment`: `list[96]` of `0`/`1`/`None` — which controller (0-based)
  each global filament belongs to.
- `group_size`: reset to the default alternating-group pattern instead of a
  custom assignment.
- `skip_channels`: `{"1": [chan_idx, ...], "2": [...]}` (0-indexed channels
  to treat as broken/empty — filaments skip over them when packing into
  slots) — or a flat list applied to both controllers.
- `upload` (default `True`): also push the new active-list + channel mask
  to every connected controller immediately.

Invalidates the host-side currents-download cache automatically (remapping
moves filaments between boards, so cached idle/active mA per filament are
no longer meaningful) — the next `download()` re-sends them.

```python
# Mark channel index 4 (CH5) as broken on controller 1 — filaments skip
# over it and pack into the remaining good channels instead
ct.set_mapping(skip_channels={"1": [4]})

# Reset to a plain 8-filament alternating group size
ct.set_mapping(group_size=8)

# Fully custom: filaments 0-47 -> controller 1, 48-95 -> controller 2
ct.set_mapping(assignment=[0]*48 + [1]*48)
```

**`filament_to_board(filament)`** — Forward lookup: global filament index
→ physical board location. Returns `None` if unassigned or overflowed past
the usable slots (see `get_mapping()`'s `"overflow"`).

```python
b = ct.filament_to_board(5)
print(b)   # {"controller": 1, "channel": 0, "position": 5, "slot": 5}
```

**`board_to_filament(controller, channel, position)`** — Reverse lookup:
physical board location → global filament index. Returns `None` if that
slot is unassigned.

```python
fil = ct.board_to_filament(1, 0, 5)
print(fil)   # 5
```

### Filament order swap

A **purely client-side** index remap — distinct from
[active-list mapping](#active-list-mapping) above, which is the *backend's*
hardware mapping. This is a simple software-level swap for when boards
were physically wired in a different order than you'd naturally number
them — e.g. filament 5 is actually the board wired where you'd expect
filament 8 to be. It never touches the backend or the RP2350's own
mapping; it's just a translation table this `CTClient` instance applies
transparently.

**Once set, keep using your own (logical) numbering everywhere** — the
dead mask, single-filament calls, batch calls, reads, `fire_single_pulse`,
everything. Every method transparently translates your logical index to
the physical one right before talking to hardware, and translates any
filament-indexed data in the *response* back to logical before handing it
to you. You never need to translate anything yourself.

**`set_filament_order(order)`** — Define the mapping, explicitly.

`order` is a sequence of **exactly 96** integers: `order[i]` is the physical
filament that your logical filament `i` refers to. The whole table is stated,
not a diff.

```python
order = CTClient.identity_order()     # [0, 1, 2, ..., 95]
order[5], order[8] = 8, 5             # state BOTH directions yourself
ct.set_filament_order(order)

ct.active_one(5, current_ma=2900)      # actually commands physical filament 8
ct.active_one(8, current_ma=2900)      # ...and this one commands physical 5
ct.read_filament_current(5)            # actually reads physical filament 8,
                                        # returned to you keyed as "filament 5"
ct.fire_single_pulse(filament=5)       # fires physical filament 8
```

**It must be one-to-one, and that is checked.** Every filament `0..95` has to
appear exactly once. The mapping has to be reversible: this client translates
your indices to physical ones on the way out and back to yours on the way in,
and that round trip is only unambiguous if no two logical filaments claim the
same physical board. A `ValueError` names the offending entries:

```python
bad = CTClient.identity_order()
bad[5] = 8                     # one-way: physical 8 now claimed by 5 AND by 8
ct.set_filament_order(bad)
# ValueError: mapping is not one-to-one — physical 8 claimed by both
#             logical 5 and 8. Every filament 0..95 must appear exactly once...
```

Wrong length, a value outside `0..95`, and duplicates are each rejected with
the specific entries listed. Any permutation is legal, not just pairwise
swaps — a 3-cycle (`1→2→3→1`) is one-to-one and accepted.

> **Partial mappings are no longer accepted.** The old dict form (`{5: 8}`,
> applied in both directions for you) is rejected with a message pointing at
> the list form. That convenience is exactly what made a table uncheckable:
> the entries you left out are the ones a conflict would hide. Passing a dict
> now raises; passing `None` or `[]` still clears to identity.

If only ONE of the two filaments is really misplaced, this is the wrong tool —
you would be remapping a second filament that was fine, and on the HV path
that means energising a board you didn't name. Fix the active-list
[mapping](#active-list-mapping) instead; that's the layer that describes which
physical board a filament index means.

Pass `None` (or `[]`, or `{}`) to clear back to identity:

```python
ct.set_filament_order(None)
```

**`get_filament_order()`** — the current mapping as an explicit 96-entry list.

```python
print(ct.get_filament_order())   # [0, 1, 2, 3, 4, 8, 6, 7, 5, 9, ...]
```

It always round-trips: whatever this returns is accepted by
`set_filament_order()` unchanged, and it is the identity list when no
remapping is set.

**What's covered**: every filament-taking method — `stop_one`/`sleep_one`/
`standby_one`/`idle_one`/`active_one`/`voltage_one`, `stop_all`/`sleep_all`/
`standby_all`/`idle_all`/`active_all`/`voltage_all` (including `currents`/
`millivolts` dict keys), `hv_grid_set`/
`hv_grid_set_all`/`hv_grid_off_all`/`hv_grid_status`, `get_ocp_threshold_one`/
`set_ocp_threshold_one`/`_all`, `read_board_status`,
`read_filament_current`/`read_filament_currents`,
`read_filament_voltage`/`read_filament_voltages`,
`filament_to_board`/`board_to_filament`, `fire_single_pulse`, and the
low-level `shv_set_entry`/`shv_status`/`shv_pulse_log`.

**The dead mask is the exception: it is PHYSICAL** (the hardware filament
number, FID). `set_dead`/`add_dead`/`remove_dead` and `ct.dead` all use
physical numbers and are never translated through the order, so they mean the
same filaments whether `set_filament_order()` runs before or after them. (They
used to be translated at call time: on 2026-10-02 a second `set_dead` after
an order swap freed two broken boards and blocked three good filaments.) Use
`ct.to_physical([...])` / `ct.to_user([...])` to convert.

```python
ct.set_filament_order({5: 8})
ct.set_dead([6], reason="...")   # blocks PHYSICAL filament 6, whatever the order

# Verify the round-trip:
board = ct.filament_to_board(5)              # physical 8's board location
back  = ct.board_to_filament(board["controller"], board["channel"], board["position"])
print(back)   # 5 -- reverse-translated back to your logical number
```

#### The backend holds it, and keeps it across a restart

The order used to be a CTClient attribute, so every script silently started at
identity. The **backend** holds it now: a new client inherits whatever the last
one set — and since 2026-10-05 it is **saved to disk** (`state/filament_order.json`,
next to the dead mask), so a backend restart keeps it too.

It is saved together with the **wiring it was set for** (every controller's
active list). On start-up it is restored only onto that same wiring; if the
mapping has changed since, the backend starts at identity and logs why. The
reason: a stale permutation on a rewired backplane sends every command to the
wrong filament, and nothing announces it — every index stays in range and every
call succeeds. `filament_order_status()` / `GET /api/filament-order` also report
`mapping_changed: true` if the wiring changes while an order is set.

The backend only REMEMBERS it — every endpoint still speaks FID, and this
client still does the crossing.

**Your snapshot does not move.** The client reads the order once and does not
re-poll. Every index it sends or receives is crossed through that table, so a
table that changed halfway through a loop would issue some commands under the
old lens and some under the new, with nothing in any result saying which.

- **`reload_filament_order()`** — deliberately re-sync, at a point you know no
  partially-issued operation is in flight.
- **`filament_order_status()`** — compare your snapshot against the backend's
  live order. `backend_restarted=True` means the backend restarted since this
  client took its snapshot (the epoch changes on every start). It normally
  restored the same order from disk; if it did not (the wiring changed), the
  two differ and the NEXT script to start gets identity — re-apply if the order
  still reflects the hardware.

Validation runs on both sides. A rejected write leaves your local table alone:
continuing under a mapping the backend does not have is how two scripts end up
disagreeing about which filament is which.
