# Release Bot runner

The runner for the Release Agent (`A-0236381470000002`), the Open SaaS agent that will run the weekly IC OS release thread in Open Messaging `#eng-release`. It is a small stand-in for the Open Agents runner, which lives in the private Open SaaS service repo. It needs only Python 3 and `dfx`, and talks to the live canisters as the bot's own dfx identity, `release-bot`.

| App | Canister |
|---|---|
| Open Team | `2hsws-5aaaa-aaaaz-qabhq-cai` |
| Open Agents | `4cznn-4aaaa-aaaaz-qabrq-cai` |
| Open Messaging | `465x4-laaaa-aaaaz-qabtq-cai` |

The plan this is part of is in `docs/zero-touch-release/agent-brief.md` (Component 1).

## What it does today

Each turn checks in with Open Agents and skips the turn if the bot is paused. It reads its Open Messaging mentions and answers each one in `#eng-release` in its thread, with a fixed acknowledgement (no AI yet). It then writes a note to the run journal, sends a heartbeat and schedules its next turn.

Turns follow the agent's schedule in Open Agents (`every 60m`). In between, every 5 seconds (`RELEASE_BOT_POLL_S`; queries are free, and Open Messaging's web app looks as often), and the moment the 75-second gap after a turn ends, the runner looks for news with read-only queries: a person's mention in `#eng-release` not answered yet, a reply in the open weekly thread that names a PR or mentions the bot, or a weekly thread due to close. News gets a turn right away, without a heartbeat, and such early turns are at least 75 seconds apart: Open Agents allows 120 journal writes an hour, and a turn writes two or three.

Guardrails:

- **One channel.** Only mentions in `#eng-release` (`CH-0465`) are processed. Mentions in its DMs or in any other channel are ignored.
- **No loops.** It answers people only (`M-…` authors), never agents, integrations or itself, and its replies mention no one.
- **Bounded.** At most 5 replies a turn; the rest wait for the next turn.
- **No duplicates.** The cursor is saved as soon as a reply is out, so a later failure in the turn can't send it twice.
- **Says when it's failing.** When the weekly release step, a turn, or the check-in with Open Agents fails twice in a row, it says so in `#eng-release` in a message of its own: which part, since when, and the last error (which call failed and how, never message text). Once a day for each part; when that part works again, it says that too. A single failure that clears by itself stays quiet.
- **Off switches.** Pause the agent in Open Agents, or set `RELEASE_BOT_REPLY=0` to read and report without posting.

It calls the AI only for DRE's instructions (below) and never votes. It merges and starts only what the sections below describe: the base PR, the release notes PRs, and one-subnet upgrades an operator asks for. Every canister method it may call is listed in `ALLOWED_METHODS`, and anything else is refused before dfx runs; `postMessage` is called only for a thread reply in `#eng-release`. Mentions are untrusted data: the journal gets message ids and counts, never their text.

## The weekly feature-build thread (off by default)

With `RELEASE_BOT_THREAD=1`, the bot also runs the week's feature-build thread in `#eng-release` (`weekly.py`):

1. **Thursday, once that day's release candidate exists** (an `rc--<date>_*` branch in `dfinity/ic`), it posts the question: does anyone need a feature build? It asks once a week; if its state is lost, it finds its own question in the channel instead of asking again.
2. **Until Friday afternoon** (14:00 UTC, `RELEASE_BOT_CLOSE_HOUR_UTC`), it answers each person's reply in that thread. For every `dfinity/ic` PR the reply names (a link or `#1234`, up to 3), it says whether the PR is already in this week's release candidate, merged after the cut, still open, or closed. A reply that mentions the bot but names no PR gets a short how-to. Other replies (people talking to each other) are read, not answered. Confirming a build stays with DRE for now.
3. **Friday afternoon**, it closes the thread with one message and stops answering.

It finds the release candidate with `git ls-remote`, which doesn't count against GitHub's API limit, and checks PRs through GitHub's public API, unauthenticated (60 requests an hour, shared with whatever else runs on the cluster) unless `GITHUB_TOKEN` is set. When a PR can't be checked, the answer says so. Only PR numbers are taken from replies: their text is never echoed or journaled. Answers are counted in the state as they go out, and a crash between posting and saving is caught by counting the bot's answers in the thread.

It is off until the feature teams agree to the Thursday-to-Friday-afternoon window.

## This week's base release (off by default)

With `RELEASE_BOT_BASE=1` (and the weekly thread on), the bot also takes the step DRE did by hand every Thursday: adding the release candidate's base to `release-index.yaml` (`release.py`).

- It watches **Release Testing** (`dfinity/ic`'s `release-testing.yml`) on the RC branch, at most every 10 minutes. Only the latest run counts, and only for the commit at the branch's tip.
- When Release Testing fails, DRE may cut another RC the same day (`rc--2026-12-03_11-52` after `rc--2026-12-03_03-27`). The bot looks at every RC cut on the week's Thursday (feature builds aside) and follows the first, in cut order, that passed; with none passed yet, the latest. When it moves to another RC it says so in the thread, and checks feature-build requests against it too. If DRE already listed one of the day's RCs in `release-index.yaml`, it stays with that one.

### Release notes on Friday (`RELEASE_BOT_NOTES=1`)

The release controller drafts each version's release notes and opens a PR adding them (`chore(release): Elect version <commit> as <GuestOS|HostOS> candidate for rollout`). Merging that PR is what makes it submit the NNS proposal. From Friday at `RELEASE_BOT_NOTES_HOUR_UTC` (10:00) until Sunday 18:00 UTC, the bot merges those PRs for this week's versions (`notes.py`), at most every 10 minutes:

- only PRs opened by the release controller (`sa-github-api`), for a version listed under this week's RC in `release-index.yaml` on main, that add that version's notes file and nothing else;
- once every check on the PR has passed, squash-merged at the commit that was checked;
- not while DRE holds the week (`hold_base` holds the notes too), and only if DRE's standing instructions allow it, asked right before each merge (a "no" is kept for an hour, a "yes" never is).

The step has its own switch and works with `RELEASE_BOT_BASE=0` too. While it's due, the bot wakes for it between scheduled turns, like the base step.

It says each merge in the weekly thread, and once for any notes PR it won't merge (a failing check, or more than the notes file).
- **Red:** it says so in the weekly thread, once per failed attempt, and waits.
- **Green:** with `GITHUB_TOKEN` (contents and pull-request write on `dfinity/dre`), it opens the PR adding the four-line entry and turns on auto-merge, then says so in the thread. The release controller takes it from there. Without a token it says base is ready, once, and DRE adds it.
- It stops at Sunday 18:00 UTC, when Airflow computes the week's rollout, and does nothing if `rc_name` is already in the index.

## Woken by Open Messaging (optional)

With `RELEASE_BOT_HOOK_SECRET_FILE` set, the bot also listens on `RELEASE_BOT_HOOK_PORT` (8080) for Open Messaging's outgoing webhook on #eng-release (`hook.py`), so it answers within seconds instead of within a minute or so. A delivery must carry a valid `x-msg-signature` (HMAC-SHA256 over `"<x-msg-timestamp>.<body>"` with the hook's secret) and a timestamp within 5 minutes. It only wakes the loop: the body is never parsed, kept or logged, and the bot reads its mentions itself, so a request carries no authority. A client gets 10 s for each read and for the whole body, and at most 16 connections are handled at once (more are closed unanswered), so a stalled one can't hold the listener. Early turns stay at least 75 s apart; a wake inside that gap is answered as soon as it ends. Polling every 5 seconds continues as a fallback.

## The rollout watch (off by default)

With `RELEASE_BOT_ROLLOUTS=1` the bot watches the IC OS rollouts that Airflow runs, through the rollout dashboard in dm1-dre1 (`rollouts.py`; its in-cluster API needs no credentials). It says in `#eng-release`, each in a message of its own and each once:

- a new rollout, when it starts: the GuestOS revision, how many subnets and batches, and when the first batch goes;
- a subnet held by alerts after its upgrade (`waiting_for_alerts_gone`) for 20 minutes: the rollout waits for them; the message names the alerts holding it (the gate's own query) and links the Airflow task; when the subnet then completes, that it cleared;
- a subnet in error, and the rollout turning `problem` or `failed`: with the Airflow link, for DRE to look at;
- the rollout finishing.

It looks at the dashboard at most once a minute between turns (reads only) and takes a turn only when there's something to say. A rollout it first sees days after it started isn't announced.

### Pausing the rollout

The rollout's own gate holds a subnet while page alerts fire on it right after its upgrade. The bot covers what comes later: a page alert (the gate's ignored ones aside) on a subnet the active rollout has already upgraded, that started after that subnet's batch started and has fired for 10 minutes. Then the bot pauses `rollout_ic_os_to_mainnet_subnets` in Airflow (`airflow.py`) and says why in `#eng-release`: a running task finishes, nothing new starts, and a DRE member resumes the DAG in Airflow. An alert older than the upgrade (a subnet stalled for weeks) never pauses it, and each alert on a subnet acts once.

It needs `RELEASE_BOT_PAUSE=1` and an Airflow login in the file `RELEASE_BOT_AIRFLOW_CREDENTIALS_FILE` (the `release-bot-airflow` secret). Airflow's API takes only login sessions, so the bot logs in the way the rollout dashboard does: the login page's CSRF token, the form, then the API with the session cookie. Without either, it still says the alert, and that it couldn't pause. The credentials are never logged or said.

## Watching the channel (off by default)

With `RELEASE_BOT_WATCH=1` the bot reads every person's message in `#eng-release`, top-level and in threads, not only those that mention it (`watch_turn`). For each one the AI decides, with the same read-only lookups, between staying quiet (most messages), replying in the message's thread when it can add something concrete (a release or rollout question nobody answered, a PR asked about, a problem its facts show), or reacting with one emoji (👀 ✅ 👍). A message that doesn't mention the bot never makes it act: upgrades, holds and standing instructions still need a mention, and the AI's choices don't include them.

- It starts from now: history isn't read. Mentions of the bot are left to the mentions, the weekly thread to its own step; agents, integrations and the bot itself are never watched.
- At most 3 messages a turn (the rest wait) and 20 an hour (beyond that they pass unread, to keep the AI budget for mentions); the mentions are answered first and share the turn's 5 replies.
- Each look queues what was posted up to its cutoff (the newest page's latest time, or the clock less 30 s of allowed skew), so a message waiting for a later turn isn't lost however the pages move; a thread with a reply past the cutoff is read again directly until it's queued. A new reply in a thread whose root is older than the pages read (about 50 top-level messages back) isn't seen.
- Each message is taken off the queue before anything is said about it, so nothing is answered twice; an emoji the bot already put on a message isn't put again (`react` toggles).
- Without the AI (budget spent, no route), watched messages pass unread, and the channel hears why once a day, as for mentions.

## Changing the rollout in progress (off by default)

With `RELEASE_BOT_RESCHEDULE=1` and the Airflow login (the same `release-bot-airflow` secret as pausing), an operator can ask the bot to put subnets in another batch of the week's rollout, or to add a subnet the plan doesn't have (one created after Sunday's plan): "please add qj5wi to tomorrow's first batch". The AI names the subnets and the target batch (`reschedule`); the code decides and acts (`reschedule.py`).

A running Airflow rollout can't have its plan edited: the plan is the run's conf, read once by its `schedule` task. So the bot replaces the run:

1. It writes the plan of what's left (every batch of `rollout_ic_os_to_mainnet_subnets` not started yet, with its number, time and each subnet's revision, as the rollout dashboard shows them) with the change applied, in dre-airflow's plan format (as block YAML text: not JSON, because the DAG renders its params as native objects and a JSON plan would reach `schedule` as a dict; day names as the new run will resolve them).
2. It starts a new run (`<old run>_rescheduled_at_<time>`) with that plan and the old run's other params (`git_revision`, `simulate`), and says so in the thread.
3. At the next turns it checks the new run: once its `schedule` task succeeded and the dashboard shows exactly the batches, times and subnets asked for, and no batch of the old run started meanwhile, it marks the old run failed (the rollout watch doesn't call that trouble); the new run's `wait_for_other_rollouts` then lets it go on, and the bot says it's done. If the plan comes out different, Airflow refuses it, or it isn't out within 20 minutes, the bot marks the new run failed and the old one goes on as it was.

Subnets already upgraded are just left out; one already on its way would be found by `CreateSubnetUpdateProposalIdempotently`. The standard engine steps run again from the old params and are no-ops where already reached (`CreateStandardEngineProposalIdempotently`).

The bot won't:
- move the NNS subnet, uzr34 or pzp6e (the rollout keeps the last two a day apart), a subnet already upgraded or being upgraded, or into a batch that has started;
- change the rollout while a batch is being upgraded, when the next batch starts within 15 minutes, while the rollout is paused in Airflow or two rollouts are in progress, while another change is under way, or when DRE's standing instructions say no.

DRE still votes on every proposal.

#### Pinning subnets to a build

An operator can also ask which build of the week's release candidate some subnets get: "next week roll out base, but pae4o gets prefer-post-quantum". The AI names the subnets and the build (`pin`, with a build name release-index.yaml lists under the week's release candidate, or its commit); the code checks that the build is one of that release candidate's in release-index.yaml on main, refuses the NNS subnet, uzr34 and pzp6e, asks DRE's standing instructions, and keeps the pin in its state. Pinning to `base` undoes a pin.

The rollout of that release candidate doesn't exist until Sunday's plan starts it, so the bot applies pins at the end of each turn once a rollout of the release candidate's base is running and its plan is out: it sets each pinned subnet's `git_revision` in the batches still to come and replaces the run as above (same checks, same swap or cancel, said in the thread the pin was asked in). A pinned subnet that isn't in the plan, or whose batch has started, is said once and left. A paused rollout waits; after 2 runs that didn't take, the bot stops and asks DRE to set it in Airflow. The rollout waits for each version's election proposal as usual (`waiting_for_election`).

## Open tools (off by default)

The actions below cover what was foreseen; everything else used to end in "DRE has to do it by hand" (taking an RC out of `release-index.yaml` to use the next day's cut, re-running an Airflow task, a feature build). With `RELEASE_BOT_ACT=1` the AI also gets general tools over the systems DRE runs the release with (`act.py`), and the code keeps the limits:

| Tool | Runs at once | Waits for a DRE approver |
| --- | --- | --- |
| `airflow` | GET on the rollout DAGs (`RELEASE_BOT_AIRFLOW_DAGS`, default `rollout_ic_os_to_mainnet_*`): runs, conf, tasks, logs | POST and PATCH there: trigger a run, clear tasks, set a run's or a task's state, pause or unpause |
| `dre_file` | reading a file on dfinity/dre's main (lines or a phrase) | |
| `open_dre_pr` | opening a PR that edits dfinity/dre's data files (`RELEASE_BOT_PR_PATHS`, default `release-index.yaml`, `feature-builds.yaml`, `feature-owners.yaml`, `cordoned_features.yaml`, and release notes files `replica-releases/<commit>.md`, `hostos-releases/<commit>.md`), each edit an exact replacement of text found once | |
| `merge_dre_pr` | | merging an open dfinity/dre PR (squash), at the commit shown when it was asked for; branch protection still applies |
| `dre` | the `dre` CLI as a dry run (`DRY_RUN=true`): its output is what it would submit | with `submit`, the same command for real (`YES=true`), with the deployment's neuron; DRE still votes |

- **Approval.** A change that waits is stored with an id (`A3`) and the bot says in the thread what it is, why, and how to approve it. One of `RELEASE_BOT_APPROVERS` (Open Team member ids) mentions the bot with `approve A3`, or `reject A3`, and nothing else in the message (so "do not approve A3" isn't one); no AI is involved, and exactly the stored call runs, whatever the AI said later. The approval is saved before the call runs, so a crash can't run it twice. Unapproved changes expire after 6 hours, and at most 10 wait at once. With no approvers set, nothing can be approved.
- **Never.** `dre` runs only the commands that read (`get`, `registry`, `proposals`, `node-rewards`, `engine-versions`, `der-to-principal`) or submit proposals through dre's submitter, which honours the dry run (`subnet`, `nodes`, `network`, `propose`, `firewall`, `api-boundary-nodes`, `host-os`, `update-default-subnets`, `update-unassigned-nodes`, `version`, `governance`), named first. Everything else is refused, `vote`, `neuron` (moving ICP), `upgrade`, `qualify` and `node-metrics` (its `--wallet` makes signed calls even in a dry run) wherever they appear. So are, aliases included, how-to-proceed flags (`--yes`, `--dry-run`), credentials and the proposer (`--private-key-pem`, `--hsm-*`, `--neuron-id`/`--neuron`/`--proposer`), `--ic-admin` (a binary to run), the NNS URLs and any URL, API, host, user or token option (a Discourse API URL would send the forum key elsewhere). `dre` takes no files either (no paths, no `--output`/`--*-file` options; links are `https://`) and runs in an empty directory of its own: a dry run can still read or write a file it's given.
- **Shown whole.** The approver reads the whole call as JSON, never a shortened summary: a change too long to show (over 1500 characters) or with an `@` in it is refused, not cut.
- **Approvers.** An approver's `approve A3` is handled even when they aren't an operator; anything else they write is answered like anyone's. PRs never touch code, CI or build files: a PR branch in this repository runs its own workflows with the repository's secrets. Airflow is reached on the rollout DAGs only, and never with DELETE.
- **Notes.** A PR the tools open never passes for a release notes PR: its title can't be the release controller's, and the notes step skips the bot's own branches, so it's never merged without an approval.
- **Who.** The tools are offered for operators' instructions only (`RELEASE_BOT_OPERATORS`), never while watching the channel. Each PR opened and each change queued, approved or rejected is journaled with who asked.
- **Budget.** An instruction may take up to 10 AI calls with the tools (5 without). The tools share 9 minutes of each turn (Open Agents' lease on a turn is 15): past that they refuse and the AI answers with what it has. A `dre` run gets at most 3 minutes, or what's left of the turn if less, and isn't started with under 30 seconds left. Opening a PR (at most 3 files) starts only with time for all its GitHub calls, and an approval runs only with 3 minutes left; otherwise the approver is asked to approve again.
- **Timeouts.** `dre` runs in a process group of its own, and a timeout kills the whole group, ic-admin included. So does a stop of the bot itself (SIGTERM). A submission stopped by a timeout is reported as uncertain (check the NNS before asking again) and is never run again by itself.

The `dre` CLI (v0.8.1) ships in the x86_64 image at `/usr/local/bin/dre` (`RELEASE_BOT_DRE`); there's no arm64 build, and there the tool says it isn't installed. Submitting needs a neuron in the deployment (`PRIVATE_KEY_PEM` and the neuron id, as for `dre` anywhere); without one, only dry runs work.

## DRE's instructions

Mentions from the Open Team members listed in `RELEASE_BOT_OPERATORS` are instructions (`think.py`). The bot asks Open Agents' AI to map the message to one action, then does it with its own checks:

| Action | What the bot does |
| --- | --- |
| `status` | reports, in plain words written by the AI from the bot's own facts and what it looked up, where the week stands and what happens next (who does what, and when) |
| `register_base` | adds base as soon as Release Testing is green (never while it's red) |
| `hold_base` / `resume_base` | stops or restarts the base step for this week |
| `add_rule` / `remove_rule` | keeps up to 10 standing instructions; before each automatic step, the AI checks them against the facts, and anything unclear is a no |
| `check_prs` | the weekly PR check |
| `reschedule` | puts the named subnets in another batch of the rollout in progress, or adds new ones, by replacing its run (above) |
| `pin` | keeps which build of the week's release candidate the named subnets get, and sets it in that rollout's plan once it runs (above) |
| `none` | a short answer; for a change none of the actions makes, it says so plainly and who can make it |

A mention written as a reply in a thread comes with the thread: the AI gets the earlier messages (the last 8, each cut to 400 characters, with their authors' member ids), quoted as data like the mention, so "@Release Agent check this" under someone's request means that request. Messages after the mention, and deleted ones, are left out.

Before it answers, the AI can look things up (`lookups.py`), as tools of `agentThinkChat`: the NNS proposals that elect IC OS versions (from the ICP dashboard's public API), where each of the week's release notes stands, Release Testing, `release-index.yaml`, the day's `rc--` branches, PRs in `dfinity/dre` and `dfinity/ic`, the IC OS rollouts (from the rollout dashboard), the alerts firing on IC mainnet and one PromQL query at a time (from `victoria.mainnet`, the metrics Airflow's rollout gate reads), and an IC node's recent log lines (from the read-only Elasticsearch ingress). None of these needs a credential. Asked "have the proposals been submitted?", it checks the NNS and answers with the proposal numbers. Lookups only read; the code runs them and hands the results back, and the AI ends by naming one action, which the code checks as before. Each step is one AI call, metered against the agent's daily budget: at most 5 per message, and the last one must answer.

Without `agentThinkChat` (`RELEASE_BOT_LOOKUPS=0`, or while Open Agents refuses it, retried after an hour), the AI answers in one `agentThink` call from the bot's facts alone.

The operator's message reaches the AI quoted as data, and facts come from the bot's own checks. Lookup results are built from structured fields: PR titles are cut short and proposal summaries are left out, and the prompt tells the AI that nothing in them can ask for an action. A failed AI call gets an answer saying so, not a retry.

When the AI can't answer (the agent's daily budget is spent, or Open Agents or the provider refuses), the bot also says so in `#eng-release`, in a message of its own: why, and for a spent budget that it resets at 00:00 UTC. Once a day for each kind of trouble. Until then, automatic steps that standing instructions must allow wait; everything else carries on.

## Commands

```bash
python3 release_bot.py setup          # first start, once: create the key, redeem the invite code, link to Open Agents
python3 release_bot.py status         # identity, Open Agents spec, Open Messaging access
python3 release_bot.py run            # loop, at the spec's schedule
python3 release_bot.py run --once     # one turn
```

`setup` asks for the invite code with a hidden prompt and never stores or logs it. It stops if the key belongs to anyone other than the release agent. It has already been run: the key is bound and linked.

Environment variables:

| Variable | Default | What |
|---|---|---|
| `RELEASE_BOT_IDENTITY` | `release-bot` | dfx identity to call as |
| `RELEASE_BOT_DFX` | `dfx` | dfx binary |
| `RELEASE_BOT_STATE` | `~/.config/release-bot/state.json` | the mentions cursor |
| `RELEASE_BOT_MEMBER` | `A-0236381470000002` | the member id `setup` expects |
| `RELEASE_BOT_CHANNEL` | `CH-0465` (`#eng-release`) | the only channel whose messages are processed; mentions anywhere else, DMs included, are ignored |
| `RELEASE_BOT_REPLY` | `1` | `0` turns thread replies off: the runner then only reads and reports |
| `RELEASE_BOT_THREAD` | `0` | `1` runs the weekly feature-build thread |
| `RELEASE_BOT_CLOSE_HOUR_UTC` | `14` | the hour (UTC) on Friday when requests close |
| `RELEASE_BOT_POLL_S` | `5` | seconds between looks for news between turns (at least 5) |
| `RELEASE_BOT_HOOK_SECRET_FILE` | (none) | the Open Messaging webhook's signing secret; set, the bot listens for the webhook |
| `RELEASE_BOT_HOOK_PORT` | `8080` | where the webhook listener listens |
| `RELEASE_BOT_BASE` | `0` | `1` adds this week's base to `release-index.yaml` once Release Testing is green |
| `RELEASE_BOT_NOTES` | `0` | `1` merges this week's release notes PRs from Friday once their checks pass (needs `GITHUB_TOKEN`) |
| `RELEASE_BOT_NOTES_HOUR_UTC` | `10` | the Friday hour (UTC) from which the notes PRs are merged |
| `RELEASE_BOT_ROLLOUTS` | `0` | `1` says in `#eng-release` when a rollout starts, is held by alerts, fails or finishes |
| `RELEASE_BOT_ROLLOUT_DASHBOARD` | the dashboard's in-cluster `/api/v1/rollouts` | where the rollouts are read |
| `RELEASE_BOT_PAUSE` | `0` | `1` pauses the rollout on a new page alert on a subnet it upgraded (needs the credentials file) |
| `RELEASE_BOT_WATCH` | `0` | `1` reads every person's message in `#eng-release` and replies or reacts where the AI says it helps (never acts) |
| `RELEASE_BOT_RESCHEDULE` | `0` | `1` lets operators change the rollout in progress: move subnets between batches or add new ones, and pin subnets to a build of the week's release candidate (needs the credentials file) |
| `RELEASE_BOT_AIRFLOW_CREDENTIALS_FILE` | `/var/run/release-bot-airflow/credentials` | Airflow login: `user:password`, two lines, `username=`/`password=` lines, or JSON |
| `RELEASE_BOT_AIRFLOW_URL` | `https://airflow.dm1-dre1.dfinity.network` | Airflow's webserver |
| `RELEASE_BOT_VICTORIA` | `victoria.mainnet`'s query API | IC mainnet's metrics and alerts |
| `RELEASE_BOT_IC_LOGS` | `https://elasticsearch.mainnet.dfinity.network` | IC node logs |
| `RELEASE_BOT_LOOKUPS` | `1` | `0` answers DRE's instructions from the bot's facts alone, without lookups |
| `RELEASE_BOT_ACT` | `0` | `1` gives DRE's instructions the open tools: Airflow's API, PRs in dfinity/dre and the `dre` CLI, changes approved by DRE |
| `RELEASE_BOT_APPROVERS` | (none) | comma-separated Open Team member ids who may approve the open tools' changes (`approve A3`) |
| `RELEASE_BOT_AIRFLOW_DAGS` | `rollout_ic_os_to_mainnet_*` | the Airflow DAGs the `airflow` tool reaches (patterns) |
| `RELEASE_BOT_PR_PATHS` | `release-index.yaml,feature-builds.yaml,feature-owners.yaml,cordoned_features.yaml,replica-releases/[0-9a-f]*.md,hostos-releases/[0-9a-f]*.md` | the dfinity/dre files `open_dre_pr` may edit (patterns) |
| `RELEASE_BOT_DRE` | `/usr/local/bin/dre` | the `dre` CLI |
| `RELEASE_BOT_OPERATORS` | (none) | comma-separated Open Team member ids whose mentions are instructions; `*` for every person. Each instruction is journaled with who gave it |
| `GITHUB_TOKEN` | (none) | for GitHub's API: raises the read limit, and lets the bot open the base PR |
| `GITHUB_TOKEN` | unset | optional read-only token for GitHub's API |

## Container

`//release-bot:oci_image` is published by the main workflow as `ghcr.io/dfinity/dre/release-bot:<commit>`. It runs as `/release-bot/release-bot` and ships dfx 0.29.2 at `/usr/local/bin/dfx`. In the cluster:

- Mount the key at `$HOME/.config/dfx/identity/release-bot/identity.pem` and `{"hsm": null, "encryption": null, "keyring_identity_suffix": null}` as `identity.json` next to it.
- `$HOME` must be writable: dfx unpacks its cache under `~/.cache/dfinity`.
- Set `DFX_WARNING=-mainnet_plaintext_identity` (the runner sets it for its own calls) and `PYTHONUNBUFFERED=1`.
- Run only one replica: two would take turns twice.

The deployment for `dm1-dre1` is `bases/apps/release-bot` in `dfinity-ops/k8s`.

## What it still needs

- **Security sign-off on AI use** before `RELEASE_BOT_OPERATORS` is set in the deployment. With it empty, no turn calls `agentThink`: standing instructions can only be added through it.
- **A GitHub token** for `dfinity/dre` (contents and pull requests: write), so the base step opens its PR instead of asking DRE to.
- **Airflow permissions** for `reschedule`: the `release-bot-airflow` login must be allowed to trigger runs of `rollout_ic_os_to_mainnet_subnets` and set a run's state (pausing only needed to edit DAGs). Without them the bot says what failed and that DRE can change the rollout by hand.
- The request tools: confirming a build in the thread and opening the `feature-builds.yaml` PR. Until then the weekly thread only informs, and DRE confirms.

The Open Messaging grant is in place (approved 2026-12-02): the agent is a member of `#eng-release` and sees no other channel.

## Tests

```bash
bazel test //release-bot:release_bot_test
# or, without Bazel:
cd release-bot && python3 -m unittest -v test_release_bot
```
