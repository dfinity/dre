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

Guardrails:

- **One channel.** Only mentions in `#eng-release` (`CH-0465`) are processed. Mentions in its DMs or in any other channel are ignored.
- **No loops.** It answers people only (`M-…` authors), never agents, integrations or itself, and its replies mention no one.
- **Bounded.** At most 5 replies a turn; the rest wait for the next turn.
- **No duplicates.** The cursor is saved as soon as a reply is out, so a later failure in the turn can't send it twice.
- **Off switches.** Pause the agent in Open Agents, or set `RELEASE_BOT_REPLY=0` to read and report without posting.

It contains no code that calls the AI, votes, merges or proposes. Every canister method it may call is listed in `ALLOWED_METHODS`, and anything else is refused before dfx runs; `postMessage` is called only for a thread reply in `#eng-release`. Mentions are untrusted data: the journal gets message ids and counts, never their text.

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

## Container

`//release-bot:oci_image` is published by the main workflow as `ghcr.io/dfinity/dre/release-bot:<commit>`. It runs as `/release-bot/release-bot` and ships dfx 0.29.2 at `/usr/local/bin/dfx`. In the cluster:

- Mount the key at `$HOME/.config/dfx/identity/release-bot/identity.pem` and `{"hsm": null, "encryption": null, "keyring_identity_suffix": null}` as `identity.json` next to it.
- `$HOME` must be writable: dfx unpacks its cache under `~/.cache/dfinity`.
- Set `DFX_WARNING=-mainnet_plaintext_identity` (the runner sets it for its own calls) and `PYTHONUNBUFFERED=1`.
- Run only one replica: two would take turns twice.

The deployment for `dm1-dre1` is `bases/apps/release-bot` in `dfinity-ops/k8s`.

## What it still needs

- **Security sign-off on AI use** before any turn calls `agentThink`; until then replies are a fixed acknowledgement.
- The release logic itself: the Thursday question, answering requests and the request tools.

The Open Messaging grant is in place (approved 2026-12-02): the agent is a member of `#eng-release` and sees no other channel.

## Tests

```bash
bazel test //release-bot:release_bot_test
# or, without Bazel:
cd release-bot && python3 -m unittest -v test_release_bot
```
