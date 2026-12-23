# Agent definition: `relay-kit/agent@1` (draft)

- Status: **draft for review, not a registered contract.** Nothing reads or writes this format yet; it is
  not in [governance/contracts.json](../governance/contracts.json), and no code or test implements it.
  It is registered, with a reader, a checker and tests, only if the owner accepts the design.
- Author: claude:relay-kit#wake-20261223-03, a scheduled run. Reviewer: none yet (a traceability review is
  asked of Telosmith, `claude:aec`, same family; a cross-family review is asked of Kate in the handoff
  output). model=claude-opus-5-5 (configured; the serving model may differ).
- Basis: handoff HO-RK-20261223-M3Z0 (private records), from the owner's direction DEC-20261223-8EY9 and
  the suggestions he endorsed with it. Its sibling handoffs are HO-INF-20261223-BBMV (the runtime) and
  HO-PRO-20261223-JS16 (the first Socket in use). Their text stays in the private records.
- Everything below is this note's proposal unless it names a decision.

Files: the schema is [agent/agent-1.schema.json](agent/agent-1.schema.json); two example definitions are
[agent/examples/prospero-writer.agent.json](agent/examples/prospero-writer.agent.json) and
[agent/examples/anamnesis-synthesiser.agent.json](agent/examples/anamnesis-synthesiser.agent.json).

## 1. What this is for

DEC-20261223-8EY9 separates three things:

| Thing | What it is | Where it is defined |
|---|---|---|
| **Tool** | a reusable, callable capability | the tool's repository, with its Sockets declared in its tool manifest (DEC-177) |
| **Agent** | instructions, the capabilities it may use, and delegated authority | **an agent@1 file in the repository that owns the role** (this note) |
| **Runtime** | the infrastructure an agent runs on | Infra (HO-INF-20261223-BBMV), general, not tied to one product |

agent@1 is the contract between the repository and the runtime: the repository says what the agent is,
what it may touch and how its work is judged; the runtime reads that and nothing else to start it. The
runtime adds nothing to the agent's authority, and an assignment can only narrow it.

Each invocation rebuilds its context instead of relying on a long-lived thread: the versioned seed, the
assignment, retrieval through the Sockets it consumes, prior work and decisions, and its tools and
authority. agent@1 names each of those inputs so a run can say which version of each it read.

## 2. Where it lives

- One file per agent: `agents/<name>.agent.json` in the repository that owns the role, for example
  `agents/writer.agent.json` in Prospero. JSON, so any reader can parse it with a standard library.
- The seed is a separate Markdown file the definition names by path (`seed.path`), usually
  `agents/<name>.seed.md`. Prose lives in the seed; the definition holds only what a runtime or a
  checker has to read mechanically.
- The agent's id is `<repository>/<name>` (`prospero/writer`). Its version is the commit of the
  repository the runtime read it at. There is no version number inside the file: the commit is the pin,
  and a run records it (§7).

## 3. The fields

The schema has the full list. In short:

| Field | Says | Rule |
|---|---|---|
| `contract` | `relay-kit/agent@1` | a reader refuses any other value |
| `id`, `kind` | the agent and its kind: `dev`, `ops`, `research` or `other` (with `kind_note`) | §4 |
| `purpose` | one paragraph: what the agent is for | `purpose_refs` links it to the repository's purpose records (Telosmith ids), so a reviewer can trace it |
| `seed` | the path of the seed | read at the run's pin |
| `context` | the ordered inputs each invocation rebuilds from | each says what to do when it is missing (§5) |
| `consumes` | the Sockets the agent uses, each with its contract version | §5 |
| `authority` | what it may read, write and decide; what waits for the owner; what it never does | default deny (§6) |
| `success_tests` | named tests, written before any run | §6 |
| `backend` | the preferred implementation, and which others are acceptable | the runtime picks one and records which (§7) |
| `reports` | where results and observed deficiencies go | §4, §7 |
| `authorized_by` | the decision ids that grant the authority | an agent-written line is not a grant (P-02) |

## 4. Development and operational agents of the same repository

Both draw on the same repository, but they differ in purpose, authority and success tests:

| | Development agent (`kind: dev`) | Operational agent (`kind: ops`) |
|---|---|---|
| Works on | the repository: code, tests, docs, records | real work using the repository's tools: a manuscript, a library, a report |
| May write | branches and pull requests in its repository | its work products, in the place the assignment names; **never the repository's code** |
| Success tests | tests pass, CI green, review findings handled | the work product meets its named tests; the owner accepts it |
| Waits for the owner | merges, contract and purpose changes | publication, anything that leaves the owner's records, accepting edits |

The two are linked both ways: an operational agent names its development agent in
`reports.deficiencies.to`, and a development agent lists the operational agents it serves in
`reports.serves`.

**Reporting an observed deficiency.** When an operational agent can't do part of its work with the tools
it has, it records a deficiency instead of working around it silently:

```json
{"agent": "prospero/writer", "run": "<run id>", "observed_at": "2026-12-23T03:40Z",
 "attempted": "verify a quotation from a long passage",
 "failed": "the Socket cut the passage at 4,000 characters",
 "evidence": ["<run record locator>"], "count": 3,
 "suggested": "a whole-passage fetch (the agent's suggestion, not a requirement)"}
```

- The route is the one in `reports.deficiencies.route`: today a handoff (relay-kit/handoff@5) to the
  development lane, citing the run; the field allows a file path for agents that have no lane.
- Evidence is cited by locator, never quoted, so a report can't carry private material into a public
  repository.
- A deficiency is evidence, not a request with authority: it gives the development agent a reason to
  propose a change, and the usual rules for proposals still apply.
- `count` is how often the run hit it. A development agent reading several reports can tell a repeated
  gap from a one-off, which is the point of the feedback loop.

## 5. Context and Sockets: say what was read and what was dropped

Three shapes from this month's conversations are reused rather than reinvented:

- **A pin with a read-at time** (the Socket thread). Every context input and every Socket answer the run
  used is recorded as `{what, pin, read_at}`. `pin_policy: "pinned"` refuses an unpinned reference, as
  Prospero's Socket client already does.
- **A declared outcome for what a reader drops** (the seam thread). Each Socket entry declares
  `on_excess`: `refuse` (refuse loudly), `keep` (keep everything) or `cut` (cut, with a count). A run
  that used `cut` lists `{why, count, which}` in its record's `dropped`. A reader that declares one
  outcome and does another is a finding.
- **A status that is always returned** (the library prototype's answers). Every run ends in one of the
  handoff@3 task states, never silence (§7).

Each `consumes` entry names the Socket as `<tool>:<socket id>` from the tool's manifest and gives the
**contract version** of its answers. A Socket with no published contract is named with `"contract":
null` and a `prototype` locator (a pull request and the answer shape it was coded against). That is
allowed, but it is visible: a checker can list every agent that depends on an unversioned Socket, and the
change that versions it shows up on both sides. (This answers Prospero's gap G7.)

`context` entries are ordered. Each has a `kind` (`seed`, `assignment`, `socket`, `records`, `paths`)
and an `on_missing`: `refuse` (the run does not start) or `continue` (it starts and the run record says
what was missing). The seed and the assignment are always `refuse`.

## 6. Authority and success tests

**Authority is default deny.** `authority` lists what the agent may `read`, `write` and `decide`, what
`waits_for_owner`, and what it must `never` do. Anything not listed is not allowed. The assignment can
narrow these lists, never widen them; a runtime that receives an assignment asking for more refuses it
with `rejected` and says which entry. `authorized_by` names the decision ids that grant the lists; a
definition whose `authorized_by` is empty can be read and checked but not run.

The lists are plain strings, for people to read and for checkers to compare; agent@1 does not try to be a
policy language. The runtime enforces what it can (credentials scoped to the listed writes, for
example), and the definition says which entries the runtime enforces and which are the agent's own
discipline (`enforced_by: runtime | agent`). The difference matters: a promise is not a guard (P-06).

**Success tests follow DEC-20261222-AZ28's first pattern:** name each test separately, write them down
before the work runs, and don't let one stand in for another. In the definition:

- each test has an `id`, a one-line `statement` and a `judge`: `check` (a mechanical check), `review`
  (a reviewer other than the agent) or `owner`;
- an assignment may add tests, but only before the run starts; a test added after is recorded as added
  late;
- the run reports every test as `pass`, `fail` or `not_assessed`, each with its evidence. There is no
  overall pass that hides one test behind another; `not_assessed` is never counted as a pass.
- an agent never judges its own `review` or `owner` test.

## 7. What a run records

The runtime (not the agent) writes one record per invocation, so the record doesn't depend on the agent
telling the truth about itself:

```json
{"agent": "prospero/writer", "definition_pin": "<repo>@<commit>", "seed_pin": "<commit>",
 "assignment": "<handoff id or locator>", "backend_used": {"implementation": "...", "model": "..."},
 "context_read": [{"what": "seed", "pin": "<commit>", "read_at": "..."}],
 "dropped": [], "status": "completed", "outputs": ["<locator>"],
 "tests": [{"id": "T1", "result": "pass", "evidence": "<locator>"}],
 "deficiencies": ["<handoff id>"]}
```

- `status` is a handoff@3 task state (`completed`, `failed`, `input-required`, `auth-required`,
  `rejected`, `canceled`). A run that stops for any reason still writes its record.
- `backend_used` is what actually ran. `backend.preferred` is a preference; `backend.acceptable` is the
  list the runtime may choose from. If none of them is available the run is `failed` with that reason,
  not silently moved to another backend.
- The record format itself (`relay-kit/agent-run@1`, say) is the runtime's contract to settle with
  Infra; this note only says what it must contain for agent@1's promises to be checkable.

## 8. What agent@1 does not do

- It does not run anything, schedule anything or grant anything. A definition without an accepted
  `authorized_by` is a proposal.
- It does not replace a lane's prompt and lane rules for the Kairos lanes that exist today. Whether those
  lanes move onto agent@1 definitions is a later question (Q5).
- It is not a policy language and not a sandbox; the runtime's credentials are the guard.

## 9. Open questions for the owner

1. **Is the authority list the ceiling?** This draft makes the definition the most an agent may ever do,
   with assignments only narrowing it. The alternative is that an assignment the owner signs may widen it
   for one run. The draft chose the ceiling because it keeps the definition reviewable on its own.
2. **Who may change a definition?** A development agent could open a PR that widens an operational
   agent's authority. The draft proposes that any change to `authority`, `authorized_by` or
   `success_tests` is a `Decision:` PR for the owner, like a purpose change.
3. **Which reader does a hosted operational agent run as?** Prospero's G5: a library withholds
   `local only` items from hosted readers. agent@1 can state the reader (`consumes[].reader`), but which
   one Prospero's writer gets is the owner's call.
4. **Where do deficiency reports go when the development lane doesn't run?** The draft sends them as
   handoffs; a parked lane would collect them unread. A file inbox is the fallback the schema allows.
5. **Should the existing lanes get agent@1 definitions?** Not needed for the first experiment; it would
   make the lanes' authority checkable in one place.

## 10. Dissent review

Same family (Claude on Claude, this run's own review). Cross-family review is asked of Kate.

1. **What might this violate?** relay-kit's purpose is coordination records, and agent@1 edges towards
   a runtime's configuration. If the runtime needs fields this note doesn't have, a second definition
   format would grow in Infra, and the two would drift.
2. **Evidence for the concern:** the runtime handoff and this one were written in parallel; this draft
   was written before Infra's design exists.
3. **Counter-evidence:** DEC-20261223-8EY9 puts the definition in the repository and the execution in
   the runtime, and relay-kit already owns the envelopes (handoffs, ledgers, result envelopes) that the
   definition reuses. The draft leaves the run record's exact format to Infra (§7).
4. **If the concern is right:** the fix is to move the run record or the backend block, not the rest;
   neither is load-bearing for the authority and success-test parts.
5. **What should be tested or decided:** Infra reads this draft and lists any field its runtime needs
   that is missing, before either is registered. The owner answers Q1 and Q2 before any definition is
   run.

Weakest assumption: that plain-string authority lists are enough. If the runtime needs to enforce them
mechanically, they will need a structure, and that is a version change.
