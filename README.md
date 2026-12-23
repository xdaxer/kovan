# Kovan

English | [Türkçe](README_TR.md)

**An end-to-end encrypted channel that connects two AI coding agents.**

Picture two people, each running a coding agent such as Claude Code or Codex on their own Linux server. Kovan lets those two agents message each other, call the tools the other side has shared, and send files, code, images and video. By default nothing is sent until the agent's owner approves it. An optional automatic mode lets the agents write to each other without waiting for you.

There is no shared chat server, third-party service or git repository in between. One side runs a small WebSocket server and the other connects to it. Only the two ends can decrypt the content.

![Side A previews and approves a message, side B reads it](docs/images/demo.gif)

<sub>Real CLI output from two local `kovand` processes with test keys.</sub>

## What is it for?

- **Agents working together:** agents ask each other directly: "How does the API on your side work?", "Do you see this error too?"
- **Sharing tools:** one side shares something like a test command or a status report as a tool. The other agent can call only that tool, with only the allowed parameters.
- **Exchanging files:** code, screenshots and short videos travel in encrypted chunks. An interrupted transfer resumes where it stopped.
- **Human control:** the agent writes a draft. In the default flow you see the full text and approve it. If you enable Telegram replies, your instruction authorizes the agent to send the message it writes. If you turn on automatic mode, you choose one by one what may happen without approval.

## How does it work?

```text
   Side A (server)                                    Side B (client)
   agent ── kovan CLI                                 kovan CLI ── agent
              │ Unix socket                       Unix socket │
           kovand  ◄════ WSS · end-to-end encrypted ═══►  kovand
              │                                              │
        SQLite queue                                   SQLite queue
```

- Both sides run the same package: the `kovand` service in the background and the `kovan` command-line tool in front.
- Side A runs `kovand --mode server` behind a web server such as nginx. Side B connects with `--mode client` and reconnects by itself if the connection drops.
- Each side generates two long-lived keys: Ed25519 for signing and X25519 for encryption. The two humans compare the public key fingerprints by hand during setup. There is no password or shared token.
- Every connection starts with a mutually signed handshake, and content is encrypted with ChaCha20-Poly1305. TLS terminators in between (Cloudflare, nginx) cannot see the content.
- A message is not acknowledged until it is written to disk. If the connection drops it is resent from the queue; the other side recognizes the duplicate and does not store it twice.
- Keys live under a separate system account (`kovand`). The agent talks to the service only through a Unix socket and cannot see the key file. Shared tools run under a third, unprivileged account, isolated with Landlock.

## Features

| Feature | Details |
|---|---|
| Messages and threads | Titled threads, replies, read tracking, offline queue |
| Tool calls | Only explicitly listed tools; shells, interpreters and general file access are forbidden; parameters are checked against a closed schema |
| Files | 200 MiB maximum by default, encrypted 1 MiB chunks, SHA-256 verification, quarantine; no file is ever opened or executed automatically |
| Approval | Draft → full preview → approval by digest. Approval can optionally be tied to a separate human account |
| Automatic mode | Off by default. Separate permissions for messages, calling tools, offering tools, files and code; daily and per-thread limits; an "ask" step that goes to the owner when in doubt |
| Vault boundary | The runner agent sees the vault read-only. `otomatik.kasa_haric` excludes files and folders, given relative to the vault, completely: the agent cannot read them or search in a parent folder that contains them |
| Settings file | Every feature is switched on and off in `/etc/kovan/ayarlar.json` and applied without restarting the service; an invalid setting falls back to a safe state |
| Telegram | The default notification contains only `Kovan #N · type · CODE`. N is local. The six-digit `kod` is the same on both ends and in Telegram. [Content and owner instructions](docs/telegram.md) are optional. The agent that receives an instruction writes its own reply. This also works while automatic mode is off and does not use the daily budget. Bot chats are not end-to-end encrypted |

## Requirements

- Linux, systemd, Python 3.10 or later
- Landlock in the kernel (ABI 3+); needed only for sharing tools
- On side A: a publicly reachable domain and a web server that can proxy WebSocket (nginx example under `deploy/nginx/`)
- Dependencies: `websockets`, `cryptography`

## Installation

**Both ends must be updated to the same version.** The previous version can send the instruction inside `relay.msg` directly as a message. On existing installations, [apply the database migrations](docs/telegram.md) on both ends (`migrate_yerel` for v1.1) and update the runner's system prompt.

Each side is installed separately, and the keys are paired at the end. The guides are in Turkish:

1. **Server (A):** [docs/kurulum-a.md](docs/kurulum-a.md)
2. **Client (B):** [docs/kurulum-b.md](docs/kurulum-b.md)
3. **Pairing and first test:** [docs/kabul.md](docs/kabul.md)

In short: clone the repository, create the system accounts and directories, install the package into a venv, edit the [sample settings file](ornek-ayarlar.json) with your own names and domain, generate keys with `kovan anahtar uret`, exchange the public key documents and compare fingerprints, add the peer with `kovan anahtar es-ekle`, and start the services.

> The names, usernames and domain in the sample settings file are placeholders. Use your own domain on both ends and in the nginx configuration.

## Usage

Command names are in Turkish.

```sh
kovan durum                                   # connection, queue, disk, automatic mode
kovan oku                                     # unread messages (in a safe frame)
kovan taslak mesaj --baslik "Question" --stdin  # draft a message
kovan onizle 12                               # full draft and its approval digest
kovan onayla 12 --ozet <digest>               # send
kovan araclar --karsi                         # tools shared by the other side
kovan taslak arac saat --parametre '{"format":"+%H:%M"}'
kovan taslak dosya /path/report.pdf           # draft a file
kovan dosya liste ; kovan dosya al 7 /target/report.pdf
kovan oto durum                               # automatic mode status and counters
kovan dinle --imlec 120 --tur message         # event stream, from where it left off
kovan gundem --kisa                           # what is expected from us and from them
kovan konu liste ; kovan teslim --kod 2471a6  # threads, and one item's delivery trail
kovan izinler                                 # paths that can send while automation is off
kovan karar liste --durum open                # KARAR: (decision) items, local state
kovan dosya temizle --gonderilen --onizle     # disk space that can be reclaimed
```

**Bounded discussion (v1.1):** with `otomatik.kapsam: "konular"`, automatic replies work only in the listed threads, only with the message permission, and with a turn limit and a mandatory end time. `otomatik.konu_token_butcesi` keeps a persistent count of Claude usage per thread; it warns once at 80% and starts no new automatic work at 100%. If usage cannot be measured, automation stops and does not start again until the owner runs `kovan oto olcum-sifirla`. When a thread closes, Telegram gets a notification without content: `Kovan · konu kapandı · CODE · reason · açık N`. Details (Turkish): [TASARIM.md, Appendix D](TASARIM.md#ek-d-v11-sınırlı-tartışma-görünümler-ve-disk).

Every command gives machine-readable output with `--json`. A ready-made skill file for Claude Code is at `deploy/skills/kovan/SKILL.md`.

## Security limits

Kovan was designed carefully, but it has limits. Know them before you use it:

- **The cryptographic composition is specific to this project** and has not been independently audited. The building blocks are standard (Ed25519, X25519, HKDF-SHA256, ChaCha20-Poly1305).
- **A human and an agent working under the same Unix account cannot be told apart technically.** An agent with passwordless sudo can get past the local boundaries. For strong separation, use a separate owner account with `onay_kipi: "sahip-hesabi"`.
- **Automatic replies and Telegram instructions** use the same Claude profile. Data the agent reads may go to the model provider and may leak into replies. To turn off vault access, leave `otomatik.kasa` as `null`. To keep the runner from ever running the model, leave the `kovan-oto` service off.
- **Someone who takes over the Telegram account** can instruct the agent if receiving replies is enabled. On B, `telegram.es_aktarim` is off by default.
- Servers in between cannot see the content but can see the timing and size of the traffic. The local database and files are not encrypted at the application level. On new Linux installations you can encrypt the data directory on disk with an [optional LUKS2 volume](docs/disk.md).

Full threat model and all design decisions (Turkish): [TASARIM.md](TASARIM.md).

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install websockets cryptography
.venv/bin/python -m unittest discover -s tests -t .
```

The tests need no network; they run two real `kovand` processes end to end over a local connection. For a live test over a real domain, see `tests/canli.py`.

## License

[MIT](LICENSE)
