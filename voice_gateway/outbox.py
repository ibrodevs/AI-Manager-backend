"""Durable outbox for signed gateway messages (TEL 12).

A message is written to disk before the first send, and it is removed only after Django acknowledges
it (2xx). Failures are retried with exponential backoff. Messages of one call go out in sequence order:
a retried message blocks later messages of the same call, because Django ignores events that arrive
after a newer sequence (TEL 13). Non-retryable answers keep the message as `dead` for diagnosis."""

import os
import sqlite3
import threading
import time

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_BACKOFF_S = 60


def backoff_s(attempts):
    return min(MAX_BACKOFF_S, 2 ** min(attempts, 6))


class Outbox:
    def __init__(self, path=":memory:", clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.call_locks = {}
        if path != ":memory:":
            # The database contains short-lived call session tokens. Ensure a new file is
            # private even when the process umask would otherwise create it as 0644.
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(path, 0o600)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS outbox ("
            " message_id TEXT PRIMARY KEY, call_key TEXT NOT NULL, seq INTEGER NOT NULL,"
            " path TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,"
            " attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL, last_error TEXT NOT NULL DEFAULT '',"
            " session TEXT NOT NULL DEFAULT '')"
        )
        self.db.commit()

    def put(self, message_id, call_key, seq, path, body_bytes, session=""):
        """Durable write. Re-putting an existing message_id keeps the original row (idempotent).
        `session` is the call's session token for calls that need it. The file is local, created with 0600,
        and the token expires after two hours."""
        with self.lock:
            self.db.execute(
                "INSERT OR IGNORE INTO outbox (message_id, call_key, seq, path, body, status, next_at, session)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                (message_id, call_key, seq, path, body_bytes.decode("utf-8"), self.clock(), session or ""),
            )
            self.db.commit()

    def due(self, call_key=None):
        """Pending messages that may be sent now, in order per call."""
        now = self.clock()
        with self.lock:
            rows = self.db.execute(
                "SELECT message_id, call_key, seq, path, body, attempts, next_at, session FROM outbox"
                " WHERE status = 'pending' AND (? IS NULL OR call_key = ?) ORDER BY call_key, seq",
                (call_key, call_key),
            ).fetchall()
        ready, blocked = [], set()
        for row in rows:
            call_key = row[1]
            if call_key in blocked:
                continue
            if row[6] > now:
                blocked.add(call_key)  # wait for this message before sending later ones of the call
                continue
            ready.append(row)
        return ready

    def ack(self, message_id):
        with self.lock:
            self.db.execute("UPDATE outbox SET status = 'delivered', last_error = '', session = '' WHERE message_id = ?", (message_id,))
            self.db.commit()

    def retry(self, message_id, attempts, error):
        with self.lock:
            self.db.execute(
                "UPDATE outbox SET attempts = ?, next_at = ?, last_error = ? WHERE message_id = ?",
                (attempts + 1, self.clock() + backoff_s(attempts + 1), error[:200], message_id),
            )
            self.db.commit()

    def dead(self, message_id, error):
        with self.lock:
            self.db.execute("UPDATE outbox SET status = 'dead', last_error = ? WHERE message_id = ?", (error[:200], message_id))
            self.db.commit()

    def call_lock(self, call_key):
        """One sender per call: two parallel flushes could otherwise reorder its messages."""
        with self.lock:
            return self.call_locks.setdefault(call_key, threading.Lock())

    def pending_calls(self):
        with self.lock:
            return [row[0] for row in self.db.execute("SELECT DISTINCT call_key FROM outbox WHERE status = 'pending'")]

    def last_seq(self, call_key):
        """Highest number ever used for a call. A restarted worker continues after it."""
        with self.lock:
            return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox WHERE call_key = ?", (call_key,)).fetchone()[0]

    def purge(self, older_than_s=7 * 86400):
        """Delivered messages are kept for a week of diagnostics; dead ones stay until somebody looks at them."""
        with self.lock:
            self.db.execute("DELETE FROM outbox WHERE status = 'delivered' AND next_at < ?", (self.clock() - older_than_s,))
            self.db.commit()
            active = {row[0] for row in self.db.execute("SELECT DISTINCT call_key FROM outbox WHERE status = 'pending'")}
            self.call_locks = {k: v for k, v in self.call_locks.items() if k in active or v.locked()}

    def close(self):
        with self.lock:
            self.db.close()

    def counts(self):
        with self.lock:
            return dict(self.db.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status").fetchall())


def flush(outbox, client, call_key=None):
    """Sends every due message once. Returns counts and the Django reply of each delivered message."""
    summary = {"delivered": 0, "retry": 0, "dead": 0, "replies": {}}
    for key in [call_key] if call_key is not None else outbox.pending_calls():
        with outbox.call_lock(key):
            _flush_call(outbox, client, key, summary)
    return summary


def _flush_call(outbox, client, key, summary):
    held_calls = set()  # a call whose message failed waits: later messages of it must not overtake
    for message_id, call_key, _seq, path, body, attempts, _next_at, session in outbox.due(key):
        if call_key in held_calls:
            continue
        try:
            status, reply = client.send_raw(path, body.encode("utf-8"), call_session=session or None)
        except Exception as exc:  # network, DNS, timeout: Django is unreachable
            outbox.retry(message_id, attempts, f"unreachable:{type(exc).__name__}")
            summary["retry"] += 1
            held_calls.add(call_key)
            continue
        if 200 <= status < 300:
            outbox.ack(message_id)
            summary["delivered"] += 1
            summary["replies"][message_id] = reply
        elif status in RETRYABLE_STATUS or (status == 503 and reply.get("reason") == "unknown_call"):
            outbox.retry(message_id, attempts, f"http_{status}:{reply.get('reason', '')}")
            summary["retry"] += 1
            held_calls.add(call_key)
        else:
            outbox.dead(message_id, f"http_{status}:{reply.get('reason', reply.get('detail', ''))}")
            summary["dead"] += 1
            held_calls.add(call_key)  # a rejected message blocks later ones too; they stay pending for diagnosis
