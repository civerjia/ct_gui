"""The remote CTClient: a thin proxy that runs every call inside the backend.

    ct = CTClient("192.168.8.218", client_id="my_script")   # this is what you get

Every method call, property read and `with` block on `ct` is sent to the
backend, which executes it on a real CTClient of its own (ct/server/_remote.py)
and sends the result back -- the same value and type a local client would
have returned. The client's logic therefore runs as the BACKEND's code: when
the backend restarts on a new version, the next call this script makes uses
it. Before, every program importing CTClient had to be restarted as well.

What stays local:
  * static/class methods and constants (pure formulas, no hardware);
  * the FUNCTIONS a call is given (progress=..., on_armed=...): the call runs
    in the backend and calls them back here, in the calling thread. Only
    against a backend too old for callbacks does such a call run on a local
    client (this process's code, not the backend's).

Version: the proxy tells the backend which ct_gui it loaded; if that is not
the backend's, both sides warn -- the proxy itself is only updated by
restarting the program.

Liveness: a background thread pings the backend every PING_S. If this process
dies, the backend notices within ~15 s and closes the session as a crashed
script would be closed: open `with` blocks are exited (lease released,
teardown STOPs run) and the dead-man keepalive stops.

Opt out with CT_CLIENT_LOCAL=1 (environment), or CTClient(..., _local=True).
"""
from __future__ import annotations

import atexit
import inspect
import sys
import threading
import weakref
from http import HTTPStatus
from typing import Any

# Standard library only: the subset of `requests` this client uses (ct/_http.py).
# Named `requests` so every call site reads as before.
from ct import _http as requests  # noqa: N812

from ct.power_state import PowerState
from ct.remote_codec import decode, encode

from . import _base
from ct.failures import note_failure  # noqa: E402

PING_S = 3.0
"""Seconds between liveness pings to the backend. source: design choice; unit: s"""
_CONNECT_TIMEOUT_S = 5
"""HTTP connect timeout (and total timeout of short remote calls). source: design choice; unit: s"""
_READ_TIMEOUT_S = 30
"""HTTP read timeout of a remote call. source: design choice; unit: s"""
_BANNER_WIDTH = 78
"""Width of the '!' banner line printed for a stale-version warning. source: design choice (fits an 80-column terminal); unit: characters"""
_MY_VERSION: dict = {}
"""Cache of this process's loaded ct_gui version (filled by _my_version). source: runtime cache; unit: none"""


def _my_version() -> dict:
    """The ct_gui this process LOADED (computed once: files updated on disk
    after start do not change the code running here)."""
    if not _MY_VERSION:
        try:
            from ct import update
            _MY_VERSION.update(update.version())
        except Exception as exc:
            note_failure("_my_version: _MY_VERSION.update", exc)
            _MY_VERSION["tree"] = None
    return dict(_MY_VERSION)


def _warn_stale(client_id: str, j: dict) -> None:
    vc = j.get("version") if isinstance(j.get("version"), dict) else None
    if not vc or not vc.get("why"):
        return
    if vc.get("action"):
        # The backend says which side is behind and what to do (2026-10-28):
        # it used to call a client NEWER than the backend "OLD".
        msg = f"[ct] WARNING: {client_id!r}: {vc['why']} -- {vc['action']}."
    elif vc.get("stale"):           # an older backend: "stale" was all it said
        msg = (f"[ct] WARNING: {client_id!r} runs different ct_gui code than the backend "
               f"({vc.get('why')}). If the backend is the newer one, restart this program.")
    else:
        return
    print("\n" + "!" * _BANNER_WIDTH + "\n" + msg + "\n" + "!" * _BANNER_WIDTH, file=sys.stderr, flush=True)
    import logging
    logging.getLogger("ct_gui").warning(msg)

_BUILTIN_EXC = {e.__name__: e for e in (ValueError, TypeError, KeyError, IndexError,
                                        RuntimeError, AttributeError, TimeoutError,
                                        LookupError, ZeroDivisionError, OSError)}
"""Builtin exception classes by name, rebuilt on this side when the backend
reports one. source: Python builtins; unit: none"""


def _has_callable(v: Any) -> bool:
    if callable(v) and not isinstance(v, type):
        return True
    if isinstance(v, dict):
        return any(_has_callable(x) for x in v.values())
    if isinstance(v, (list, tuple, set, frozenset)):
        return any(_has_callable(x) for x in v)
    return False


class _RemoteCM:
    """Local handle for a context manager living in the backend session."""

    def __init__(self, proxy: "RemoteCTClient", cm_id: int) -> None:
        self._p, self._id = proxy, cm_id

    def __enter__(self):
        return self._p._rp_request({"kind": "enter", "cm": self._id})

    def __exit__(self, et, ev, tb):
        try:
            return bool(self._p._rp_request({"kind": "exit", "cm": self._id,
                                              "exc_type": et.__name__ if et else None,
                                              "exc": str(ev) if ev else None}))
        except Exception as exc:              # never mask the block's own exception
            if et is None:
                raise
            print(f"[ct remote] leaving the with-block on the backend failed: {exc}")
            return False


class RemoteCTClient:
    """See the module docstring. Behaves like CTClient; isinstance checks
    against CTClient are the one visible difference."""

    @classmethod
    def open(cls, local_cls, *args, **kwargs) -> "RemoteCTClient | None":
        """Build a proxy for local_cls(*args, **kwargs), or None when the
        backend has no remote API (older backend) -- the caller then falls back
        to a local client. local_cls is CTClient, handed in by CTClient.__new__
        so that this module never imports _client (that was an import cycle)."""
        backend_base = _base.backend_base
        try:
            bound = inspect.signature(local_cls.__init__).bind(None, *args, **kwargs)
        except TypeError:
            return None                        # let the local constructor report it
        bound.apply_defaults()
        a = bound.arguments
        base = backend_base(a["host"], a["port"])
        init = {"timeout": a["timeout"], "record": a["record"], "keepalive": a["keepalive"]}
        try:
            r = requests.post(base + "/api/remote/open",
                              json={"client_id": a["client_id"], "init": init,
                                    "version": _my_version()},
                              headers={"X-CT-Client": a["client_id"]}, timeout=(_CONNECT_TIMEOUT_S, _READ_TIMEOUT_S))
            if r.status_code != HTTPStatus.OK or not r.json().get("ok"):
                return None
            j = r.json()
            sid = j["sid"]
        except requests.exceptions.RequestException as exc:
            # Backend not up (not started yet, or restarting to update). A
            # LOCAL client here would run this program's start-up code for
            # good -- 2026-10-14 combined_backend could init while the backend
            # was down. Return a proxy with no session instead: its first call
            # opens one (the backend-restart path), until then calls raise
            # CTConnectionError as a local client's would.
            print(f"[ct remote] backend at {base} not reachable ({type(exc).__name__}); "
                  "the session opens at the first call", file=sys.stderr, flush=True)
            return cls(base, a["client_id"], init, None, local_cls)
        except Exception as exc:
            note_failure("open: requests.post", exc)
            return None
        _warn_stale(a["client_id"], j)
        p = cls(base, a["client_id"], init, sid, local_cls)
        p.__dict__["_rp_callbacks"] = bool(j.get("callbacks"))
        return p

    def __init__(self, base: str, client_id: str, init: dict, sid: str, local_cls=None) -> None:
        d = self.__dict__
        # The local client class (CTClient), for the calls that cannot be sent
        # and for telling methods from properties. Absent (None) in tests that
        # build a bare proxy; those calls then fail plainly.
        d["_rp_local_cls"] = local_cls
        d["base"], d["client_id"] = base, client_id
        d["_rp_init"], d["_rp_sid"] = init, sid
        # One HTTP session per script thread: calls from different threads go
        # out (and run in the backend) concurrently, as on a local client.
        d["_rp_tls"] = threading.local()
        d["_rp_kinds"] = {}
        d["_rp_local_client"] = None
        d["_rp_callbacks"] = False              # backend can call functions back
        d["_rp_stop"] = threading.Event()
        d["_rp_state"] = {"keepalive": False, "order": None}   # see _rp_reopen
        t = threading.Thread(target=RemoteCTClient._rp_pinger,
                             args=(weakref.ref(self), base, client_id, d["_rp_stop"]),
                             name="ct_remote_ping", daemon=True)
        t.start()
        weakref.finalize(self, RemoteCTClient._rp_close_session, base, client_id,
                         d["_rp_stop"], self._rp_sid_box())
        atexit.register(self._rp_atexit)

    # ── session plumbing ────────────────────────────────────────────────
    def _rp_sid_box(self) -> dict:
        box = self.__dict__.setdefault("_rp_box", {"sid": self._rp_sid})
        return box

    def _rp_atexit(self) -> None:
        RemoteCTClient._rp_close_session(self.base, self.client_id, self._rp_stop,
                                         self._rp_sid_box())

    @staticmethod
    def _rp_close_session(base: str, client_id: str, stop: threading.Event, box: dict) -> None:
        stop.set()
        sid = box.get("sid")
        if not sid:
            return
        box["sid"] = None
        try:
            requests.post(base + "/api/remote/close", json={"sid": sid},
                          headers={"X-CT-Client": client_id}, timeout=_CONNECT_TIMEOUT_S)
        except OSError:
            pass   # best effort at exit: the backend may already be gone; its session times out
        except Exception as exc:
            note_failure("remote session close", exc)

    @staticmethod
    def _rp_pinger(ref, base: str, client_id: str, stop: threading.Event) -> None:
        http = requests.Session()               # own session: requests is not thread-safe
        http.headers.update({"X-CT-Client": client_id})
        while not stop.wait(PING_S):
            self = ref()
            if self is None:
                return
            sid = self._rp_sid_box().get("sid")
            del self
            if not sid:
                continue
            try:
                http.post(base + "/api/remote/ping", json={"sid": sid}, timeout=_CONNECT_TIMEOUT_S)
            except Exception as exc:
                note_failure("_rp_pinger: http.post", exc)

    def _rp_reopen(self) -> None:
        """A new session for this proxy (the old one is gone: backend restart
        or a long silence). The new backend-side client is rebuilt to be the
        SAME client the script had:
          * its filament numbering is the one this script was using -- the
            backend restores its saved order only onto unchanged wiring, and
            adopting a different one would point the script's filament numbers
            at other filaments. Installed in the
            client only (as a local client always kept its own snapshot), never
            pushed to the backend;
          * if it was keeping the dead-man watchdog alive, it carries on, so
            filaments that were heating are not dropped to SLEEP."""
        r = requests.post(self.base + "/api/remote/open",
                          json={"client_id": self.client_id, "init": self._rp_init,
                                "version": _my_version()},
                          headers={"X-CT-Client": self.client_id}, timeout=(_CONNECT_TIMEOUT_S, _READ_TIMEOUT_S))
        j = r.json()
        if not j.get("ok"):
            raise _base.CTConnectionError(f"could not reopen the remote session: {j}")
        self.__dict__["_rp_callbacks"] = bool(j.get("callbacks"))
        _warn_stale(self.client_id, j)
        self._rp_sid_box()["sid"] = j["sid"]
        self.__dict__["_rp_sid"] = j["sid"]
        st = dict(self._rp_state)
        if st.get("order") is not None:
            self._rp_send({"kind": "call", "name": "_adopt_order",
                           "args": encode([{"ok": True, "order": st["order"], "epoch": None}]),
                           "kwargs": encode({})})
        if st.get("keepalive"):
            self._rp_send({"kind": "call", "name": "_ensure_keepalive",
                           "args": encode([int(PowerState.ACTIVE)]), "kwargs": encode({})})   # ACTIVE: energising
        print(f"[ct remote] backend session re-opened for {self.client_id!r}"
              + (" (filament numbering kept)" if st.get("order") is not None else "")
              + (" (watchdog keepalive resumed)" if st.get("keepalive") else ""), flush=True)

    def _rp_http(self) -> requests.Session:
        tls = self._rp_tls
        if getattr(tls, "http", None) is None:
            tls.http = requests.Session()
            tls.http.headers.update({"X-CT-Client": self.client_id})
        return tls.http

    def _rp_send(self, body: dict, path: str = "/api/remote/call") -> dict:
        """One raw request to the current session; returns the JSON reply."""
        ptid = threading.get_ident()
        payload = {**body, "sid": self._rp_sid_box().get("sid"), "ptid": ptid}
        try:
            r = self._rp_http().post(self.base + path, json=payload,
                                     timeout=(_CONNECT_TIMEOUT_S, None))
            return r.json()
        except KeyboardInterrupt:
            # Ctrl-C must stop the CALL, not just this wait: the backend raises
            # KeyboardInterrupt inside it so its own cleanup runs, as it would
            # have in this process. Then the interrupt carries on here.
            try:
                requests.post(self.base + "/api/remote/cancel",
                              json={"sid": payload["sid"], "ptid": ptid},
                              headers={"X-CT-Client": self.client_id}, timeout=_CONNECT_TIMEOUT_S)
            except Exception as exc:
                note_failure("_rp_send: requests.post", exc)
            raise
        except requests.exceptions.RequestException as exc:
            raise _base.CTConnectionError(f"backend unreachable at {self.base}: {exc}") from exc

    def _rp_callbacks_run(self, j: dict, fns: dict) -> dict:
        """The call asked for one of its functions: run it here, send back
        what it returned or raised, until the call answers with its result.
        Ctrl-C inside the function goes back as KeyboardInterrupt, so the
        call unwinds (its own cleanup runs) before it is raised here."""
        interrupted = None
        while j.get("callback"):
            cb = j["callback"]
            reply: dict = {"cid": cb["cid"]}
            try:
                fn = fns[int(cb["id"])]
                args = decode(cb.get("args") or [], self_obj=self,
                              make_cm=lambda i: _RemoteCM(self, i))
                kwargs = decode(cb.get("kwargs") or {}, self_obj=self,
                                make_cm=lambda i: _RemoteCM(self, i))
                reply["value"] = encode(fn(*args, **kwargs), self_obj=self)
            except KeyboardInterrupt as e:
                interrupted = e
                reply["exc"] = {"type": "KeyboardInterrupt", "message": str(e)}
            except Exception as e:
                reply["exc"] = {"type": type(e).__name__, "message": str(e)}
            j = self._rp_send(reply, path="/api/remote/callback")
        if interrupted is not None:
            raise interrupted
        return j

    def _rp_request(self, body: dict, fns: dict | None = None) -> Any:
        """Send one request to this proxy's session; decode the value or raise
        the error the backend reported. A session that no longer exists (the
        backend restarted -- e.g. to update itself) is reopened and the request
        sent again: it was never executed, so sending it again is safe."""
        for attempt in (1, 2):
            j = self._rp_send(body)
            if j.get("callback"):
                j = self._rp_callbacks_run(j, fns or {})
            if isinstance(j.get("state"), dict):
                self.__dict__["_rp_state"] = j["state"]
            if j.get("expired") and attempt == 1:
                if body.get("kind") in ("enter", "exit"):
                    # A with-block opened in the lost session cannot be resumed:
                    # its exit actions (lease release, teardown STOPs) did not
                    # run. Say so -- never pretend the block closed cleanly.
                    raise _base.CTError(
                        "the backend restarted inside this `with` block, so its exit "
                        "actions (lease release / STOP teardown) could not run there. "
                        "The backend's watchdog drops unrenewed ACTIVE to SLEEP and opens "
                        "the grid; check the rig state before going on")
                self._rp_reopen()
                continue
            if j.get("ok"):
                return decode(j.get("value"), self_obj=self,
                              make_cm=lambda i: _RemoteCM(self, i))
            exc_info = j.get("exc")
            if exc_info:
                name, msg = exc_info.get("type", "Error"), exc_info.get("message", "")
                cls = getattr(_base, name, None)
                if isinstance(cls, type) and issubclass(cls, Exception):
                    raise cls(msg)
                if name in _BUILTIN_EXC:
                    raise _BUILTIN_EXC[name](msg)
                raise _base.CTError(f"{name}: {msg}")
            raise _base.CTError(j.get("error") or f"remote call failed: {j}")
        raise _base.CTConnectionError("remote session could not be reopened")

    def _rp_cls(self):
        """The local client class handed in at open()."""
        cls = self.__dict__.get("_rp_local_cls")
        if cls is None:
            raise _base.CTError("this remote proxy was built without its local client class")
        return cls

    def _rp_local(self):
        """A local client for the calls that cannot be sent (they carry a callable)."""
        c = self.__dict__["_rp_local_client"]
        if c is None:
            host, port = self.base.split("//", 1)[1].rsplit(":", 1)
            c = self._rp_cls()(host, port=int(port), client_id=self.client_id, _local=True,
                         **self._rp_init)
            self.__dict__["_rp_local_client"] = c
        return c

    def _rp_kind(self, name: str) -> str:
        kinds = self.__dict__["_rp_kinds"]
        if name in kinds:
            return kinds[name]
        static = inspect.getattr_static(self._rp_cls(), name, None)
        if isinstance(static, property):
            k = "property"
        elif isinstance(static, (staticmethod, classmethod)):
            k = "local"
        elif inspect.isfunction(static):
            k = "method"
        elif static is not None:
            k = "local"                          # a class constant
        else:
            k = self._rp_request({"kind": "describe", "name": name})
        kinds[name] = k
        return k

    # ── the API surface ─────────────────────────────────────────────────
    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        kind = self._rp_kind(name)
        if kind == "local":
            return getattr(self._rp_cls(), name)
        if kind in ("property", "value"):
            return self._rp_request({"kind": "get", "name": name})
        if kind == "missing":
            raise AttributeError(f"CTClient has no attribute {name!r}")

        def method(*args, **kwargs):
            if (_has_callable(args) or _has_callable(kwargs)) and self._rp_callbacks:
                fns: dict = {}

                def reg(fn):
                    fns[len(fns) + 1] = fn
                    return len(fns)
                return self._rp_request(
                    {"kind": "call", "name": name,
                     "args": encode(list(args), self_obj=self, register_fn=reg),
                     "kwargs": encode(kwargs, self_obj=self, register_fn=reg)}, fns)
            if _has_callable(args) or _has_callable(kwargs):
                # Older backend, no callbacks: this one call runs here.
                # The local client keeps its own copy of the filament order,
                # read once. Every other call runs in the backend session, so
                # an order set through this object (or by anyone) after that
                # read left the two on DIFFERENT orders: 2026-10-08 the
                # pre-heat (active_one, in the session) went to filament 60
                # and the fire (fire_single_pulse with on_armed, local) to 61.
                # Re-read the order the backend has in force before every
                # local call so both paths translate filament numbers alike.
                local = self._rp_local()
                local.reload_filament_order()
                return getattr(local, name)(*args, **kwargs)
            return self._rp_request({"kind": "call", "name": name,
                                     "args": encode(list(args), self_obj=self),
                                     "kwargs": encode(kwargs, self_obj=self)})
        method.__name__ = name
        return method

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self.__dict__ or name.startswith("_rp_"):
            self.__dict__[name] = value
            return
        self._rp_request({"kind": "set", "name": name, "value": encode(value, self_obj=self)})

    def __repr__(self) -> str:
        return f"<CTClient {self.client_id!r} -- remote, runs in the backend at {self.base}>"

    def __dir__(self):
        return sorted(set(dir(self._rp_cls())) | set(self.__dict__))
