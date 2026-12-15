#!/usr/bin/env python3
"""Handoff ledger: create, update, list and check handoff files. Standard library only.

Enforced: handoff ids (@2: HO-LANE-YYYYMMDD-XXXX, random; @1: HO-YYYYMMDD-NNN) that
stay inside --dir; `new` never replaces a file or reuses an id seen in git; the whole
record is validated before any update, with the same rules `check` uses; legal state
moves (a wait returns only to the state it left); notes on submitted, waits and endings,
and on any step recorded --for someone else; an output file before completed;
single-line fields without terminal control characters (also flagged by check; list prints them escaped); log lines written inside the Log section; an actor with a session
(claude:aec#01N4) on @2 files, except a ChatGPT sender's opening lines drafted from the
owner's conversation (#323); and --by (or --for) matching the declared sender (sent)
or recipient (acknowledged, working, completed, failed, rejected), or the owner. States are
the A2A task states (@3, DEC-255); @1/@2 names (sent, in_progress, cancelled, blocked) are
read through `canon` and stay valid in @1/@2 files; `set` writes only @3 names. The owner's name
comes from <dir>/.ledger.json ({"owner": "sam"}); without it, from this copy of the skill's
relay-kit.json (written by `relay-kit zips --owner`); without either it is "owner", with a
warning. Without --dir, the folder is ./handoffs, else $RELAYKIT_RECORDS/handoffs, else a
clone of the records repository relay-kit.json names (see find_dir).
Writes go to a temporary file that replaces the original, under a lock file, and are
refused if the file changed after it was read, if --expect names another state, or if
the upstream branch changed the file since this clone last pulled. `check --base REF`
also refuses removed handoffs and changed headers or earlier log lines. --at records an event after
the fact: the log line takes the event time and the note gets "(recorded <now>)".

Not enforced: --by is a typed name, not an authenticated identity; an output
file existing says nothing about its quality; hand edits bypass all of this
(`check` finds the damage afterwards). The log is append-only by convention,
not tamper-evident: keep the folder in git for a history you can trust."""
import argparse, datetime as dt, hashlib, json, os, pathlib, re, secrets, subprocess, sys

CONTRACT = "relay-kit/handoff@5"   # file format, states and log line; see governance/contracts.json
READS = {"relay-kit/handoff@1", "relay-kit/handoff@2", "relay-kit/handoff@3", "relay-kit/handoff@4", CONTRACT}   # older files stay valid; no `contract:` means @1
A2A_CONTRACTS = {"relay-kit/handoff@3", "relay-kit/handoff@4", CONTRACT}   # files that must use the @3 state names
# @5 (relay-kit #65, Zach 2026-11-27 "Please rebase and rework"): a progress note, `- <time> | note |
# <actor> | <text>`, is a log event, not a state. It changes no status, authorization, checkpoint or
# waiting_on; state rules read the log without it. Older files never carry one (the tool refuses to add
# one; they are not upgraded). Progress used to be a second working line, which the ledger refuses.
NOTE = "note"
NOTE_CONTRACTS = {CONTRACT}
# @4 (DEC-265 (6), HO-RK-20261123-151J): an optional `waiting_on:` front-matter field naming who a
# waiting handoff (input-required, auth-required) waits on: the owner, a Kate, a lane, a named
# contributor. Set with `set <id> <wait> --waiting-on NAME`; cleared by the tool when the handoff
# leaves the wait. Files before @4 never carry it (the tool refuses to add it; they are read without it).
WAITING_ON_FROM = "relay-kit/handoff@4"
WAITING_ON_CONTRACTS = {WAITING_ON_FROM, CONTRACT}   # @4 and later carry waiting_on
WAITING_ON_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]*$")   # one lower-case name, no session: zach, chatgpt:kate, claude:aec
# @3 (DEC-255 clause 2): the A2A task states, plus three Kairos extensions (prepared, acknowledged,
# superseded). `blocked` split into input-required (waiting on information) and auth-required
# (waiting on the owner's authorization), so "what waits on the owner" is a query.
STATES = ["prepared", "submitted", "acknowledged", "working", "input-required", "auth-required",
          "completed", "failed", "rejected", "canceled", "superseded"]
# @1/@2 names, read through the glossary map. `blocked` has no single new name: it is read as an
# unresolved wait (WAITING), reported by `check`, and left by `set` into one of the two new states.
OLD_NAMES = {"sent": "submitted", "in_progress": "working", "cancelled": "canceled", "blocked": "blocked"}
FINAL = {"completed", "failed", "rejected", "canceled", "superseded"}
WAITING = {"input-required", "auth-required", "blocked"}
ENDS_ANY = {"canceled", "superseded"}   # from any open state (canceled: owner; superseded: sender or owner)
NEXT = {
    "prepared": {"submitted"},
    "submitted": {"acknowledged", "rejected"},
    "acknowledged": {"working", "completed", "rejected"},
    "working": {"completed", "failed"},
}
NOTE_REQUIRED = {"submitted", "input-required", "auth-required", "blocked", "completed", "failed", "rejected", "superseded"}
SENDER_STATES = {"submitted"}
RECIPIENT_STATES = {"acknowledged", "working", "completed", "failed", "rejected"}
OWNER = "owner"   # replaced at start-up by <dir>/.ledger.json, if present


def canon(state):
    """The @3 name for a state read from any version's file: 'sent' -> 'submitted', 'in_progress' ->
    'working', 'cancelled' -> 'canceled'; 'blocked' stays 'blocked' (an unresolved wait); anything
    else as it is. Readers (status.py, cockpit.py, ...) compare canon(state), never the raw word."""
    return OLD_NAMES.get(state, state)


def blocked_hint(note):
    """Which new state a legacy 'blocked' most likely means, from its note: a wait on the owner
    (authorize, approve, decide, merge, Zach) is auth-required; anything else input-required."""
    return "auth-required" if re.search(r"\b(zach|owner|authori[sz]|approv|decid|decision|merge|sign[- ]?off)",
                                        note or "", re.I) else "input-required"


LANES = {}       # optional lane codes from <dir>/.ledger.json: {"lanes": {"relay-kit": "RK"}}


SKILL_CONFIG = pathlib.Path(__file__).resolve().parent.parent / "relay-kit.json"
OWNER_RE = r"[\w.:-]+"


def repo_id(url):
    """(host, "owner/name"), lowercased, from owner/name (GitHub), https://host/owner/name[.git],
    ssh://[user@]host/owner/name[.git] or user@host:owner/name[.git]; None for anything else.
    The whole path must be owner/name, so https://elsewhere/x/owner/name doesn't pass for it."""
    u = str(url).strip()
    m = (re.fullmatch(r"([\w.-]+/[\w.-]+)", u) and ("github.com", u)
         or (lambda m: m and (m.group(1), m.group(2)))(re.fullmatch(r"(?:https|ssh)://(?:[^@/]+@)?([\w.-]+(?::\d+)?)/([\w.-]+/[\w.-]+)/?", u))
         or (lambda m: m and (m.group(1), m.group(2)))(re.fullmatch(r"[\w.-]+@([\w.-]+):([\w.-]+/[\w.-]+)/?", u)))
    if not m:
        return None
    host, path = m[0].lower().rstrip("."), m[1].lower()
    path = path[:-4] if path.endswith(".git") else path
    return (host, path) if all(x not in ("", ".", "..") for x in path.split("/")) else None


def skill_config():
    """Settings written into this copy of the skill by `relay-kit zips --owner --records`:
    {"owner": "sam", "records": "sam/records"}. {} when there are none. A file that's there
    but malformed is refused, never ignored."""
    if not SKILL_CONFIG.exists():
        return {}
    try:
        data = json.loads(SKILL_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{SKILL_CONFIG} can't be read as JSON ({e})")
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in ("owner", "records")):
        raise Refused(f'{SKILL_CONFIG} must be a JSON object like {{"owner": "sam", "records": "sam/records"}}')
    owner, records = data.get("owner", "").strip().lower(), data.get("records", "").strip()
    if owner and not re.fullmatch(OWNER_RE, owner):
        raise Refused(f"{SKILL_CONFIG}: owner must be one word (letters, digits, . : - _)")
    if records and not repo_id(records):
        raise Refused(f"{SKILL_CONFIG}: records must be owner/name or a repository URL ending in owner/name")
    return {"owner": owner, "records": records}


def clone_of(folder, records):
    """True when folder is the top of a git clone whose origin is the records repository. (Content
    inside some other repository, or a plain folder, doesn't count: git would report the
    enclosing repository's origin for it.)"""
    env = {k: v for k, v in os.environ.items()   # git in a hook or alias would otherwise follow GIT_DIR
           if not (k.startswith("GIT_") and k not in ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS"))}
    def g(*a):
        try:
            return subprocess.run(["git", "-C", str(folder), *a], capture_output=True, text=True, encoding="utf-8", timeout=30, env=env)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Refused(f"git couldn't check {folder} ({e}); pass --dir to choose the records yourself")
    top = g("rev-parse", "--show-toplevel")
    if top.returncode or pathlib.Path(top.stdout.strip()).resolve() != pathlib.Path(folder).resolve():
        return False
    url = g("remote", "get-url", "origin")
    return url.returncode == 0 and repo_id(url.stdout) is not None and repo_id(url.stdout) == repo_id(records)


def contained(d, root):
    """handoffs/ and everything in it resolve inside root: no symlink leads out of the clone."""
    return d.resolve().is_relative_to(root) and all(p.resolve().is_relative_to(root) for p in d.rglob("*"))


def records_folder(d, name):
    """<records>/<name> (governance, say) next to a handoffs folder found without --dir, refused
    when it leads out of the records (a symlink): the same containment as handoffs/."""
    root, f = pathlib.Path(d).parent.resolve(), pathlib.Path(d).parent / name
    if f.exists() and not contained(f, root):
        raise Refused(f"{f} leads out of {root} (a symlink); pass the folder explicitly if that's intended")
    return f


def find_dir(given):
    """The handoffs folder to use, and a note saying how it was found (None when it was given or
    is ./handoffs). --dir is used as given: it's the caller's choice. Otherwise: ./handoffs (as
    before); $RELAYKIT_RECORDS/handoffs, which must exist; then, only when this skill's
    relay-kit.json names the records repository, a clone of exactly that repository directly below
    the current folder or the home folder. Without that setting nothing is searched for. With it,
    every implicit choice must be inside a clone of that repository. None or several are refused,
    with what to do; nothing is created."""
    if given is not None:
        return given, None
    records = skill_config().get("records", "")
    def checked(d, note):
        """An implicit choice must be the records this skill names, when it names them: a clone of
        that repository, with handoffs/ really inside it (not a symlink out)."""
        if records:
            root = d.parent.resolve()
            if not clone_of(root, records) or not contained(d, root):
                raise Refused(f"{d.resolve()} isn't in a clone of {records}, the records this copy of the skill "
                              "was made for; run from that clone, or pass --dir to choose a folder yourself")
        return d, note
    here = pathlib.Path("handoffs")
    if here.is_dir():
        return checked(here, None)
    env = os.environ.get("RELAYKIT_RECORDS", "").strip()
    if env:
        d = pathlib.Path(env) / "handoffs"
        if not d.is_dir():
            raise Refused(f"RELAYKIT_RECORDS={env} has no handoffs folder; fix the path or unset it")
        return checked(d, f"records from RELAYKIT_RECORDS: {env}")
    if not records:
        raise Refused("no handoffs folder here. Get the owner's records (a clone of their private records "
                      "repository, or the folder connected from their computer), then run from it, pass "
                      "--dir <records>/handoffs, or set RELAYKIT_RECORDS=<records>")
    found = []
    for base in dict.fromkeys([pathlib.Path.cwd().resolve(), pathlib.Path.home().resolve()]):
        for d in sorted(base.glob("*/handoffs")):
            clone = d.parent
            if d.is_dir() and not clone.is_symlink() and contained(d, clone.resolve()) and clone_of(clone, records):
                found.append(d.resolve())
    found = list(dict.fromkeys(found))
    if len(found) == 1:
        return found[0], f"records found at {found[0].parent} (a clone of {records})"
    if found:
        raise Refused(f"several clones of {records} found (" + ", ".join(str(f.parent) for f in found) + "); pass --dir <one>/handoffs")
    host, path = repo_id(records)
    raise Refused(f"no handoffs folder here. This copy of the skill keeps its records in {records}: clone it "
                  f"into this folder or your home folder (git clone https://{host}/{path}), or in Claude Code on "
                  "the web add that repository to the session; then rerun, or pass --dir <clone>/handoffs")


def load_config(d):
    """(owner, lanes, note). The folder's .ledger.json decides; this skill's relay-kit.json
    stands in when the folder has none, and must agree when it has one."""
    cfg = pathlib.Path(d) / ".ledger.json"
    baked = skill_config().get("owner", "")
    if not cfg.exists():
        if baked:
            return baked, {}, f"{cfg} is missing; the owner is '{baked}', from {SKILL_CONFIG.name}"
        return "owner", {}, (f"warning: {cfg} is missing, so the owner is called 'owner' and nobody's "
                             '--by counts as the owner; add {"owner": "<their name>"} to it')
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        name = str(data.get("owner", "")).strip().lower()
        lanes = {str(k).lower(): str(v).upper() for k, v in (data.get("lanes") or {}).items()}
    except (ValueError, AttributeError):
        raise Refused(f"{cfg} isn't valid JSON like {{\"owner\": \"sam\"}}")
    if not name or not re.fullmatch(OWNER_RE, name):
        raise Refused(f"{cfg}: owner must be one word (letters, digits, . : - _)")
    if any(not re.fullmatch(r"[A-Z0-9]{1,12}", v) for v in lanes.values()):
        raise Refused(f"{cfg}: lane codes must be 1-12 letters or digits")
    if baked and baked != name:
        raise Refused(f"{cfg} names the owner '{name}', but this copy of the skill was made for '{baked}' "
                      f"({SKILL_CONFIG}); check these are the right records")
    return name, lanes, None


def load_owner(d):
    return load_config(d)[0]


def waiting_on(meta):
    """Who a handoff waits on, from its @4 `waiting_on:` field, or None (absent, empty, or 'none').
    Older files never have it: readers fall back to the state (auth-required waits on the owner)."""
    v = (meta.get("waiting_on") or "").strip()
    return None if v in ("", "none") else v


def waits_on_owner(meta, owner=None):
    """True when the handoff waits on the owner: its waiting_on names them, or, with no waiting_on,
    it is auth-required (the DEC-255 reading, kept for files without the field)."""
    owner = (owner or OWNER).lower()
    w = waiting_on(meta)
    if w is not None:
        return canon(meta.get("status")) in WAITING and w.lower() == owner
    return canon(meta.get("status")) == "auth-required"


def waiting_on_error(value, contract):
    """Why `value` can't be written as waiting_on in a `contract` file, or None."""
    if contract not in WAITING_ON_CONTRACTS:
        return (f"waiting_on is a {WAITING_ON_FROM} field (@4 and later) and this is a {contract} file; "
                "say who it waits on in the note instead (the tool doesn't migrate old files)")
    if not WAITING_ON_RE.match(value or ""):
        return (f"waiting_on {value!r} isn't one name: the owner (e.g. zach), a lane (claude:aec), "
                "a Kate (chatgpt:kate) or a contributor, lower case, no session (#...) and no spaces")
    return None


# handoff@1: HO-YYYYMMDD-NNN (sequential per day). handoff@2: HO-<LANE>-YYYYMMDD-<4 random
# Crockford base32>, which two sessions can create offline without colliding (DEC-008, HO-20261101-005).
B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ID_PAT = r"HO-(?:\d{8}-\d{3}|[A-Z0-9]{1,12}-\d{8}-[0-9A-HJKMNP-TV-Z]{4})"
ID_RE = re.compile(rf"^{ID_PAT}$")
ACTOR_RE = re.compile(r"^([\w.:-]+?)(?:#([\w-]+))?(?: for ([\w.:-]+?)(?:#[\w-]+)?)?$")
FOR_STATES = {"submitted", "acknowledged", "working", "completed"}   # steps a carrier may record for a party (@3 names)
FREE_TEXT = {"title", "source"}   # front-matter values that may cite '#NNN'; parse_text keeps those
REQUIRED = ["id", "title", "from", "to", "created", "status", "source", "last_processed"]
FRONT_MATTER_KEYS = REQUIRED + ["reply_to", "contract", "touches", "waiting_on", "reserved_for", "reserved_until"]
SECTIONS = ["Task", "Authorized", "Proposals", "Context", "Expected output", "Limits", "Log"]
LOG_RE = re.compile(r"^- (\S+) \| ([\w-]+) \| ([^|]+?) \|(?: (.*))?$")
TODO_RE = re.compile(r"^\s*(?:- )?TODO\b", re.M)
LOCK = ".handoff.lock"

TEMPLATE = """---
id: {id}
title: {title}
from: {frm}
to: {to}
created: {now}
status: prepared
contract: relay-kit/handoff@5
source: {source}
last_processed: {last}
reply_to: {reply_to}
touches: {touches}
waiting_on:
---

## Task
TODO

## Authorized
- TODO: NOT AUTHORIZED YET. A recipient must not start this handoff until this line
  quotes the owner exactly, with a locator (thread URL or message id, date).
- Approving: TODO (the proposal or question their words answer, quoted or linked)
- Permits: TODO (the actions this approval covers)
- Doesn't cover: TODO (or "anything not listed above")

## Proposals
- none

## Context
TODO

## Expected output
Write the result to outputs/{id}.md.

## Limits
TODO

## Log
- {now} | prepared | {by} | drafted
"""


REVIEW_SECTIONS = {   # handoff.py new --review: an adversarial review run without a standing thread (RQ-06)
    "Task": "Review {artifact} against {spec}. Find real defects; don't praise. Assume there are bugs and\n"
            "look for them: wrong behavior, ways around a check, false refusals, tests that would pass\n"
            "with the feature broken.",
    "Context": "You get the artifact and its spec only. The builder's reasoning, conclusions and test\n"
               "results are left out on purpose, so your reading isn't anchored on theirs.",
    "Expected output": "Write the result to outputs/{id}.md: one finding per item, each with where (file and\n"
                       "line, or section), a concrete failing scenario, and a severity (blocking, should-fix,\n"
                       "nit). The requester adds which findings the existing tests had missed.",
    "Limits": "- Read-only: don't change the artifact, push, merge, or contact anyone.\n"
              "- No new standing thread (DEC-013): run in an ephemeral context (a subagent, Copilot's\n"
              "  pull-request review, a ChatGPT Temporary Chat), and the requester files your result.",
}


class Refused(Exception):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def parse_utc(x):
    """An ISO time with a zone, as UTC; None for anything else (no zone, not a time). Never raises."""
    try:
        t = dt.datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        return t.astimezone(dt.timezone.utc) if t.tzinfo else None
    except (ValueError, OverflowError):   # e.g. 0001-01-01T00:00+01:00 is before the first UTC moment
        return None


def event_time(at, prev_at):
    """Normalize --at to YYYY-MM-DDTHH:MMZ; must be in the past and not before the previous log line."""
    try:
        d = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        raise Refused(f"--at '{at}' isn't an ISO time like 2026-10-28T17:51Z")
    if d.tzinfo is None:
        raise Refused("--at needs a timezone (end it with Z for UTC)")
    d = d.astimezone(dt.timezone.utc)
    if d > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1):
        raise Refused("--at is in the future")
    s = d.strftime("%Y-%m-%dT%H:%MZ")
    if prev_at and s < prev_at:
        raise Refused(f"--at {s} is earlier than the previous log line ({prev_at})")
    return s


# Characters a terminal acts on rather than shows: C0 and C1 controls other than tab, line feed and carriage return
# (ESC starts colour, cursor, title and clipboard sequences; BEL), DEL, and the bidi embeddings, overrides and isolates
# that reorder what is shown (Trojan Source). Records are written by other agents and relays, so `list` and `status`
# must not pass these through, and `new`, `set` and `check` keep them out of the records.
UNSAFE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f‪-‮⁦-⁩]")


def unsafe_chars(text):
    """The distinct unsafe characters in text, as U+XXXX, in order of first appearance."""
    return list(dict.fromkeys(f"U+{ord(c):04X}" for c in UNSAFE.findall(text or "")))


def shown(text):
    """text for a terminal: each unsafe character is printed as its escape (\\x1b, \\u202e), not sent."""
    return UNSAFE.sub(lambda m: ascii(m.group())[1:-1], text)


def single_line(name, value, allow_pipe=True):
    if value is None:
        return
    # The ledger is read back with str.splitlines(), which also splits on \v, \f, \x1c-\x1e, \x85,
    # U+2028 and U+2029, not only \n and \r. Use the same definition here, so no value that
    # passes can be read back as two lines (relay-kit #22).
    if value and value.splitlines() != [value]:
        raise Refused(f"{name} must be one line (no line or paragraph separators)")
    bad = unsafe_chars(value)
    if bad:
        raise Refused(f"{name} can't contain control characters ({', '.join(bad)}): `list` and `status` print it to a terminal")
    if not allow_pipe and "|" in value:
        raise Refused(f"{name} can't contain '|'")


def parse_actor(field):
    """'claude:aec#01N4 for codex:aec' -> ('claude:aec', '01N4', 'codex:aec'). A lane names an
    activity; '#session' names who in it acted; 'for X' records X's step on X's behalf."""
    m = ACTOR_RE.match(field.strip())
    if not m:
        return None
    return m.group(1).lower(), m.group(2), (m.group(3) or "").lower() or None


CHAT_SIDE = ("chatgpt:",)   # senders whose chat has no session id to record (#323)
CHAT_OPENING = {"prepared", "submitted"}
OWNER_CHAT_RE = re.compile(r"\bowner'?s? (?:direct )?(?:chatgpt )?conversation\b", re.I)


def owner_chat_opening(meta, log):
    """True when the file opens with a ChatGPT-side sender drafting from the owner's own
    conversation, where no session id exists (relay-kit-private #323). Only the sender's opening
    lines (prepared, submitted) may then go without a session; every later line, and every line
    `set` writes, still needs one."""
    if not log:
        return False
    parsed = parse_actor(log[0]["actor"])
    if not parsed or parsed[1] or parsed[2]:
        return False
    base = parsed[0]
    return (base == meta.get("from", "").lower() and base.startswith(CHAT_SIDE)
            and log[0]["state"] == "prepared" and bool(OWNER_CHAT_RE.search(log[0]["note"] or "")))


def chat_opening_ok(meta, log, i):
    """Log line i (1-based) is an opening line of an owner-conversation ChatGPT sender, sessionless."""
    if not owner_chat_opening(meta, log):
        return False
    opening = 0   # the sender's unbroken run of opening lines at the top of the log
    for e in log:
        if e["actor"].strip().lower() == log[0]["actor"].strip().lower() and canon(e["state"]) in CHAT_OPENING:
            opening += 1
        else:
            break
    return i <= opening


def parsed_base(field):
    parsed = parse_actor(field)
    return parsed[0] if parsed else field


def alias(hid):
    """Display alias: 'AEC K7QF' for HO-AEC-20261101-K7QF; @1 ids are shown as they are."""
    m = re.match(r"^HO-([A-Z0-9]{1,12})-\d{8}-(\w{4})$", hid)
    return f"{m.group(1)} {m.group(2)}" if m else hid


def actor_error(meta, state, field, contract, note):
    """Rules on the log line's actor field. Name matching only: typed names, not identities."""
    parsed = parse_actor(field)
    if not parsed:
        return f"actor '{field}' isn't 'name', 'name#session' or 'name#session for party'"
    base, session, party = parsed
    if contract == "relay-kit/handoff@1":
        if session or party:   # @1 readers know neither; keep @1 files readable by them
            return f"'{field}': this is a handoff@1 file; write '--by <name>' without a session or --for (or as the owner)"
    elif base != OWNER and not session:
        return f"actor '{field}' needs a session ('{base}#<session id>'): a lane isn't an actor"
    if party:
        if party == base:
            return f"'{field}': 'for' names someone else"
        if party == OWNER:
            return f"'{field}': nobody records a step for the owner; the owner's steps are written as the owner"
        if canon(state) not in FOR_STATES:
            return f"'{state}' can't be recorded for someone else (only {', '.join(sorted(FOR_STATES))})"
        if not (note or "").strip():
            return f"'{field}' records a step for {party}; the note must say where that came from"
    return owner_error(meta, state, party or base)


def owner_error(meta, state, by):
    """Name matching only: compares a typed name with the file's from/to fields. Any version's names."""
    by = by.strip().lower()
    state = canon(state)
    if by == OWNER:
        return None
    sender, recipient = meta.get("from", "").lower(), meta.get("to", "").lower()
    if state == "canceled":
        return f"only the owner can cancel (--by {OWNER})"
    if state in SENDER_STATES and by != sender:
        return f"'{state}' is set by the sender ({meta.get('from')}) or the owner ({OWNER})"
    if state in RECIPIENT_STATES and by != recipient:
        return f"'{state}' is set by the recipient ({meta.get('to')}) or the owner ({OWNER})"
    if (state in WAITING or state == NOTE) and by not in (sender, recipient):
        return f"'{state}' is set by the sender, the recipient or the owner ({OWNER})"
    if state in ("prepared", "superseded") and by != sender:
        return f"'{state}' is set by the sender or the owner ({OWNER})"
    return None


def legal(prev_states, new, contract=CONTRACT):
    """prev_states: states logged so far (any version's names). Returns an error string or None.
    Rules run on the @3 names (canon). A wait (input-required, auth-required, or a legacy blocked)
    returns only to the state it left, or moves to the other wait, or ends (canceled, superseded,
    or the failed/rejected the left state allows). @3 files may not use the old names."""
    if contract in A2A_CONTRACTS and new in OLD_NAMES:
        return f"'{new}' is a handoff@2 name; @3 files use '{OLD_NAMES[new]}'" if new != "blocked" else \
            "'blocked' is retired (DEC-255): use 'input-required' (waiting on information) or 'auth-required' (waiting on the owner)"
    if new == NOTE:   # @5: an event, legal after any state, final ones included; it never reopens
        return None if contract in NOTE_CONTRACTS else \
            f"progress notes are a {CONTRACT} event and this is a {contract} file; older files aren't upgraded"
    raw, new = new, canon(new)
    if new not in STATES and new != "blocked":
        return f"unknown state '{raw}'"
    states = [canon(s) for s in prev_states if s != NOTE]
    if not states:
        return "log must start with 'prepared'"
    cur = states[-1]
    if cur in FINAL:
        return f"handoff is {cur}; open a new one with --reply-to"
    if new in ENDS_ANY:
        return None
    if new in WAITING:
        return None if new != cur else f"already {cur}"
    if cur in WAITING:
        before = next((s for s in reversed(states) if s not in WAITING), "prepared")
        if new == before or (new in ("failed", "rejected") and new in NEXT.get(before, set())):
            return None
        return f"{cur} from '{before}': it can only return to '{before}', move to the other wait, or end"
    return None if new in NEXT.get(cur, set()) else f"can't go {cur} -> {new}"


def last_state_of(log):
    """The last state the log records: its last line that isn't a progress note (@5), or None."""
    return next((e["state"] for e in reversed(log) if e["state"] != NOTE), None)


def parse_text(text, name="handoff"):
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not m:
        raise Refused(f"{name}: no front matter")
    meta = {}
    for line in m.group(1).splitlines():
        # A trailing ' # comment' is dropped. In the free-text fields (FREE_TEXT) a '#' that starts a
        # word is kept, so titles and sources citing 'relay-kit #67' or 'PR #151' read whole (they used
        # to be cut at ' #'); every other field keeps the original rule, so 'status: prepared #draft'
        # still reads 'prepared' (Codex on #68).
        key = line.split(":", 1)[0].strip()
        line = re.sub(r"\s+#(?=\s|$).*$" if key in FREE_TEXT else r"\s+#.*$", "", line)
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    body = m.group(2)
    log, log_span = [], None
    sec = re.search(r"^## Log[ \t]*\n(.*?)(?=^## |\Z)", body, re.S | re.M)
    if sec:
        start = m.start(2) + sec.start(1)
        log_span = (start, m.start(2) + sec.end(1))
        for line in sec.group(1).splitlines():
            lm = LOG_RE.match(line.strip())
            if lm:
                log.append(dict(at=lm.group(1), state=lm.group(2), actor=lm.group(3).strip(), note=(lm.group(4) or "").strip()))
    sections = re.findall(r"^## (.+?)\s*$", body, re.M)
    return meta, log, sections, log_span


def problems_in(text, stem, outputs_dir):
    """Every rule `check` applies to one file. `set` runs this before writing."""
    out = []
    try:
        meta, log, sections, _ = parse_text(text, stem)
    except Refused as e:
        return [str(e)], None, []
    for i, line in enumerate(text.split("\n"), 1):   # split on \n only: splitlines() would drop VT, FF, NEL, \x1c-\x1e
        bad = unsafe_chars(line)
        if bad:
            out.append(f"line {i}: control characters ({', '.join(bad)}); `list` and `status` print them escaped")
    if not ID_RE.match(stem):
        out.append(f"file name {stem} isn't a handoff id (HO-LANE-YYYYMMDD-XXXX, or @1's HO-YYYYMMDD-NNN)")
    for k in REQUIRED:
        if not meta.get(k):
            out.append(f"missing '{k}'")
    contract = meta.get("contract") or "relay-kit/handoff@1"
    if contract not in READS:
        out.append(f"contract {contract!r}; this script reads {', '.join(sorted(READS))}")
    if meta.get("id") and meta["id"] != stem:
        out.append(f"id {meta['id']} doesn't match file name")
    for s in SECTIONS:
        if s not in sections:
            out.append(f"missing section '## {s}'")
    if sections and sections[-1] != "Log":
        out.append("'## Log' must be the last section")
    if canon(meta.get("status")) not in ({"prepared", "canceled", "superseded"} | WAITING) and TODO_RE.search(text):
        out.append("still has TODO placeholders after leaving 'prepared'")
    exp = re.search(r"^## Expected output[ \t]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    for other in re.findall(rf"outputs/({ID_PAT})\.md", exp.group(1) if exp else ""):
        if other != stem:
            out.append(f"warning: Expected output names outputs/{other}.md, but this handoff is {stem} (renumbered?)")
    out += fingerprint_warnings(text, meta, outputs_dir.parent)
    if "waiting_on" in meta and contract not in WAITING_ON_CONTRACTS:   # the key itself, even empty or 'none' (Copilot on #77)
        out.append(waiting_on_error(meta["waiting_on"], contract))
    elif waiting_on(meta) is not None:   # @4: one name, and only while the handoff waits
        err = waiting_on_error(waiting_on(meta), contract)
        if err:
            out.append(err)
        elif canon(meta.get("status")) not in WAITING:
            out.append(f"waiting_on '{waiting_on(meta)}' but status is '{meta.get('status')}': "
                       "only a waiting handoff (input-required, auth-required) waits on someone")
    if not log:
        out.append("empty log")
        return out, meta, log
    if log[0]["state"] != "prepared":
        out.append("log must start with 'prepared'")
    for i in range(1, len(log)):
        if log[i]["at"] < log[i - 1]["at"]:
            out.append(f"log line {i + 1}: time {log[i]['at']} is earlier than the line before ({log[i - 1]['at']})")
    for i in range(1, len(log)):
        err = legal([e["state"] for e in log[:i]], log[i]["state"], contract)
        if err:
            out.append(f"log line {i + 1}: {err}")
    for i, e in enumerate(log, 1):
        if i == 1:
            parsed = parse_actor(e["actor"])
            if contract != "relay-kit/handoff@1":
                if not parsed or parsed[2] or parsed[0] not in (meta.get("from", "").lower(), OWNER):
                    out.append(f"log line 1: drafted by '{e['actor']}', not the sender ({meta.get('from')}) or the owner")
                elif parsed[0] != OWNER and not parsed[1] and not chat_opening_ok(meta, log, i):
                    out.append(f"log line 1: actor '{e['actor']}' needs a session ('{parsed[0]}#<session id>')")
        elif chat_opening_ok(meta, log, i):   # #323: sessionless ChatGPT sender's opening line
            err = owner_error(meta, e["state"], parsed_base(e["actor"]))
            if err:
                out.append(f"log line {i}: {err}")
        else:
            err = actor_error(meta, e["state"], e["actor"], contract, e["note"])
            if err:
                out.append(f"log line {i}: {err}")
        if (canon(e["state"]) in NOTE_REQUIRED or e["state"] == NOTE) and not e["note"]:
            out.append(f"log line {i}: '{e['state']}' has no note")
    last_state = last_state_of(log)
    if last_state != meta.get("status"):
        out.append(f"status '{meta.get('status')}' but last log line says '{last_state}'")
    if meta.get("status") == "completed" and not (outputs_dir / f"{stem}.md").exists():
        out.append(f"completed but outputs/{stem}.md is missing")
    if meta.get("status") == "blocked":   # DEC-255: read as unresolved, reported, never failed
        hint = blocked_hint(next((e["note"] for e in reversed(log) if e["state"] == "blocked"), ""))
        out.append(f"warning: 'blocked' is retired (DEC-255) and this wait is unresolved; record which it is: "
                   f"`set <id> {hint}` (likely, from the note) or the other of input-required / auth-required")
    return out, meta, log


# ---------------------------------------------------------------------------------------------
# Authorization fingerprints (DEC-180 practice, enforced in stages by DEC-214)
#
# An `## Authorized` section that cites a decision (DEC-NNN) gets one line per cited decision:
#     - Fingerprint: DEC-214 @ 3f9c2ab41d07 sha256:7e1a09c4b2d5
# `commit` is the records commit that added that decision line (git blame); `sha256` is the
# first 12 hex digits of the SHA-256 of the line's exact bytes (no newline). `set` adds missing
# lines itself, so nobody computes them by hand; `check` warns (never fails) when one doesn't
# match. What it proves: the cited decision line is byte-for-byte the one in the ledger. What it
# doesn't: who wrote that line. A hash proves the bytes are unchanged, not who wrote them
# (DEC-180); the authority root (hash chain, signed commits or an owner key) is still open.
#
# Where the ledger is: <dir>/../governance/decisions.jsonl, or .ledger.json "decisions" (a path
# relative to <dir>). Missing ledger: the feature is off. Warnings about *missing* fingerprints
# apply only to handoffs created at or after .ledger.json "fingerprint_since" (ISO time), so
# turning this on never floods old, append-only files.
# ---------------------------------------------------------------------------------------------
# A decision id is DEC-NNN up to DEC-272, then DEC-YYYYMMDD-XXXX (DEC-272); the hash form is tried first,
# so DEC-20261123-K7QF is never read as DEC-20261123 (nor a malformed DEC-20261123-K7QI).
DEC_ID = r"DEC-(?:\d{8}-[0-9A-HJKMNP-TV-Z]{4}|\d{3,})"
DEC_RE = re.compile(r"\bDEC-(\d{8}-[0-9A-HJKMNP-TV-Z]{4}\b|\d{3,}\b(?!-\w))")
FP_RE = re.compile(rf"^- Fingerprint: ({DEC_ID}) @ ([0-9a-f]{{7,40}}|uncommitted) sha256:([0-9a-f]{{12,64}})[ \t]*$", re.M)
# Trailing whitespace on the heading is any but a newline (U+00A0 too), as parse_text reads headings (Codex on #85)
AUTH_RE = re.compile(r"^## Authorized[^\S\n]*\n(.*?)(?=^## |\Z)", re.S | re.M)
_LEDGER_CACHE = {}


def authorized_section_body_text(text):
    """The text with its front matter blanked (same length), as the checks read the body."""
    if text.startswith("---"):
        lines = text.split("\n")
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
        if end:
            cut = sum(len(x) + 1 for x in lines[:end + 1])
            return re.sub(r"[^\n]", " ", text[:cut]) + text[cut:]
    return text


def authorized_section(text):
    """The Authorized section of the body: front matter is masked (same length, so offsets still fit
    the original text), so a copy of the section hidden in the front matter is never the one checked,
    digested or fingerprinted (Codex on #85). The heading scan skips front matter the same way."""
    return AUTH_RE.search(authorized_section_body_text(text))


def ledger_setting(d, key):
    try:
        return json.loads((d / ".ledger.json").read_text(encoding="utf-8")).get(key)
    except (FileNotFoundError, ValueError, AttributeError):
        return None


def decisions_path(d):
    if (d.parent / "governance" / EXCEPTIONS_FILE).is_file():   # with a manifest, generation and verification
        t = trusted_decisions_path(d)                            # read the same trusted ledger (Codex on #85)
        return t if t.is_file() else None
    rel = ledger_setting(d, "decisions")
    p = (d / rel) if rel else (d.parent / "governance" / "decisions.jsonl")
    return p if p.is_file() else None


def decision_index(path):
    """{DEC-id: [(line number, sha256 hex, status), ...]} in file order; the last entry is current."""
    key = (str(path), path.stat().st_mtime_ns)
    if key not in _LEDGER_CACHE:
        idx = {}
        for n, raw in enumerate(path.read_bytes().split(b"\n"), 1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("id"), str) and rec["id"].startswith("DEC-"):
                idx.setdefault(rec["id"], []).append((n, hashlib.sha256(raw).hexdigest(), rec.get("status")))
        _LEDGER_CACHE.clear()
        _LEDGER_CACHE[key] = idx
    return _LEDGER_CACHE[key]


def line_commit(path, n):
    """The commit that last changed line n, shortened; 'uncommitted' if git can't say."""
    r = subprocess.run(["git", "-C", str(path.parent), "blame", "--porcelain", "-L", f"{n},{n}", "--", path.name],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    sha = r.stdout.split(" ", 1)[0] if r.returncode == 0 else ""
    if "\nboundary\n" in r.stdout:   # a shallow clone's graft looks like the line's author commit; it isn't
        sh = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--is-shallow-repository"],
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
        if sh.stdout.strip() == "true":
            return "uncommitted"
    return sha[:12] if re.fullmatch(r"[0-9a-f]{40}", sha) and set(sha) != {"0"} else "uncommitted"


def fingerprint_line(path, dec):
    """The fingerprint line for the current version of `dec`, or None if the ledger has no such id."""
    entries = decision_index(path).get(dec)
    if not entries:
        return None
    n, digest, _ = entries[-1]
    return f"- Fingerprint: {dec} @ {line_commit(path, n)} sha256:{digest[:12]}"


NOT_COVERED_RE = re.compile(r"^[ \t]*[-*][ \t]*(?:Doesn't|Does not|Doesn’t) cover[ \t]*:.*$", re.M | re.I)


def cited_decisions(body):
    """Decision ids the Authorized section relies on, in order. Fingerprint lines and the
    "- Doesn't cover:" line (that one line; keep it on one line) are left out: a decision named there is one the handoff says it does *not*
    rely on (e.g. "choosing DEC-180's authority root"), so it gets no fingerprint and no warning."""
    rest = NOT_COVERED_RE.sub("", FP_RE.sub("", body))
    return list(dict.fromkeys("DEC-" + x for x in DEC_RE.findall(rest)))


def lifecycle_path():
    """The kit's shared lifecycle resolver, or None in a standalone copy of the skill."""
    kit = pathlib.Path(__file__).resolve().parents[3]   # a checkout (tools/) or the installed package (relaykit/)
    return next((x for x in (kit / "tools" / "lifecycle.py", kit / "lifecycle.py") if x.is_file()), None)


def withdrawn(path):
    """{DEC-id: (applicability, [closing ids])} for adopted decisions that a later line superseded or
    revoked, by relay-kit's shared lifecycle rules (tools/lifecycle.py), so this check agrees with
    check_ledgers and status. A decision is withdrawn by *another* id's `supersedes`/`revokes`, never
    by repeating its own id (check_ledgers refuses repeats). Empty when lifecycle.py isn't beside this
    script's kit (a standalone copy of the skill): then only the cited line's own status is checked.
    None when the resolver is there but failed: the caller warns that the check didn't run."""
    lc = lifecycle_path()
    if not lc:
        return {}
    try:   # a reader, never a gate: if the resolver can't run, the caller says so instead of failing
        import importlib.util
        spec = importlib.util.spec_from_file_location("relaykit_lifecycle", lc)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        recs = []
        for raw in path.read_bytes().split(b"\n"):
            if raw.strip():
                try:
                    recs.append(json.loads(raw))
                except ValueError:
                    pass
        out = {}
        for rid, d in mod.resolve(recs, [], mod.ledger_as_of(recs))["decisions"].items():
            how = d["applicability"]
            by = [c["id"] for c in d["closed_by"] if c["status"] == "adopted"] if how == "superseded" else \
                 [c["id"] for c in d["revoked_by"]] if how == "revoked" else []
            if by:   # ledger order; lifecycle reports more than one closer as a conflict
                out[rid] = (how, by)
        return out
    except Exception:
        return None


def add_fingerprints(text, d):
    """Append a fingerprint for each decision the Authorized section cites and doesn't yet carry.
    Appends only, at the end of the section, so the section still grows by appending (history check)."""
    path = decisions_path(d)
    m = authorized_section(text)
    if not path or not m:
        return text
    body = m.group(1)
    have = {f[0] for f in FP_RE.findall(body)}
    cited = cited_decisions(body)
    new = [line for dec in cited if dec not in have for line in [fingerprint_line(path, dec)] if line]
    if not new:
        return text
    end = m.start(1) + len(body.rstrip("\n"))
    return text[:end] + "\n" + "\n".join(new) + text[end:]


EXCEPTIONS_FILE = "fingerprint-exceptions.json"   # in <records>/governance/, never in the handoffs folder (DEC-20261203-CGNZ)
_EXCEPTED = []   # "<id>: <key>" for each finding an exception accepted in this run; `check` reports the count


def exceptions_manifest(d):
    """The reviewed exception list and the enforcement switch, or None when there is none.

    It lives at <records>/governance/fingerprint-exceptions.json, a fixed place outside the handoffs
    folder, so a records-only change (handoffs/, which may merge without the owner) can neither add an
    exception nor turn enforcement off. Shape:
        {"enforce": false,
         "exceptions": [{"id": "HO-...", "status": "completed", "body_sha256": "<64 hex>", "accepts": ["no-decision"], "reason": "..."}]}
    A present manifest also ends the date scoping (created/moved after fingerprint_since): a writer
    controls those dates, so a backdated handoff could otherwise skip the check (Kate on HO-RK-20261203-TBDM).
    An unreadable manifest is treated as enforcing with no exceptions, so breaking it can't switch the check off."""
    f = d.parent / "governance" / EXCEPTIONS_FILE
    if not f.is_file():
        return None
    try:
        m = json.loads(f.read_text(encoding="utf-8"))
        ex = {e["id"]: e for e in m.get("exceptions", [])}
        return {"enforce": m.get("enforce") is True, "exceptions": ex, "error": None}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return {"enforce": True, "exceptions": {}, "error": f"{type(e).__name__}: {e}"}


def body_digest(text):
    """What an exception is bound to: the whole handoff body (every section that defines the work, not only
    Authorized: Task, Expected output and Limits can widen it; Codex security on #85), without the front matter,
    the Log section and fingerprint lines (the tool writes those, each with its newline). Everything else is hashed
    exactly, blank lines and spacing included: they change how Markdown renders (Codex security on #85). 64 hex."""
    body = text
    if text.startswith("---"):
        lines = text.split("\n")
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
        if end:
            body = "\n".join(lines[end + 1:])
    body = re.sub(r"^## Log[^\S\n]*\n.*?(?=^## |\Z)", "", body, flags=re.S | re.M)
    body = re.sub(FP_RE.pattern + r"\n?", "", body, flags=re.M)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def trusted_decisions_path(d):
    """With a manifest, the ledger is always <records>/governance/decisions.jsonl: a handoffs-folder
    setting (.ledger.json "decisions") could otherwise point the check at nothing, or at a ledger the
    handoff's writer controls (Codex on #85)."""
    return d.parent / "governance" / "decisions.jsonl"


def fingerprint_findings(text, meta, d, scoped=True, path=None):
    """[(key, message)] for one handoff's Authorized section. Keys are stable ("no-decision",
    "missing-fp:DEC-001", one per decision) so an exception can name exactly what it accepts.
    scoped=False drops the fingerprint_since date scoping and reads the trusted ledger (used when
    a manifest is present)."""
    path = path or (decisions_path(d) if scoped else trusted_decisions_path(d))
    if not path or not path.is_file():
        return []
    m = authorized_section(text)
    if not m:
        return []
    idx, out, body = decision_index(path), [], m.group(1)
    for dec, _, digest in FP_RE.findall(body):
        entries = idx.get(dec, [])
        hit = [i for i, e in enumerate(entries) if e[1].startswith(digest)]
        if not hit:
            out.append((f"fp-mismatch:{dec}", f"the fingerprint for {dec} matches no line of it in the decision ledger "
                        "(the line changed, or the fingerprint was mistyped); re-read the decision and re-cite it"))
        elif hit[-1] != len(entries) - 1:
            out.append((f"fp-stale:{dec}", f"{dec} has a newer line than the one fingerprinted (now '{entries[-1][2]}'); "
                        "re-read it and check this handoff still holds"))
    cited = cited_decisions(body)
    since = parse_utc(ledger_setting(d, "fingerprint_since") or "") if scoped else None
    created = parse_utc(meta.get("created", ""))
    # DEC-214 item 4: warnings about what a handoff cites apply to handoffs created or moved after the
    # change shipped (fingerprint_since), never to old, append-only ones. No fingerprint_since: all.
    moves = [parse_utc(t) for t in re.findall(r"^- (\S+) \|", text.split("## Log", 1)[-1], re.M)]
    in_scope = not since or any(t and t >= since for t in [created, *moves])
    for dec in cited if in_scope else []:
        entries = idx.get(dec)
        if not entries:
            out.append((f"not-in-ledger:{dec}", f"Authorized cites {dec}, which isn't in the decision ledger"))
        elif entries[-1][2] != "adopted":
            out.append((f"not-adopted:{dec}", f"Authorized cites {dec}, whose status is '{entries[-1][2]}', not adopted"))
    # only while the work is live: a finished handoff acted on what stood when it ran
    gone = withdrawn(path) if cited and in_scope and canon(meta.get("status")) not in FINAL else {}
    if gone is None:
        out.append(("lifecycle-failed", "the decision lifecycle check couldn't run (tools/lifecycle.py failed), so a superseded "
                    "or revoked decision wouldn't be flagged; run `python3 tools/check_ledgers.py` to see why"))
    for dec in cited:
        if gone and dec in gone:
            how, by = gone[dec]
            out.append((f"withdrawn:{dec}", f"Authorized cites {dec}, which is {how} by {', '.join(by)}; "
                        f"re-read {by[-1]} and cite it if it still authorizes this work"))
    st = canon(meta.get("status"))
    # a prepared draft is exempt while its Authorized still has TODO placeholders (a recipient mustn't start it);
    # with a manifest, a filled-in prepared handoff is checked like a delivered one, since SKILL.md tells a
    # recipient to do the work of one whose delivery wasn't recorded (Codex security on #85)
    # The placeholder must be the section's *first* line, as the template writes it ("- TODO: NOT AUTHORIZED YET"):
    # a TODO further down can be hidden from a reader (a link destination or reference definition spanning lines),
    # while the first line follows the heading and is always what a reader sees first (Codex security on #85).
    first = next((x for x in body.split("\n") if x.strip()), "")
    draft = st == "prepared" and (scoped or TODO_RE.match(first))
    # without a manifest these two stay opt-in by fingerprint_since, as before (Codex on #85); with one, no cutoff
    in_time = (not scoped) or bool(since and created and created >= since)
    if in_time and st != "canceled" and not draft:
        have = {f[0] for f in FP_RE.findall(body)}
        missing = [dec for dec in cited if dec not in have and idx.get(dec)]
        for dec in missing:   # one key per decision, so fixing one doesn't void an exception for the rest (Codex on #85)
            out.append((f"missing-fp:{dec}", f"no fingerprint for {dec}; the next `set` adds it, "
                        f"or run `handoff.py fingerprint {dec}` and paste the line under Authorized"))
        if not cited:
            out.append(("no-decision", "Authorized cites no decision (DEC-NNN), so a reader can't check it against the ledger; "
                        "record Zach's words as a decision and cite it"))
    return out


ATX_RE = re.compile(r"^ {0,3}#{1,6}(?:[^\S\n]+(.*?))?(?:[^\S\n]+#+)?[^\S\n]*$")
CONTAINER_RE = re.compile(r"^(?:[^\S\n]*(?:>|(?:[-*+]|\d{1,9}[.)])(?=[^\S\n]|$|>)))*[^\S\n]*")   # nested quote/list markers; '>' needs no space (Codex on #85)
HTML_H_RE = re.compile(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]\s*>", re.I | re.S)
SETEXT_RE = re.compile(r"^ {0,3}(?:=+|-+)[^\S\n]*$")
# Latin look-alikes a reader would see as the ASCII letter (Cyrillic, Greek, a few small capitals)
CONFUSABLE = str.maketrans("аеорсіјԁսхуһԛԝѕɑοαιεριτυνκηχϲᴀᴅᴇɪᴏᴛᴜᴢʀ",
                           "aeopcijduxyhqwsaoaieeptuvknxcadeiotuzr")


def heading_letters(t, strip=True):
    """The letters a reader sees in a heading's text: HTML character references decoded, tags and
    Markdown links/emphasis/escapes reduced to their text, invisible format characters dropped,
    NFKC, look-alike letters mapped to ASCII, case folded, then letters only. So `**Authorized**`,
    `Author&#105;zed`, `Auth\u200borized` and a Cyrillic `а` all read "authorized" (Codex on #85)."""
    import html, unicodedata
    t = t or ""
    if strip:
        # a backslash escape is literal text, never markup: make it a reference before tags are removed,
        # so `\<Authorized\>` stays visible (Codex security on #85)
        t = re.sub(r"\\([!-/:-@\[-`{-~])", lambda m: f"&#{ord(m.group(1))};", t)
        t = re.sub(r"!?\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])", r"\1", t)   # [text](url), [text][ref], [text][], ![alt](src)
        t = re.sub(r"<[^>]*>", "", t)
    for _ in range(2):   # one level of references renders; a second catches &amp;#105; shown literally as well
        t = html.unescape(t)
    t = "".join(c for c in unicodedata.normalize("NFKC", t) if unicodedata.category(c) != "Cf")
    t = unicodedata.normalize("NFKD", t.casefold().translate(CONFUSABLE))
    return "".join(c for c in t if c.isascii() and c.isalpha())


def reads_authorized(letters):
    """A heading counts if its letters *contain* "authori" (Authorized, Authorised, Authorization,
    "Authorized grant", a reference label glued on...): containment, not equality, so a suffix or
    prefix can't make a heading escape (Codex on #85, eighth variant). Over-broad on purpose: only one
    such heading is allowed, and it must be the canonical one."""
    return "authori" in letters


def rendered_headings(text):
    """(line as written, heading text) for every line a Markdown reader could take for a heading: ATX
    at any level with or without closing hashes, setext, inside list items or block quotes, and HTML
    h1-h6 (which may span lines). Code fences are *not* skipped: parse_text, the digest and the history
    check don't skip them either, so a fence could otherwise hide a section from one reader and not the
    other (Codex on #85). Front matter is skipped: it isn't rendered."""
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":   # front matter's closing --- is no setext underline
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
        lines = [""] * (end + 1) + lines[end + 1:]
    bare = [CONTAINER_RE.sub("", x) for x in lines]   # list items and block quotes render headings too (Codex security on #85)
    out = []
    for i, (line, b) in enumerate(zip(lines, bare)):
        m = ATX_RE.match(b)
        if m:
            out.append((line, m.group(1) or ""))
        elif b.strip() and i + 1 < len(lines) and (SETEXT_RE.match(bare[i + 1]) or SETEXT_RE.match(lines[i + 1])):   # a lone '-' is an underline, not an empty list item (Codex on #85)
            j = i   # a setext heading is the whole paragraph above the underline (Codex on #85)
            while j > 0 and bare[j - 1].strip() and not ATX_RE.match(bare[j - 1]) and not SETEXT_RE.match(bare[j - 1]):
                j -= 1
            out.append((line, " ".join(x.strip() for x in bare[j:i + 1])))
    for h in HTML_H_RE.finditer("\n".join(lines)):   # over the whole text: an HTML heading may span lines (Codex on #85)
        out.append((" ".join(h.group(0).split()), h.group(1)))
    return out


def authorized_headings(text):
    """Every rendered heading whose letters read like "Authorized", as written. A quoted example
    heading inside a code fence counts too; quote it as text instead."""
    # both readings: markup reduced to its text (catches `Auth<b>ori</b>zed`), and nothing removed at all
    # (so no stripping rule can ever delete a heading's letters out of sight)
    return [line for line, t in rendered_headings(text)
            if reads_authorized(heading_letters(t)) or reads_authorized(heading_letters(t, strip=False))]


def non_ascii_headings(text):
    """Rendered headings with a letter outside ASCII (after decoding references and NFKC). No look-alike
    table can be complete (Codex on #85 found Cyrillic Н after А was mapped), so under a manifest such
    a heading is refused outright rather than guessed at."""
    import html, unicodedata
    out = []
    for line, t in rendered_headings(text):
        t = unicodedata.normalize("NFKC", html.unescape(html.unescape(t)))
        if any(not c.isascii() and unicodedata.category(c).startswith("L") for c in t):
            out.append(line)
    return out


# HTML element names: a tag with one of these names, any attributes, a closing tag, a comment or a processing
# instruction is markup a raw-HTML renderer acts on (Codex security on #85)
HTML_ELEMENTS = set("""a abbr acronym address applet area article aside audio b base basefont bdi bdo bgsound big blink blockquote body br
button canvas caption center cite code col colgroup data datalist dd del details dfn dialog dir div dl dt em embed fieldset figcaption
figure font footer form frame frameset h1 h2 h3 h4 h5 h6 head header hgroup hr html i iframe image img input ins isindex kbd keygen
label legend li link listing main map mark marquee math menu menuitem meta meter multicol nav nextid nobr noembed noframes noscript
object ol optgroup option output p param picture plaintext portal pre progress q rb rp rt rtc ruby s samp script search section select
slot small source spacer span strike strong style sub summary sup svg table tbody td template textarea tfoot th thead time title tr
track tt u ul var video wbr xmp""".split())
AUTOLINK = re.compile(r"<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*>|<[^\s<>@]+@[^\s<>]+>")
TAG = re.compile(r"<[A-Za-z!?/][^<>\n]*>?")
def raw_html(text):
    """Tags a raw-HTML renderer would act on: anything but a bare lowercase <placeholder> that isn't an HTML element
    name, and Markdown autolinks. So `<id>` and `<cwd-slug>` pass; `<style>`, `<span hidden>`, `</x>`, `<!--` don't."""
    out = []
    for t in TAG.findall(AUTOLINK.sub("", text)):
        m = re.fullmatch(r"<([a-z][a-z0-9-]*)>", t)
        if not (m and m.group(1) not in HTML_ELEMENTS):
            out.append(t)
    return out


def fingerprint_warnings(text, meta, d):
    """DEC-214: warnings until the owner turns enforcement on in governance/fingerprint-exceptions.json
    ("enforce": true, the last stage, DEC-20261203-CGNZ); then problems, which fail `check` and refuse `set`.
    A finding the manifest's reviewed exception for this handoff accepts is counted, not reported,
    and only while the handoff's Authorized section still has the digest that was reviewed."""
    man = exceptions_manifest(d)
    if man is None:
        return ["warning: " + msg for _, msg in fingerprint_findings(text, meta, d)]
    found = fingerprint_findings(text, meta, d, scoped=False)
    hid = meta.get("id", "")
    ex = man["exceptions"].get(hid)
    m = authorized_section(text)
    out = []
    heads = authorized_headings(text)
    if len(heads) > 1:   # any spelling a Markdown reader takes for Authorized; only the first is checked (Codex security on #85)
        out.append("more than one '## Authorized' section; only the first is checked, so a handoff may have exactly one")
    elif heads and heads[0] != "## Authorized":
        out.append(f"the Authorized heading is written '{heads[0]}'; write it exactly '## Authorized' so the check reads it")
    # Any '<' followed by a letter, '/', '!' or '?' in Authorized is a finding, code spans included: whether a backtick
    # opens a span depends on links, escapes and pairing across lines, and every partial reading Codex found a way
    # around (#85). It is a keyed finding, so the owner's reviewed exception can accept it for an old handoff
    # (bound to the digest, like the rest); new handoffs write placeholders as {id}.
    if m and re.search(r"<[A-Za-z/!?]", m.group(1)):
        found.append(("html", "the Authorized section contains '<' before a letter (an HTML tag or comment, even in "
                      "backticks), which can hide text from a reader; write placeholders as {id}"))
    if m:
        # The check's section ends only at a line starting "## ". Any other heading a reader takes as ending it
        # ("# x", "##<tab>x", a setext or quoted heading) would leave text the reader sees outside Authorized still
        # checked, so only plain "### " to "###### " subheadings may sit inside (Codex security on #85). The body
        # is read after a blank line so a leading "---" isn't taken for front matter.
        for line, _ in rendered_headings("\n" + m.group(1)):
            if not re.match(r"#{3,6} \S", line):
                out.append(f"the Authorized section contains the heading {line.strip()!r}; inside Authorized use only "
                           "'### ' subheadings, and start the next section with '## '")
        bare = [CONTAINER_RE.sub("", x) for x in m.group(1).split("\n")]
        if any(re.match(r" {0,3}(?:`{3,}|~{3,})", x) for x in bare):
            # a fence can hold a "## " line that ends the check's section while the reader's continues (Codex security on #85)
            out.append("the Authorized section contains a code fence; write it as plain Markdown (use `code spans` instead)")
        if any(re.search(r"\]\((?![^\s()]*\))", x) or "![" in x for x in m.group(1).split("\n")):
            # a link's title or destination may run onto later lines and an image's alt text isn't shown, so either
            # could hold a citation and fingerprint a reader never sees (Codex on #85): only [text](url) on one line
            out.append("the Authorized section has a link with a title, spaces or a line break in its target, or an image; "
                       "write links as [text](url) on one line")
        if any(re.match(r" {0,3}\[[^\]]*\]:", x) or "]:" in x or x.count("[") != x.count("]") for x in bare):
            # also "]:" anywhere and a bracket left open on a line: a reference label may span lines (Codex on #85)
            # a reference definition is never rendered, so its destination line could hide a TODO that keeps a filled-in
            # prepared handoff exempt as a draft, or a citation (Codex security on #85)
            out.append("the Authorized section contains a link reference definition ([label]: ...), which isn't shown "
                       "to a reader; write links inline")
    if re.search("[\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]", text):
        # the checks split lines on \n only; parse_text and some readers also split on these, so a heading or grant
        # could sit inside what the check reads as one front-matter value (Codex security on #85)
        out.append("the handoff contains a line separator other than a newline (CR, VT, FF, NEL, U+2028 or similar); "
                   "save it with plain \\n line endings")
    if text.startswith("---"):
        # a renderer without front-matter support shows these lines as Markdown, so a "## Authorized" or a grant
        # hidden there would be read but never checked (Codex security on #85): only the tool's own keys, one per line
        fl = text.split("\n")
        end = next((i for i in range(1, len(fl)) if fl[i].strip() == "---"), 0)
        odd = [x for x in fl[1:end] if x.strip() and not re.match(rf"(?:{'|'.join(FRONT_MATTER_KEYS)}):(?: |$)", x)]
        if odd:
            out.append(f"the front matter has a line that isn't one of the handoff's own keys ({odd[0].strip()[:40]!r}); "
                       "keep it to 'key: value' lines")
    if canon(meta.get("status")) not in FINAL:
        # a live handoff's headings are plain text: links, emphasis, code, escapes and entities let a heading render as
        # "Authorized" while the check reads other letters, and no tokenizer here can match every renderer (Codex
        # security on #85, a link with a nested-paren target). Parentheses and other punctuation stay allowed.
        for line, t in rendered_headings(text):
            if re.search(r"[\[\]*_`\\<>&~|]", t):
                out.append(f"the heading {line.strip()[:60]!r} has Markdown markup ([ ] * _ ` \\ < > & ~ |); "
                           "write headings in a live handoff as plain text")
    if canon(meta.get("status")) not in FINAL and raw_html(text):
        # anywhere in a live handoff, front matter included (a renderer may show it as text): a <style> in Task can hide Authorized's lines from a reader whose renderer keeps
        # raw HTML (Codex security on #85). Finished handoffs aren't acted on; reopening one brings it back under this.
        out.append(f"the handoff contains raw HTML ({', '.join(sorted(set(raw_html(text)))[:3])}), "
                   "which can hide text from a reader; write plain Markdown (placeholders as <name> or {name})")
    if re.search(r"<h[1-6][\s>/]", authorized_section_body_text(text), re.I):   # HTML headings can't be read reliably
        out.append("the handoff contains an HTML heading (<h1>-<h6>); write headings in Markdown")   # without a full parser (Codex on #85)
    for line, t in rendered_headings(text):   # markup can't be read reliably without a full HTML parser (Codex on #85)
        if re.search(r"<[A-Za-z!/?]", t) or (re.search(r"<[A-Za-z!/?]", line) and not HTML_H_RE.fullmatch(line.strip())):
            out.append(f"the heading {line.strip()!r} contains inline HTML; write headings as plain text")
    for line in non_ascii_headings(text):
        out.append(f"the heading {line.strip()!r} has letters outside ASCII; write headings in ASCII so none can pass for another")
    if m and lifecycle_path() is None:   # fail closed: without the resolver a revoked decision would pass (Codex security on #85)
        out.append("the kit's lifecycle resolver (tools/lifecycle.py) isn't beside this script, so revoked or superseded "
                   "decisions can't be checked; run the check from a relay-kit checkout or the installed package")
    if m and not trusted_decisions_path(d).is_file():
        out.append(f"governance/{EXCEPTIONS_FILE} exists but governance/decisions.jsonl doesn't, so nothing under Authorized can be checked")
    if man["error"]:
        out.append(f"governance/{EXCEPTIONS_FILE} can't be read ({man['error']}), so no exception applies")
    if ex and found:
        if (ex.get("body_sha256") == body_digest(text)
                and canon(str(ex.get("status", ""))) == canon(meta.get("status"))):   # status too: an exception for finished
            # work mustn't follow the handoff back into live work (Codex security on #85)
            accepted = set(ex.get("accepts", []))
            _EXCEPTED.extend(f"{hid}: {k}" for k, _ in found if k in accepted)
            found = [(k, msg) for k, msg in found if k not in accepted]
        elif not re.fullmatch(r"[0-9a-f]{64}", str(ex.get("body_sha256", ""))):
            out.append(f"the exception for {hid} in governance/{EXCEPTIONS_FILE} has no full body_sha256 (an older or short "
                       "digest); regenerate it (`handoff.py exceptions`) for the owner to review again")
        else:
            out.append(f"the exception for {hid} in governance/{EXCEPTIONS_FILE} was reviewed against a different "
                       "handoff (its body or status changed since), so it no longer applies; cite an adopted decision, "
                       "or ask the owner to review the exception again")
    out += [msg for _, msg in found]
    prefix = "fingerprint (enforced): " if man["enforce"] else "warning: "
    return [prefix + x for x in out]


def exception_entries(d, final_only=True):
    """Candidate exceptions for every handoff with fingerprint findings (date scoping off), for an
    owner-reviewed governance/fingerprint-exceptions.json. Live handoffs are left out unless asked:
    an exception for live work is a decision for the owner, not cleanup (Kate on HO-RK-20261203-TBDM)."""
    out = []
    for p in sorted(d.glob("HO-*.md")) + archived_handoffs(d):
        text = p.read_text(encoding="utf-8")
        try:
            meta = parse_text(text, p.stem)[0]
        except Refused:
            continue
        found = fingerprint_findings(text, meta, d, scoped=False)
        m = authorized_section(text)
        if m and re.search(r"<[A-Za-z/!?]", m.group(1)):   # the "html" finding fingerprint_warnings adds
            found.append(("html", ""))
        if not found or not m or (final_only and canon(meta.get("status")) not in FINAL):
            continue
        out.append({"id": meta.get("id", p.stem), "status": meta.get("status"),
                    "body_sha256": body_digest(text),
                    "accepts": sorted({k for k, _ in found}), "reason": ""})
    return out


def archived_handoffs(d):
    """Handoffs in subfolders of the handoffs folder (an archive), not its outputs/ folder; history_problems
    treats them as handoffs too."""
    return [q for q in sorted(d.rglob("HO-*.md")) if q.parent != d and q.relative_to(d).parts[0] != "outputs"
            and re.match(rf"^{ID_PAT}\.md$", q.name) and not q.is_symlink()]


def cmd_exceptions(a):
    print(json.dumps({"enforce": False, "exceptions": exception_entries(a.dir, not a.include_live)}, indent=1))


def cmd_fingerprint(a):
    path = decisions_path(a.dir)
    if not path:
        raise Refused("no decision ledger found (governance/decisions.jsonl beside the handoffs folder, or .ledger.json 'decisions')")
    for dec in a.ids:
        line = fingerprint_line(path, dec.upper())
        if not line:
            raise Refused(f"{dec} isn't in {path}")
        print(line)


def resolve(d, hid):
    if not ID_RE.match(hid):
        raise Refused(f"'{hid}' isn't a handoff id (HO-LANE-YYYYMMDD-XXXX, or HO-YYYYMMDD-NNN)")
    base = d.resolve()
    p = (base / f"{hid}.md").resolve()
    if p.parent != base:
        raise Refused(f"'{hid}' resolves outside {d}")
    if not p.exists():
        raise Refused(f"no handoff {hid} in {d}")
    return p


class Lock:
    def __init__(self, d):
        self.path = d / LOCK

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise Refused(f"another update holds {self.path}; retry, or delete it if no update is running")
        os.write(self.fd, f"{os.getpid()} {now()}\n".encode())
        return self

    def __exit__(self, *exc):
        os.close(self.fd)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def atomic_write(p, text):
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def ids_in_git(d):
    """Handoff ids that exist in any commit or branch git knows about, after a best-effort
    fetch. Another session may have taken an id in its own clone and pushed it."""
    def git(*args):
        return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    try:
        if git("rev-parse", "--git-dir").returncode != 0:
            return set(), "not a git repository: only this folder was checked"
        fetched = git("fetch", "--quiet", "--all").returncode == 0
        names = git("log", "--all", "--name-only", "--format=", "--", ".").stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return set(), "git unavailable: only this folder was checked"
    ids = set(re.findall(rf"({ID_PAT})\.md", names))
    return ids, None if fetched else "fetch failed: checked local history and branches only"


def lane_code(frm):
    """Lane code for ids: .ledger.json's "lanes" map, else the name after ':' in letters and digits."""
    name = frm.split(":", 1)[-1].split("#", 1)[0].lower()
    if name in LANES:
        return LANES[name]
    code = re.sub(r"[^A-Z0-9]", "", name.upper())[:12]
    if not code:
        raise Refused(f"can't make a lane code from --from '{frm}'; pass --lane")
    return code


def cmd_new(a):
    for name in ("from", "to", "title", "source", "last_processed", "reply_to", "touches"):
        single_line(f"--{name.replace('_', '-')}", getattr(a, "frm" if name == "from" else name))
    single_line("--from", a.frm, allow_pipe=False)
    if "#" in a.frm:
        raise Refused("--from names the lane (claude:aec); put the session in --by (claude:aec#01N4)")
    by = a.by or os.environ.get("RELAYKIT_ACTOR") or ""
    single_line("--by", by, allow_pipe=False)
    parsed = parse_actor(by) if by else None
    if not parsed or parsed[2] or (parsed[0] != a.frm.lower() and parsed[0] != OWNER) or (parsed[0] != OWNER and not parsed[1]):
        raise Refused(f"--by (or RELAYKIT_ACTOR) must be the sender with a session, like {a.frm}#<session id>, or the owner")
    if a.reply_to and not ID_RE.match(a.reply_to):
        raise Refused(f"--reply-to '{a.reply_to}' isn't a handoff id")
    lane = (a.lane or lane_code(a.frm)).upper()
    if not re.fullmatch(r"[A-Z0-9]{1,12}", lane):
        raise Refused(f"--lane '{a.lane}' must be 1-12 letters or digits")
    a.dir.mkdir(parents=True, exist_ok=True)
    (a.dir / "outputs").mkdir(exist_ok=True)
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    text_for = lambda hid: TEMPLATE.format(id=hid, title=a.title, frm=a.frm, to=a.to, now=now(), by=by,
                                           source=a.source or "none", last=a.last_processed or "none",
                                           reply_to=a.reply_to or "", touches=a.touches or "")
    if a.review:
        if not a.to.lower().startswith("review:"):
            raise Refused("--review needs --to review:<who> (review:chatgpt, review:copilot, review:subagent)")
        for opt in ("artifact", "spec"):
            single_line(f"--{opt}", getattr(a, opt))
        base_text = text_for
        def text_for(hid):
            t = base_text(hid)
            for sec, body in REVIEW_SECTIONS.items():
                body = body.format(id=hid, artifact=a.artifact or "<the artifact>", spec=a.spec or "<the spec>")
                if sec == "Task" and not (a.artifact and a.spec):   # a TODO on its own line, so the checks see it
                    body = "TODO: name the artifact (PR, branch or file) and the spec it must meet.\n" + body
                t = re.sub(rf"(^## {re.escape(sec)}[ \t]*\n).*?(?=^## )", lambda m: m.group(1) + body + "\n\n", t, count=1, flags=re.S | re.M)
            return t
    taken, note = ids_in_git(a.dir)
    if note:
        print(f"note: {note}", file=sys.stderr)
    # Tests only: replay a collision by forcing suffixes. Picking an id gains nothing: taken ids
    # are still skipped and an existing file is never replaced.
    forced = [x for x in os.environ.get("RELAYKIT_TEST_SUFFIXES", "").split(",") if x]
    for i in range(50):
        suffix = forced[i] if i < len(forced) else "".join(secrets.choice(B32) for _ in range(4))
        hid = f"HO-{lane}-{day}-{suffix}"
        if hid in taken:   # used in another clone, branch or earlier commit: never reuse
            continue
        try:   # "x": refuses to replace a file that already exists
            with open(a.dir / f"{hid}.md", "x", encoding="utf-8", newline="\n") as f:
                f.write(text_for(hid))
        except FileExistsError:
            continue
        print(hid)
        return
    raise Refused("couldn't find a free id in 50 tries")


def shared_ref(git):
    """The shared copy: origin's default branch (origin/HEAD), else origin/main or origin/master."""
    r = git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    for ref in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
        if git("rev-parse", "--verify", "--quiet", ref).returncode == 0:
            return ref
    return None


def shared_copy_error(p, fetch):
    """Compare-and-swap against the shared copy (origin's default branch, whatever branch or
    detached HEAD this clone is on): refuse if the shared copy holds a version of this handoff
    that this clone has never had. Returns (error, note)."""
    def git(*args):
        return subprocess.run(["git", "-C", str(p.parent), *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    try:
        if git("rev-parse", "--git-dir").returncode != 0:
            return None, None
        if git("remote").stdout.strip() == "":
            return None, "no remote: the shared copy wasn't compared"
        fetched = (git("fetch", "--quiet", "origin").returncode == 0) if fetch else False
        ref = shared_ref(git)
        if not ref:
            return None, "no origin default branch found: the shared copy wasn't compared"
        rel = git("rev-parse", "--show-prefix").stdout.strip() + p.name
        theirs = git("rev-parse", f"{ref}:{rel}")
        base = git("merge-base", "HEAD", ref).stdout.strip()
        if theirs.returncode != 0:
            if base and git("rev-parse", f"{base}:{rel}").returncode == 0:   # was shared, now gone
                return (f"{p.name} was removed from the shared copy ({ref.rsplit('/', 1)[-1]}); pull and check "
                        "before writing to it"), None
            return None, None if fetched or not fetch else "fetch failed: compared with the last fetch"
        theirs = theirs.stdout.strip()
        known = set()
        for rev in (base, "HEAD"):
            r = git("rev-parse", f"{rev}:{rel}") if rev else None
            if r is not None and r.returncode == 0:
                known.add(r.stdout.strip())
        known.add(git("hash-object", "--", p.name).stdout.strip())   # identical content, e.g. after a squash merge
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None, "git unavailable: the shared copy wasn't compared"
    note = "--no-fetch: compared with the last fetch" if not fetch else (None if fetched else "fetch failed: compared with the last fetch")
    if theirs not in known:
        return (f"the shared copy of {p.name} ({ref.rsplit('/', 1)[-1]}) has a version this clone never had; "
                "pull, re-read it and retry (someone else may have taken or moved it)"), note
    return None, note


def cmd_set(a):
    is_note = a.state == NOTE
    if is_note:
        if not (a.note or "").strip():
            raise Refused("a progress note needs text")
        a.note = a.note.strip()
    if a.state == "blocked":   # DEC-255: the split has to be chosen by whoever knows what the wait is on
        raise Refused("'blocked' is retired (DEC-255): use 'input-required' (waiting on information) "
                      "or 'auth-required' (waiting on the owner's authorization)")
    if a.state in OLD_NAMES:   # an @2 name typed by habit (old prompts): written as its @3 name, never as typed
        print(f"note: '{a.state}' is written as '{canon(a.state)}' (handoff@3, DEC-255)", file=sys.stderr)
        a.state = canon(a.state)
    a.by = a.by or os.environ.get("RELAYKIT_ACTOR") or ""
    if not a.by:
        raise Refused("--by is required (or set RELAYKIT_ACTOR)")
    single_line("--by", a.by, allow_pipe=False)
    single_line("--for", a.for_)
    if a.for_ and " " in a.for_.strip():
        raise Refused("--for is one name, like codex:aec")
    actor = a.by.strip() + (f" for {a.for_.strip()}" if a.for_ else "")
    single_line("--note", a.note)
    single_line("--last-processed", a.last_processed)
    single_line("--at", a.at)
    single_line("--waiting-on", a.waiting_on)
    if a.waiting_on is not None and canon(a.state) not in WAITING - {"blocked"}:
        raise Refused(f"--waiting-on goes with a wait (input-required or auth-required), not '{a.state}'; "
                      "leaving a wait clears it")
    p = resolve(a.dir, a.id)
    err, note = shared_copy_error(p, not a.no_fetch)
    if note:
        print(f"note: {note}", file=sys.stderr)
    if err:
        raise Refused(err)
    with Lock(a.dir.resolve()):
        text = p.read_text(encoding="utf-8")
        digest = hashlib.sha256(text.encode()).hexdigest()
        # judge the file as this `set` will leave its fingerprints: it fills missing ones itself, so an
        # enforced missing-fp must not refuse the very step that fixes it (Codex on #85); the result is re-checked below
        fills = not is_note and a.state not in ("prepared", "canceled")
        problems, meta, log = problems_in(add_fingerprints(text, a.dir) if fills else text, p.stem, a.dir / "outputs")
        problems = [x for x in problems if not x.startswith("warning:")]   # warnings never block
        if problems:
            raise Refused("the file has problems; fix them first (or record 'blocked' by hand):\n  " + "\n  ".join(problems))
        states = [e["state"] for e in log]
        cur = last_state_of(log)
        if a.expect and canon(cur) != canon(a.expect):
            raise Refused(f"expected '{a.expect}' but it is '{cur}': someone else moved it; re-read it first")
        contract = meta.get("contract") or "relay-kit/handoff@1"
        for err in (legal(states, a.state, contract), actor_error(meta, a.state, actor, contract, a.note)):
            if err:
                raise Refused(err)
        if a.waiting_on is not None:
            err = waiting_on_error(a.waiting_on.strip(), contract)
            if err:
                raise Refused(err)
        if a.state in NOTE_REQUIRED and not a.note:
            raise Refused(f"'{a.state}' needs --note (how it was sent / what it waits on / where the output is / why it ended)")
        if not is_note and a.state != "prepared" and TODO_RE.search(text) and a.state not in ({"canceled", "superseded"} | WAITING):
            raise Refused("TODO placeholders are still in the file; fill them before it leaves 'prepared'")
        if a.state == "completed" and not (a.dir / "outputs" / f"{a.id}.md").exists():
            raise Refused(f"completed needs outputs/{a.id}.md to exist")
        when, note = now(), a.note
        if not a.at and log and when < log[-1]["at"]:
            raise Refused(f"the clock says {when}, earlier than the last log line ({log[-1]['at']}); check the times or use --at")
        if a.at:   # recording after the fact: the line carries the event time, the note the recording time
            when = event_time(a.at, log[-1]["at"])
            note = f"{note or ''} (recorded {now()})".strip()
        line = f"- {when} | {a.state} | {actor} |" + (f" {note}" if note else "")
        _, _, _, span = parse_text(text, p.stem)
        log_text = text[span[0]:span[1]].rstrip("\n")
        new_text = text[:span[0]] + (log_text + "\n" if log_text else "") + line + "\n" + text[span[1]:].lstrip("\n")
        if not is_note:   # @5: a note moves nothing but the log
            new_text = re.sub(r"^status:.*$", f"status: {a.state}", new_text, count=1, flags=re.M)
        if not is_note and a.state not in ("prepared", "canceled"):   # DEC-214: the tool fills fingerprints, nobody by hand
            new_text = add_fingerprints(new_text, a.dir)
        if a.last_processed:
            new_text = re.sub(r"^last_processed:.*$", f"last_processed: {a.last_processed}", new_text, count=1, flags=re.M)
        if a.waiting_on is not None:   # @4: who the wait is on; a wait without --waiting-on keeps what it had
            new_text = set_front(new_text, "waiting_on", a.waiting_on.strip())
        elif not is_note and a.state not in WAITING and waiting_on(meta) is not None:   # leaving the wait clears it
            new_text = set_front(new_text, "waiting_on", "")
        after, _, _ = problems_in(new_text, p.stem, a.dir / "outputs")
        after = [x for x in after if not x.startswith("warning:")]
        if after:
            raise Refused("the update would leave the file invalid:\n  " + "\n  ".join(after))
        if hashlib.sha256(p.read_text(encoding="utf-8").encode()).hexdigest() != digest:
            raise Refused("the file changed while updating; re-read it and retry")
        atomic_write(p, new_text)
    print(f"{a.id}: note added ({cur})" if is_note else f"{a.id}: {cur} -> {a.state}")


def set_front(text, key, value):
    """`text` with front-matter `key:` set to `value` (added before the closing '---' if absent)."""
    head_end = text.index("\n---", 3) + 1   # the closing fence of the front matter
    head, rest = text[:head_end], text[head_end:]
    line = f"{key}: {value}".rstrip()
    if re.search(rf"^{re.escape(key)}:.*$", head, re.M):
        head = re.sub(rf"^{re.escape(key)}:.*$", lambda _: line, head, count=1, flags=re.M)
    else:
        head += line + "\n"
    return head + rest


def cmd_list(a):
    rows = []
    for p in sorted(a.dir.glob("HO-*.md")):
        try:
            meta, log, _, _ = parse_text(p.read_text(encoding="utf-8"), p.stem)
        except Refused as e:
            rows.append((p.stem, "?", "", "", str(e)))
            continue
        if a.status and canon(meta.get("status")) != canon(a.status):
            continue
        last = log[-1] if log else {}
        rows.append((alias(meta.get("id", p.stem)), meta.get("status", "?"), meta.get("from", ""), meta.get("to", ""),
                     f"{meta.get('title', '')}  [{last.get('at', '')} {last.get('actor', '')}]"))
    if not rows:
        print("no handoffs")
    for r in rows:
        print(shown(f"{r[0]}  {r[1]:<12} {r[2]} -> {r[3]}  {r[4]}"))


FIXED = ("id", "from", "to", "created")


def history_problems(d, base):
    """Against git revision `base`: no handoff removed, its id/from/to/created unchanged, and its
    earlier log lines still first, in order (protected writes, after a merge as well)."""
    def git(*args):
        return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    prefix = git("rev-parse", "--show-prefix").stdout.strip()
    mb = git("merge-base", base, "HEAD")
    if mb.returncode != 0:
        return [f"--base {base}: {mb.stderr.strip() or 'no common history with HEAD'}"]
    base = mb.stdout.strip()   # compare with where this branch left the base, not the base's tip
    listed = git("ls-tree", "-r", "-z", "--name-only", base, "--", ".")   # -z: names with spaces stay whole
    if listed.returncode != 0:
        return [f"--base {base}: {listed.stderr.strip() or 'not a git revision'}"]
    # Handoffs are HO-*.md anywhere under the folder (archived into a subfolder still counts),
    # except in its own outputs/ folder, which holds results under the same names. Every copy is
    # compared: one handoff may live in only one place, so a second copy is itself a problem.
    is_handoff = lambda rel: re.match(rf"^{ID_PAT}\.md$", rel.name) and rel.parts[0] != "outputs"
    here, out = {}, []
    for q in sorted(d.rglob("HO-*.md")):
        if is_handoff(q.relative_to(d)):
            if q.is_symlink():   # a link would let one file stand in for another (or for its output)
                out.append(f"{q.relative_to(d).as_posix()}: is a symlink; a handoff must be a file of its own")
                continue
            here.setdefault(q.name, []).append(q)
    out += [f"{name}: {len(ps)} copies (" + ", ".join(q.relative_to(d).as_posix() for q in ps) + "); a handoff lives in one place"
            for name, ps in sorted(here.items()) if len(ps) > 1]
    for rel in sorted({pathlib.PurePosixPath(x) for x in listed.stdout.split("\0") if x}, key=str):
        if not is_handoff(rel):
            continue
        name = rel.name
        shown = git("show", f"{base}:{prefix}{rel.as_posix()}")
        if shown.returncode != 0:   # fail closed: a base version that can't be read can't vouch for anything
            out.append(f"{rel.as_posix()}: its version at {base[:7]} can't be read ({shown.stderr.strip()})")
            continue
        old_text = shown.stdout
        for p in here.get(name, []) or [None]:
            if p is None:
                out.append(f"{name}: removed since {base[:7]}")
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                out.append(f"{p.relative_to(d).as_posix()}: can't be read ({e.__class__.__name__})")
                continue
            try:
                old_meta, old_log, _, _ = parse_text(old_text, name)
            except Refused:   # unreadable at the base: it may not change at all until it's fixed in a new handoff
                if text != old_text:
                    out.append(f"{p.relative_to(d).as_posix()}: changed since {base[:7]}, where it couldn't be read as a handoff")
                continue
            try:
                meta, log, _, _ = parse_text(text, name)
            except Refused as e:
                out.append(f"{p.relative_to(d).as_posix()}: can't be read any more ({e}), though it could at {base[:7]}")
                continue
            for k in FIXED:
                if old_meta.get(k, "") != meta.get(k, ""):
                    out.append(f"{name}: '{k}' changed since {base[:7]} ({old_meta.get(k)!r} -> {meta.get(k)!r}); open a new handoff instead")
            if log[:len(old_log)] != old_log:
                out.append(f"{name}: earlier log lines changed since {base[:7]}; the log is append-only")
            if old_meta.get("status") not in (None, "prepared"):   # delivered: what was asked and allowed only grows
                for sec in ("Task", "Authorized"):
                    pat = rf"^## {sec}[ \t]*\n(.*?)(?=^## |\Z)"
                    o, n = re.search(pat, old_text, re.S | re.M), re.search(pat, text, re.S | re.M)
                    if o and (not n or not n.group(1).rstrip().startswith(o.group(1).rstrip())):
                        out.append(f"{name}: '## {sec}' was rewritten after delivery; append an update instead")
    return out


# DEC-237 (warn-only, stage 1): provenance lines on handoff outputs, and a cross-family reviewer
# on completed ones. Only outputs new or changed since `check --base` are read; old ones never are.
PROVENANCE = (("Author:", re.compile(r"\bAuthor:[ \t]*\S"), "Author: <your actor id, e.g. claude:relay-kit#wake-20261117-15>"),
              ("Reviewer:", re.compile(r"\bReviewer:[ \t]*\S"), "Reviewer: <who reviewed it, or 'none yet'>"),
              ("model=", re.compile(r"\bmodel=[ \t]*\S"), "model=<the model that wrote it, e.g. claude-opus-5-5>"))
FAMILIES = {"anthropic": ("claude", "anthropic", "opus", "sonnet", "haiku", "fable"),
            "openai": ("kate", "gpt", "openai", "chatgpt", "codex", "abigail", "o1", "o3", "o4"),
            "google": ("gemini", "google"),
            "github": ("copilot",)}


def families_in(text):
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    return {f for f, keys in FAMILIES.items() if words & set(keys)}


def output_header(text):
    """The lines before the first '## ' heading: where the provenance lines go."""
    m = re.search(r"^## ", text, re.M)
    return text[:m.start()] if m else text


def provenance_warnings(name, text):
    head = output_header(text)
    # model= is the writer's: top-level or inside the Author: field, never only in the Reviewer:
    # signature (Copilot on #66), so it is read with the same attribution as cross_family_warning().
    missing = [(label, add) for label, rx, add in PROVENANCE
               if not (author_model(header_fields(head)) if label == "model=" else rx.search(head))]
    if not missing:
        return []
    return [f"outputs/{name}: warning: no {', '.join(l for l, _ in missing)} line in the header (DEC-237); "
            "add near the top, before the first '## ': " + " · ".join(a for _, a in missing)]


FIELD_RE = re.compile(r"\b(Author:|Reviewer:|model=)", re.I)


def header_fields(head):
    """Each provenance field in the header as (key, value). A field runs to the next field key that
    stands outside parentheses, or to the end of its line, whatever separates them ('·', '|', ';',
    a comma, a bullet), so 'Reviewer: Kate (API instance, model=gpt-6.1-sol)' keeps its model= and
    'Reviewer: Codex; model=gpt-5-codex' doesn't. Markdown emphasis is dropped first."""
    out = []
    for line in head.replace("*", "").splitlines():
        depth, starts = 0, []
        for i, ch in enumerate(line):
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth = max(0, depth - 1)
            elif depth == 0:
                m = FIELD_RE.match(line, i)
                if m and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
                    starts.append((i, m.group(1).lower()))
        for k, (i, key) in enumerate(starts):
            end = starts[k + 1][0] if k + 1 < len(starts) else len(line)
            val = line[i + len(key):end].strip(" \t·|;,-_")
            out.append((key, val))
    return out


def author_model(fields):
    """The writer's model: a top-level model=, else one inside the Author: field ("Author: codex:rk#1
    (model=gpt-5-codex)"); never one inside the Reviewer: signature, which is the reviewer's own."""
    model = next((v for k, v in fields if k == "model=" and v), "")
    if not model:
        model = next((m.group(1) for k, v in fields if k == "author:"
                      for m in [re.search(r"\bmodel=\s*([^\s)·|,;]+)", v)] if m), "")
    return model


def cross_family_warning(name, text):
    """A completed output needs a '## From Kate' section or a Reviewer: naming another model family."""
    if re.search(r"^## From Kate\b", text, re.M):
        return []
    fields = header_fields(output_header(text))
    model = author_model(fields)
    # The author's family: from its model=, else from the Author: actor id when there's no model=.
    # A model of no known family is unknown, not Anthropic (Copilot on #66): the warning stays.
    if model:
        author = families_in(re.split(r"[\s(]", model, 1)[0])
    else:
        author = families_in(next((re.split(r"[\s(]", v, 1)[0] for k, v in fields if k == "author:"), ""))
    said = next((v for k, v in fields if k == "reviewer:"), None)
    if said is not None and author:
        other = families_in(said) - author
        # Pending or negated anywhere in the signature: "none yet (Kate asked below)" and "Kate (pending)"
        # name a family but record no review. An output that is itself a review of another family's
        # work gets no exemption (Kate on #66): that review isn't a review of this output.
        reviewed = not re.search(
            r"\b(none|n/a|pending|not( yet)?|unreviewed|to be|requested|asked|awaiting|waiting)\b|same[- ]family"
            r"|\bno\b(?!\s+(major\s+|blocking\s+|new\s+|open\s+)?(findings?|issues?|problems?|objections?|concerns?)\b)",
            said, re.I)
        if other and reviewed:
            return []
    return [f"outputs/{name}: warning: completed with no cross-family review (DEC-237): add a '## From Kate' "
            "section with her reply, or name the other-family reviewer on the Reviewer: line "
            "(e.g. 'Reviewer: Kate (API instance, gpt-6.1-sol)'). A Claude-on-Claude review is same-family, and an "
            "output that is itself a review of another family's work still needs its own reviewer"]


def output_warnings(d, base):
    """Outputs new or changed since `base` (and only those: an output nobody touched is never read, even
    when its handoff moves): the provenance check, and the cross-family check when the handoff, found
    anywhere under the folder except the top-level outputs/, is completed."""
    def git(*args):
        return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    mb = git("merge-base", base, "HEAD")
    if mb.returncode != 0:
        return []   # history_problems reports an unreadable base
    changed = git("diff", "--name-only", "-z", "--relative", mb.stdout.strip(), "--", "outputs")
    untracked = git("ls-files", "-z", "--others", "--exclude-standard", "--", "outputs")   # new, not yet committed
    names = {pathlib.PurePosixPath(x) for x in (changed.stdout + untracked.stdout).split("\0") if x}
    outs = sorted(x.name for x in names if len(x.parts) == 2 and re.match(rf"^{ID_PAT}\.md$", x.name))
    out = []
    for o in outs:
        op = d / "outputs" / o
        if not op.exists():
            continue
        text = op.read_text(encoding="utf-8", errors="replace")
        out += provenance_warnings(o, text)
        hp = next((x for x in sorted(d.rglob(o)) if x.relative_to(d).parts[0] != "outputs"), None)
        if not hp:
            continue
        try:
            meta = parse_text(hp.read_text(encoding="utf-8"), hp.stem)[0]
        except Refused:
            continue
        if meta.get("status") == "completed":
            out += cross_family_warning(o, text)
    return out


def stale_format_warnings(d, files):
    """A handoff made in an older format after a newer one was adopted means the session that
    made it runs an old copy of this skill or script, without the newer protections. Adoption
    times come from .ledger.json: {"contract_since": {"relay-kit/handoff@2": "2026-11-02T00:03Z"}};
    each version up to this script's own counts, so an @1 file made after @2's date is named even
    when @3 has no date yet."""
    try:
        sinces = json.loads((d / ".ledger.json").read_text(encoding="utf-8")).get("contract_since", {})
        sinces = {k: v for k, v in sinces.items()} if isinstance(sinces, dict) else {}
    except (FileNotFoundError, ValueError, AttributeError):
        return []
    newer = re.compile(r"^relay-kit/handoff@(\d+)$")
    mine_v = int(CONTRACT.rsplit("@", 1)[1])
    adopted, out = [], []   # (version, time, contract, as written), versions above @1 up to this script's
    for k, v in sinces.items():
        m = newer.match(k)
        if not m or not v or int(m.group(1)) > mine_v:
            continue
        t = parse_utc(v)
        if t is None:
            out.append(f".ledger.json: warning: contract_since {v!r} isn't an ISO time with a zone; stale copies weren't looked for")
            return out
        adopted.append((int(m.group(1)), t, k, v))
    if not adopted:
        return []
    for p in files:
        try:
            meta, log, _, _ = parse_text(p.read_text(encoding="utf-8"), p.stem)
        except Refused:
            out.append(f"{p.name}: warning: unreadable; if it's new, the session that made it may have an old copy")
            continue
        contract = meta.get("contract") or "relay-kit/handoff@1"
        m = newer.match(contract)
        if not m or int(m.group(1)) >= mine_v:   # a newer version means *this* copy is the old one
            continue
        later = [a for a in adopted if a[0] > int(m.group(1))]
        if not later:
            continue
        _, since_t, which, since = min(later, key=lambda a: a[1])
        created = parse_utc(meta.get("created", ""))
        if created is None:
            out.append(f"{p.name}: warning: 'created' {meta.get('created')!r} isn't a time with a zone; couldn't tell if it's stale")
            continue
        if created >= since_t:
            who = log[0]["actor"] if log else meta.get("from", "?")
            out.append(f"{p.name}: warning: made in {contract} at {meta.get('created')}, after {which} was adopted "
                       f"({since}); {who} is using an old copy of the handoff-ledger skill or script")
    return out


def cmd_check(a):
    total, ids, per_file = [], {}, []
    if exceptions_manifest(a.dir) is not None and (pathlib.Path(a.dir).is_symlink() or not pathlib.Path(a.dir).is_dir()):
        # fail closed: the walk below lists only a link's target, and a missing folder lists nothing, so a handoffs
        # folder replaced by a link or deleted would pass with nothing checked (Codex security on #85)
        print(f"PROBLEM {shown(str(a.dir))}: the handoffs folder is missing or a symlink; it must be a folder of its own")
        sys.exit(1)
    files = sorted(a.dir.glob("HO-*.md"))
    total += stale_format_warnings(a.dir, files)
    man = exceptions_manifest(a.dir)
    if man is not None and man["enforce"] and not a.base:
        # enforcing needs history: a handoff deleted, or edited out of being one (no status line) and moved, can't be told
        # from one that never existed without a baseline (Codex security on #85). Default to the shared main branch;
        # with none, fail closed rather than pass on an unbaselined tree
        ok = subprocess.run(["git", "-C", str(a.dir), "rev-parse", "--verify", "--quiet", "origin/main"],
                            capture_output=True, text=True, encoding="utf-8").returncode == 0
        if ok:
            a.base = "origin/main"
        else:
            total.append(f"enforcing needs a history baseline to catch removed handoffs, and there's no origin/main here; "
                         "run check with --base <revision>")
    if a.base:
        total += history_problems(a.dir, a.base)
        total += output_warnings(a.dir, a.base)
    for p in files:
        problems, meta, _ = problems_in(p.read_text(encoding="utf-8"), p.stem, a.dir / "outputs")
        if meta and meta.get("id") in ids:
            problems.append(f"duplicate id with {ids[meta['id']]}")
        if meta:
            ids[meta.get("id")] = p.name
        per_file += [(x.startswith("warning: "), f"{p.name}: {x.removeprefix('warning: ')}") for x in problems]
    if exceptions_manifest(a.dir) is not None:   # archiving a handoff must not take it out of enforcement (Codex on #85)
        for p in archived_handoffs(a.dir):   # every per-file rule, so status must agree with the log (Codex on #85)
            problems, meta, _ = problems_in(p.read_text(encoding="utf-8"), p.stem, a.dir / "outputs")
            per_file += [(x.startswith("warning: "), f"{p.relative_to(a.dir).as_posix()}: {x.removeprefix('warning: ')}")
                         for x in problems]
        # without --base too: a link (to a file or a whole folder) would drop handoffs from the checks above, since
        # rglob and archived_handoffs don't follow them; so any link in the handoffs folder outside outputs/ is a problem
        # (Codex on #85: a file link, then a symlinked archive folder)
        for root, dirs, names in os.walk(a.dir, followlinks=False):
            for n in sorted(dirs + names):
                q = pathlib.Path(root) / n
                rel = q.relative_to(a.dir)
                if q.is_symlink() and rel.parts[0] != "outputs":
                    per_file.append((False, f"{rel.as_posix()}: is a symlink; the handoffs folder holds files and folders of its own"))
                elif q.is_file() and rel.parts[0] == "outputs":
                    # outputs/ isn't checked, so a handoff moved there would drop out (Codex security on #85). A handoff
                    # opens with front matter holding its id and status; an output that only quotes one (a review
                    # report with a "## Authorized" example, say) doesn't (Codex on #85)
                    try:
                        out_text = q.read_bytes().decode("utf-8", "replace")
                    except OSError:
                        continue
                    fm = re.match(r"---[^\S\n]*\n(.*?)\n---[^\S\n]*(?:\n|$)", out_text, re.S)
                    if fm and re.search(rf"^[^\S\n]*id[^\S\n]*:[^\S\n]*['\"]?{ID_PAT}\b", fm.group(1), re.M) \
                            and re.search(r"^[^\S\n]*status[^\S\n]*:", fm.group(1), re.M):
                        per_file.append((False, f"{rel.as_posix()}: is a handoff (front matter with an id and status) inside "
                                                "outputs/, which isn't checked; handoffs live outside outputs/"))
                elif q.is_file() and rel.parts[0] != "outputs" and not re.match(rf"^{ID_PAT}\.md$", n):
                    # a handoff renamed out of the HO-*.md pattern would drop out of every check above; --base catches
                    # it, but it's optional, so a file that still reads as a handoff is a problem here (Codex on #85)
                    try:
                        head = q.read_bytes().decode("utf-8", "replace")   # the whole file: padding could push id: past any cutoff (Codex on #85)
                    except OSError:
                        continue
                    # any id line that names a handoff counts, quoted or with a trailing comment as parse_text allows
                    # (Codex on #85): a file that merely mentions one in prose is rare outside outputs/, and safer flagged
                    hm = re.search(rf"^[^\S\n]*id[^\S\n]*:[^\S\n]*['\"]?({ID_PAT})\b", head, re.M)
                    if hm:
                        per_file.append((False, f"{rel.as_posix()}: holds handoff {hm.group(1)} but isn't named {hm.group(1)}.md"))
    # A path is the writer's: severity is decided before it is prefixed (above), and a path that could
    # pass for a severity marker or a second line is refused outright (Codex on #85: 'archive: warning: /').
    for q in sorted(a.dir.rglob("HO-*.md")):
        rel = q.relative_to(a.dir).as_posix()
        if any(c in rel for c in ":\n\r"):
            per_file.append((False, f"{rel!r}: a handoff path may not contain ':' or a line break"))
    if (a.dir / LOCK).exists():
        total.append(f"{LOCK} exists: an update is running or was interrupted")
    warnings = [x for x in total if ": warning: " in x]
    total = [x for x in total if ": warning: " not in x]
    warnings = [w.replace(": warning: ", ": ", 1) for w in warnings] + [x for warn, x in per_file if warn]
    total += [x for warn, x in per_file if not warn]
    for w in warnings:
        print("WARNING", shown(w))
    for t in total:
        print("PROBLEM", shown(t))
    print(f"{len(files)} handoff(s), {len(total)} problem(s)" + (f", {len(warnings)} warning(s)" if warnings else "")
          + (f", {len(_EXCEPTED)} fingerprint finding(s) excepted by governance/{EXCEPTIONS_FILE} (accepted, not verified)"
             if _EXCEPTED else ""))
    sys.exit(1 if total else 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", type=pathlib.Path, default=None,
                    help="the handoffs folder (default: $RELAYKIT_RECORDS/handoffs, else ./handoffs, else the records clone found nearby)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new")
    n.add_argument("--from", dest="frm", required=True)
    n.add_argument("--to", required=True)
    n.add_argument("--title", required=True)
    n.add_argument("--source")
    n.add_argument("--last-processed")
    n.add_argument("--reply-to")
    n.add_argument("--by", help="the sender with a session (claude:aec#01N4); default $RELAYKIT_ACTOR")
    n.add_argument("--lane", help="lane code in the id (default: .ledger.json 'lanes', else from --from)")
    n.add_argument("--review", action="store_true", help="an adversarial review handoff (--to review:<who>); fills Task, Context, Expected output and Limits")
    n.add_argument("--artifact", help="with --review: what to review (a PR, branch or file)")
    n.add_argument("--spec", help="with --review: what it must meet")
    n.add_argument("--touches", help="optional: comma-separated paths, globs or thread URLs this work will change; status.py --touching warns others")
    s = sub.add_parser("set")
    s.add_argument("id")
    s.add_argument("state", choices=STATES + sorted(OLD_NAMES),
                   help="an @3 state; @2 names (sent, in_progress, cancelled) are written as their @3 names, 'blocked' is refused")
    s.add_argument("--by", help="who is writing, with a session (claude:aec#01N4); default $RELAYKIT_ACTOR")
    s.add_argument("--for", dest="for_", help="record this step for another party (e.g. a chat-only recipient); the note says where it came from")
    s.add_argument("--expect", choices=STATES + sorted(OLD_NAMES), help="refuse unless the handoff is in this state now (compare-and-swap)")
    s.add_argument("--no-fetch", action="store_true", help="compare with the shared copy as last fetched")
    s.add_argument("--note")
    s.add_argument("--last-processed")
    s.add_argument("--waiting-on", help="with input-required or auth-required (handoff@4 files): who it waits on, "
                                        "one name: the owner (zach), a lane (claude:aec), a Kate, a contributor; "
                                        "leaving the wait clears it")
    s.add_argument("--at", help="when the event happened, if recording it later (ISO, e.g. 2026-10-28T17:51Z)")
    o = sub.add_parser("note", help="add a progress note without changing state (handoff@5 files)")
    o.add_argument("id")
    o.add_argument("note", help="one line of progress; the sender, the recipient or the owner writes it")
    o.add_argument("--by", help="who is writing, with a session (claude:aec#01N4); default $RELAYKIT_ACTOR")
    o.add_argument("--expect", choices=STATES + sorted(OLD_NAMES), help="refuse unless the handoff is in this state now")
    o.add_argument("--no-fetch", action="store_true", help="compare with the shared copy as last fetched")
    o.add_argument("--at", help="when it happened, if recording it later (ISO, e.g. 2026-10-28T17:51Z)")
    o.set_defaults(state=NOTE, for_=None, last_processed=None, waiting_on=None)
    l = sub.add_parser("list")
    l.add_argument("--status", choices=STATES + sorted(OLD_NAMES), help="@2 names match their @3 equivalents")
    f = sub.add_parser("fingerprint", help="print the fingerprint line for decisions (DEC-214), to paste under ## Authorized")
    f.add_argument("ids", nargs="+", metavar="DEC-NNN")
    x = sub.add_parser("exceptions", help="print candidate fingerprint exceptions (finished handoffs) for the owner to review "
                                          "into governance/fingerprint-exceptions.json")
    x.add_argument("--include-live", action="store_true", help="also list live handoffs (each is a call for the owner)")
    c = sub.add_parser("check")
    c.add_argument("--base", help="git revision: also check no handoff was removed or had its header or earlier log lines changed")
    a = ap.parse_args()
    global OWNER, LANES
    try:
        a.dir, where = find_dir(a.dir)
        OWNER, LANES, note = load_config(a.dir)
        for n_ in (where, note):
            if n_:
                print(f"note: {n_}", file=sys.stderr)
        {"new": cmd_new, "set": cmd_set, "note": cmd_set, "list": cmd_list, "check": cmd_check, "fingerprint": cmd_fingerprint,
         "exceptions": cmd_exceptions}[a.cmd](a)
    except Refused as e:
        sys.exit(shown(f"refused: {e}"))


if __name__ == "__main__":
    main()
