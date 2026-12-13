#!/usr/bin/env python3
"""Guard the private, matched Pre-AI staging pair and measure it without reporting secrets.

Separate host-level entry points for trusted TLS and Next.js. No provider keys, Docker
or git mutations; no production URL, unconditional success, insecure TLS or redirects.
Only `sample` writes a host-local JSONL probe ledger. Python >= 3.11, standard library.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent.parent
SHA = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
NETWORKS = tuple(map(ipaddress.ip_network, ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]))
WINDOW = 30 * 24 * 60


def require(ok, message):
    if not ok:
        raise ValueError(message)


def load(path):
    require(path.is_file() and path.stat().st_size <= 8192, "Expected a small configuration file.")
    data = json.loads(path.read_text())
    required = {"frontendCheckout", "frontendCommit", "backendCommit", "origin", "privateBind", "tlsDirectory", "ledger"}
    require(isinstance(data, dict) and set(data) == required
            and all(isinstance(x, str) and x and x.isascii() and x.isprintable() for x in data.values()),
            "Supply all and only the fields in review.example.json.")
    for key in ("frontendCommit", "backendCommit"):
        require(SHA.fullmatch(data[key]), "Provide exact lowercase Git hashes, not branch names.")
    bind = ipaddress.IPv4Address(data["privateBind"])
    require(str(bind) == "127.0.0.1" or any(bind in network for network in NETWORKS),
            "Bind only loopback or a reviewer-restricted RFC1918 interface.")
    u = urlsplit(data["origin"])
    require(u.hostname and u.port == 13443 and data["origin"] == f"https://{u.hostname}:13443"
            and (u.hostname == "127.0.0.1" or (
                len(u.hostname) <= 253 and "." in u.hostname and not u.hostname.endswith(".invalid")
                and not u.hostname.rsplit(".", 1)[-1].isdigit()
                and all(NAME.fullmatch(part) for part in u.hostname.split(".")))),
            "Use one canonical private HTTPS origin on port 13443; no path, userinfo or query.")
    if u.hostname == "127.0.0.1":
        require(str(bind) == u.hostname, "Loopback only for the rehearsal origin.")
    for key in ("frontendCheckout", "tlsDirectory", "ledger"):
        require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", data[key]), "Use absolute plain paths.")
        resolved = Path(data[key]).resolve()
        require(str(resolved) == data[key], "Paths must be canonical, not symbolic links.")
        data[key] = resolved
    for private in (data["tlsDirectory"], data["ledger"]):
        require(not any(private.is_relative_to(repo) for repo in (BACKEND, data["frontendCheckout"])),
                "Keep keys, trust material and ledger outside both repositories.")
    require(not data["ledger"].is_relative_to(data["tlsDirectory"]), "Keep the ledger away from keys.")
    return data


def verified_tree(repo, sha):
    # No inherited alternate index, worktree or git-dir selectors.
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL,
                                       env={"PATH": os.environ["PATH"], "GIT_OPTIONAL_LOCKS": "0"}, text=True).strip()
    require(Path(git("rev-parse", "--show-toplevel")) == repo and git("rev-parse", "HEAD") == sha
            and not git("status", "--porcelain", "--untracked-files=normal"),
            "Use clean, separately checked-out sources at the two approved commits.")
    return git("rev-parse", "HEAD^{tree}")


def web_environment(c):
    return {
        "NODE_ENV": "production", "DATA_SOURCE": "django", "LLM_PROVIDER": "none",
        "ALLOW_MOCK_AUTH": "0", "DEMO_ENVIRONMENT": "1", "NEXT_TELEMETRY_DISABLED": "1",
        "DJANGO_API_URL": "https://127.0.0.1:18443/api/v1",
        "PUBLIC_APP_ORIGIN": c["origin"], "APP_URL": c["origin"],
        "NODE_EXTRA_CA_CERTS": str(c["tlsDirectory"] / "api-ca.pem"),
        "REQUIRE_RELEASE_IDENTITY": "1", "RELEASE_COMMIT_SHA": c["frontendCommit"],
        "EXPECTED_BACKEND_COMMIT": c["backendCommit"],
    }


def start(c, command):
    fe = c["frontendCheckout"]
    tree = {"frontendTree": verified_tree(fe, c["frontendCommit"]),
            "backendTree": verified_tree(BACKEND, c["backendCommit"])}
    app = fe / "apps/web"
    for root in (fe, app):
        for name in (".env", ".env.local", ".env.production", ".env.production.local"):
            require(not os.path.lexists(root / name), "Clean Next.js source checkout required; no dotenv files.")
    tls = c["tlsDirectory"]
    env = {"PATH": os.environ["PATH"]}
    if command == "web":
        require((app / ".next/BUILD_ID").is_file(), "Build the pinned frontend with the frozen lockfile first.")
        require((tls / "api-ca.pem").is_file(), "Missing internal API CA.")
        os.chdir(app)
        os.execvpe("node", ["node", "node_modules/next/dist/bin/next", "start",
                             "--hostname", "127.0.0.1", "--port", "3007"], {**env, **web_environment(c)})
    for name in ("review.pem", "api.pem"):
        p = tls / name
        require(not p.is_symlink() and p.is_file() and not (p.stat().st_mode & 0o077),
                "Use private TLS bundles (0600 or stricter).")
    for name in ("api-ca.pem", "review-ca.pem"):
        ssl.create_default_context(cafile=str(tls / name))
    args = ["haproxy", "-f", str(HERE / "review-tls.cfg")]
    env.update(REVIEW_CERTS=str(tls), REVIEW_BIND=c["privateBind"] + ":13443",
               REVIEW_HOST=urlsplit(c["origin"]).netloc)
    if command == "tls":
        os.execvpe("haproxy", args + ["-db"], env)
    subprocess.run(args + ["-c"], check=True, env=env)
    print(json.dumps({"sourceTrees": tree, "tlsConfiguration": "parsed", "acceptance": "not_run"}))


class PrivateConnection(http.client.HTTPSConnection):
    """Use the approved local interface; the URL hostname still governs SNI and CA validation."""
    def __init__(self, host, port, bind, context):
        super().__init__(host, port, timeout=8, context=context)
        self.bind = bind

    def connect(self):
        raw = socket.create_connection((self.bind, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def get_status(host, port, path, ca, bind):
    # No automatic redirects, insecure chains, system proxies, cookies or bearer tokens.
    context = ssl.create_default_context(cafile=str(ca))
    client = PrivateConnection(host, port, bind, context)
    try:
        client.request("GET", path, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        rsp = client.getresponse()
        require(rsp.status == 200 and rsp.headers.get_content_type() == "application/json",
                "Expected an HTTP 200 JSON readiness body.")
        body = rsp.read(16385)
        require(len(body) <= 16384, "Oversize readiness response.")
        result = json.loads(body)
        require(isinstance(result, dict), "Invalid readiness body.")
        return result
    finally:
        client.close()


def check_pair(c, fetch=get_status):
    tls = c["tlsDirectory"]
    flags = {"api": False, "pair": False}
    start = time.monotonic()
    try:
        api = fetch("127.0.0.1", 18443, "/ready/", tls / "api-ca.pem", "127.0.0.1")
        checks = api.get("checks")
        flags["api"] = (api.get("status") == "ready" and api.get("backendCommit") == c["backendCommit"]
                        and api.get("providersConfigured") is False and api.get("audioStorageEnabled") is False
                        and isinstance(checks, dict) and all(checks.get(k) == "ok" for k in
                            ("database", "tenantDatabase", "cache", "releaseIdentity")))
    except (OSError, ValueError, http.client.HTTPException, TypeError, AttributeError):
        pass
    try:
        web = fetch(urlsplit(c["origin"]).hostname, 13443, "/api/deployment-status", tls / "review-ca.pem", c["privateBind"])
        flags["pair"] = (web.get("status") == "ready" and web.get("backendReady") is True
                         and web.get("pairStatus") == "matched" and web.get("backendCommit") == c["backendCommit"]
                         and web.get("frontendCommit") == c["frontendCommit"])
    except (OSError, ValueError, http.client.HTTPException, TypeError, AttributeError):
        pass
    return {**flags, "ok": all(flags.values()), "durationMs": round(1000 * (time.monotonic() - start))}


def scope(c):
    return hashlib.sha256(c["origin"].encode()).hexdigest()[:16]


def ledger_file(c, *, append):
    p = c["ledger"]
    require(p.parent.is_dir() and not p.parent.stat().st_mode & 0o077,
            "Use a private ledger directory (0700).")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND if append else os.O_RDONLY
    fd = os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("Use one regular, owner-only ledger (0600).")
    return os.fdopen(fd, "a" if append else "r", encoding="utf-8")


def summarize(c, lines, end_min):
    # The current, still-running minute is excluded. A failed retry cannot be hidden
    # by recording a later successful sample in the same UTC minute.
    first = end_min - WINDOW
    slots = {}
    mismatched = set()
    for line in lines:
        row = json.loads(line)
        require(isinstance(row, dict) and row.get("scope") == scope(c) and type(row.get("minute")) is int
                and all(type(row.get(key)) is bool for key in ("api", "pair", "ok"))
                and row["ok"] == (row["api"] and row["pair"]), "Malformed or mixed-origin ledger.")
        slot = row["minute"]
        if first <= slot < end_min:
            matching = all(row.get(k) == c[k] for k in ("frontendCommit", "backendCommit"))
            if not matching:
                mismatched.add(slot)
            slots[slot] = slots.get(slot, True) and matching and row["ok"]
    ok = sum(slots.values())
    missing = WINDOW - len(slots)
    return {"scope": scope(c), "expectedMinutes": WINDOW, "observedMinutes": len(slots), "missingMinutes": missing,
            "wrongPairMinutes": len(mismatched), "healthyMinutes": ok, "failedMinutes": len(slots) - ok,
            "availabilityLowerBoundPct": round(100 * ok / WINDOW, 5),
            "status": "incomplete" if missing else "below_target" if ok*1000 < WINDOW*995 else "target_met",
            "externalSlaVerified": False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("check", "web", "tls", "probe", "sample", "summary"))
    p.add_argument("--config", type=Path, required=True)
    args = p.parse_args()
    c = load(args.config)
    os.umask(0o077)
    now = datetime.now(timezone.utc)
    minute = int(now.timestamp() // 60)
    if args.command in ("check", "web", "tls"):
        start(c, args.command)
        return
    if args.command == "summary":
        with ledger_file(c, append=False) as f:
            report = summarize(c, f, minute)
        print(json.dumps(report))
        return 0 if report["status"] == "target_met" else 1
    row = {"scope": scope(c), "minute": minute, "checkedAt": now.isoformat(),
           "frontendCommit": c["frontendCommit"], "backendCommit": c["backendCommit"], **check_pair(c)}
    if args.command == "sample":
        with ledger_file(c, append=True) as f:
            f.write(json.dumps(row) + "\n")
            f.flush()
            os.fsync(f.fileno())
    print(json.dumps(row))
    return 0 if row["ok"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError, TypeError, KeyError, UnicodeError):
        sys.exit("Review guard failed; check approved hashes, clean checkouts, private configuration and TLS locally.")
