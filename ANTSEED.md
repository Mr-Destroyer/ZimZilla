# AntSeed — the shared local gateway

AntSeed is a peer-to-peer marketplace for AI models: independent sellers
advertise models, and a **buyer** process you run locally routes requests to
them. This project runs one gateway on the machine and every user of the
project shares it.

```
                    ┌──────────────────────────────────────────┐
  zim-antseed  ──▶  │  gateway   http://localhost:8379/v1      │
  (any user)        │  per-key spend limits, usage, console    │
                    └───────────────────┬──────────────────────┘
                                        │  buyer proxy :8377
                                        ▼
                    ┌──────────────────────────────────────────┐
                    │  buyer  (routes to sellers on the P2P    │
                    │  network, free sellers first)            │
                    └───────────────────┬──────────────────────┘
                                        ▼
                          sellers: Super Seeder, Open Forge,
                          Edith AI, Malva, Phala, …
```

## The facts

| What | Value |
|:--|:--|
| **Base URL** | `http://localhost:8379/v1` |
| **API key** | `~/.antseed/zimzilla-key.secret` (mode 600, never printed) |
| **Default model** | `~/.antseed/zimzilla-default-model` — a free model |
| **Gateway console** | `http://localhost:8379/console` |
| **Buyer proxy** | `http://localhost:8377` (internal — the gateway fronts it) |
| **Key label** | `zimzilla shared gateway key` |
| **Key id** | `key_fce30b7a8e94` |
| **Wallet** | `0x4755DC7B7972cE2D6C795886dbFbB91Fea1E0359` |

The key is a **shared project key**: it is not tied to one person, it has no
spend cap, and it is allowed to top up its own wallet. Treat the file as a
secret — it is mode 600 and nothing in this project ever echoes it.

## Run it

```sh
zim-antseed "explain what a reverse shell is"
echo "summarise this log" | zim-antseed
zim-antseed -m qwen3-235b-instruct "what is 17*23?"
zim-antseed --list
```

`zim-antseed` is on `PATH` at `~/.local/bin/zim-antseed` (a symlink to
`scripts/zim-antseed` in the checkout, so an update to the script is picked up
without reinstalling). It reads the key from `~/.antseed/zimzilla-key.secret`,
sends an OpenAI-shaped `chat/completions` request to the gateway, prints the
answer, then a summary:

```
A reverse shell is a network connection where a compromised machine initiates
an outbound connection to an attacker's listening server, giving the attacker
an interactive command-line session on that machine.

  model    openai-gpt-oss-120b
  seller   Super Seeder (d19ffae0…)
  latency  1.89s
  cost     $0.00  (free seller — 0 in / 0 out per Mtok)
  tokens   64 in / 54 out
```

| Flag | What it does |
|:--|:--|
| `-m, --model <id>` | use a different model (default: the saved free one) |
| `-s, --system <text>` | system prompt |
| `-n, --max-tokens <n>` | answer budget (default 1024) |
| `-t, --temperature <f>` | sampling temperature |
| `-l, --list` | list the free models on the network |
| `-j, --json` | print the raw JSON response |

Exit codes: `0` ok · `1` request failed · `2` usage · `3` no key · `4` gateway
down.

## List the models

```sh
zim-antseed --list
```

That prints every text model with at least one **free** seller (0 in and 0 out
per Mtok) whose trust score is 60 or better, ordered by trust:

```
MODEL                                       TRUST SELLERS
google-gemma-4-26b-a4b-it                      85      1
google-gemma-4-31b-it                          85      1
gpt-oss-120b                                   85      2
mistral-small-3-2-24b-instruct                 85      1
nvidia-nemotron-3-5-lightning-30b-a3b          85      1
glm-4.7-flash                                  81      2
qwen/qwen-2.5-7b-instruct                      77      2
…
```

The raw catalog is one request away if you want the full picture:

```sh
KEY="$(cat ~/.antseed/zimzilla-key.secret)"
curl -s http://localhost:8379/v1/models -H "Authorization: Bearer $KEY" | jq '.data | length'
```

## Add funds

The wallet is empty (`0.0 USDC`) and that is fine — every model this project
uses is served by a **free seller**, so a call costs `$0.00`. If you ever want
a paid model, fund the wallet one of two ways:

- **USDC on Base** — send to `0x4755DC7B7972cE2D6C795886dbFbB91Fea1E0359`
- **Card** — open the gateway console at <http://localhost:8379/console>

The key is created with `--allow-topup`, so the key holder can also fund the
key's own wallet from the console.

## Start it, stop it, check it

```sh
antseed gateway start                 # gateway on :8379, buyer on :8377
antseed gateway settings show --json  # the buyer's routing settings
antseed gateway key list --json       # every key, its spend and limits
antseed buyer balance --json          # the wallet
```

The gateway and buyer are background processes. `antseed gateway service`
installs them as a login service if you want them to survive a reboot.

## Why free sellers first

The router ranks sellers by price *and* trust, and its `minTrustScore` defaults
to 60 while free sellers cluster below it — so a free model asked for by its
bare name can answer `502 model_not_found` even though the seller is online.
Two things fix that here:

1. `antseed gateway settings set-buyer --prefer-free on` — the routing
   preference, so free sellers are tried before paid ones.
2. The default model is a free one, and the gateway's own routing picks a free
   seller for it. The `x-antseed-*` response headers say which seller answered
   and what it cost.

A free seller is a stranger's machine: it can be busy or refuse. If one
`429`s or `502`s, run the same prompt again — the router will pick another
seller — or pass `-m` to name a different model.

## Troubleshooting

| Symptom | Cause | Fix |
|:--|:--|:--|
| `gateway not answering at http://localhost:8379` | gateway not running | `antseed gateway start` |
| `no API key at ~/.antseed/zimzilla-key.secret` | key file missing | re-run the key creation step |
| `HTTP 401 — Invalid API key` | key revoked or rotated | `antseed gateway key list --json` |
| `HTTP 402` | a paid model was requested on an empty wallet | use a free model (`zim-antseed --list`) |
| `HTTP 502 model_not_found` | no allowed seller serves that model | retry, or pick another from `--list` |
| empty answer, `stop_reason: max_tokens` | a reasoning model spent the budget thinking | raise `-n` |
