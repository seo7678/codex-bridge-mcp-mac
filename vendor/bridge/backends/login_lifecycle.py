"""Shared loopback listener lifecycle, independent of OAuth provider protocols."""

import errno
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _CallbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = (os.name != "nt")
    allow_reuse_port = False
    companion = None


class _CallbackServerV6(_CallbackServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class LoopbackLoginLifecycle:
    """One pending login and its listener/timer, guarded by a registration claim.

    Providers supply ``_login_kind``, ``_login_error`` and ``_finish_message``;
    they build the login record and handle the callback protocol themselves.
    The policy flags preserve existing provider-specific teardown/reporting.
    """

    _background_shutdown = False
    _cancel_current_timer = False
    _pending_private_window = False

    def __init__(self):
        self._lock = threading.RLock()
        self._login = None
        self._server = None
        self._timer = None

    def _log(self, message):
        if self.log_fn is not None:
            try:
                self.log_fn(message)
            except Exception:
                pass

    def _pending_login(self):
        """Return the reusable begin result. Caller holds ``_lock``."""
        if self._login is not None and self._login["state"] == "pending":
            return {key: self._login[key]
                    for key in ("login_id", "auth_url", "private_window")}
        return None

    def _bind_callback(self, login_id, port_in_use):
        manager = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                manager._handle_callback(login_id, self)

            def log_message(self, format, *args):
                # Never log the query string: it carries code and OAuth state.
                return

        try:
            server = _CallbackServer(("127.0.0.1", self.port), Handler)
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, 10048):
                raise self._login_error(port_in_use % self.port) from None
            raise self._login_error(
                "could not bind the OAuth callback listener on port %d" % self.port
            ) from None

        # Both localhost addresses must belong to this login when IPv6 is available.
        port = server.server_address[1]
        try:
            server.companion = _CallbackServerV6(("::1", port), Handler)
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, 10048):
                server.server_close()
                raise self._login_error(port_in_use % port) from None
            # Loopback IPv6 can be disabled or unsupported on this host.
            server.companion = None
        return server

    def _start_callback(self, server, login_id, *, poll_interval=0.02):
        """Attach resources to the current login while the caller holds the lock."""
        self._server = server
        for listener in (server, server.companion):
            if listener is not None:
                threading.Thread(
                    target=listener.serve_forever, kwargs={"poll_interval": poll_interval},
                    name=self._login_kind + "-oauth-callback", daemon=True,
                ).start()
        self._timer = threading.Timer(
            max(0.0, self.timeout), self._timeout_login, args=(login_id,))
        self._timer.daemon = True
        self._timer.start()

    def _open_login(self, login_id, auth_url):
        opened = False
        if self.opener is not None:
            try:
                opened = bool(self.opener(auth_url))
            except Exception:
                opened = False
        with self._lock:
            if self._login is not None and self._login["login_id"] == login_id:
                self._login["private_window"] = opened
        return {"login_id": login_id, "auth_url": auth_url, "private_window": opened}

    def poll(self, login_id):
        with self._lock:
            if self._login is None or login_id != self._login["login_id"]:
                raise self._login_error("unknown login id")
            account = self._login["account"]
            return {
                "state": self._login["state"],
                "account": dict(account) if account is not None else None,
                "error": self._login["error"],
            }

    def pending(self):
        """Expose the pending URL to remote-dashboard.py, never a finished flow.

        Only Claude reports a locally opened private window to the remote helper;
        Codex and Antigravity retain their existing always-false report.
        """
        with self._lock:
            login = self._login
            if (login is None or login["state"] != "pending"
                    or not login.get("auth_url")):
                return []
            return [{
                "kind": self._login_kind,
                "login_id": login["login_id"],
                "auth_url": login["auth_url"],
                "private_window": (bool(login.get("private_window"))
                                   if self._pending_private_window else False),
            }]

    def cancel(self, login_id):
        self._finish(login_id, "error", error="login cancelled")

    def _timeout_login(self, login_id):
        self._finish(login_id, "error", error="login timed out")

    def _finish(self, login_id, state, account=None, error=None, *, claim=None):
        with self._lock:
            login = self._login
            if (login is None or login["login_id"] != login_id
                    or login["state"] != "pending"
                    or login.get("committing") is not claim):
                return False
            login["state"] = state
            login["account"] = account
            login["error"] = error
            # Drop secrets and claim immediately; stale callbacks/timers cannot
            # finish again or detach the resources belonging to a later login.
            for key in ("oauth_state", "verifier", "redirect_uri", "auth_url", "committing"):
                login.pop(key, None)
            server, self._server = self._server, None
            timer, self._timer = self._timer, None
        if timer is not None and (self._cancel_current_timer
                                  or timer is not threading.current_thread()):
            timer.cancel()
        if server is not None:
            def stop():
                for listener in (server, server.companion):
                    if listener is not None:
                        listener.shutdown()
                        listener.server_close()

            if self._background_shutdown:
                threading.Thread(target=stop, daemon=True).start()
            else:
                stop()
        self._log(self._finish_message.format(state=state))
        return True
