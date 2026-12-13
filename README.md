# GoIP SMS Console

A small web console for a GoIP multi-SIM SMS gateway. It runs on a computer on the same network as the
gateway, keeps every received SMS in its own database, and lets you send messages and change device
settings with a review step before anything is saved.

Built and used with a **GoIP32-X4 4G** on firmware **GST1610-X4-1.12-10**. Other GoIP models with the
same web pages may work, but only this one has been tested. This project is not affiliated with the
device's maker.

## What it does

- **Status:** every line with its SIM slot, network, operator, signal and state, refreshed every 15 seconds.
  When the device restarts, the page keeps the last known state and says how long the device has been silent.
- **Inbox that survives restarts:** the device keeps only 20 messages per line and loses them on restart.
  The console copies them into SQLite every 30 seconds, and can also receive them the moment they arrive
  through the device's own "SMS Server" push (UDP). New messages are marked on the Inbox tab and in the
  browser tab's title. You can search every stored message by sender or text, filter by line, load older
  messages, reply to a sender, or download everything as CSV.
- **Send:** one SMS or one USSD code from a chosen line, with the device's own send result. Delivery
  reports pushed by the device are kept in the raw push list.
- **Settings editor:** all 13 settings groups of the device. Nothing is sent until you review a
  before/after list. Before every save the old values are stored, the whole form is posted the way a
  browser would, and the page is read back to check that only the intended fields changed. Any saved
  copy can be restored. Passwords are masked, and fields that can cut off access are flagged.
- **Assistant (optional):** describe a change in plain words and a local model served by
  [Ollama](https://ollama.com) proposes the settings to change. It only proposes; you review and apply.
  It runs on your computer and is never given message texts or passwords.
- **Activity log:** sign-in failures, sends, saves, restores, exports and device outages.
- **Works on a phone:** below 820 px the tabs become one row you can swipe, tables become cards, and
  fields and buttons are sized for a thumb. The page can be added to the home screen and then opens
  without the browser bars (see "On a phone").

## Requirements

- Python 3.11 or newer. No other packages are needed.
- Network access from this computer to the gateway's web page.
- Optional: Ollama with a model that follows JSON output, for the assistant.

## Quick start

```sh
git clone https://github.com/PhenixStar/goip-sms-console.git
cd goip-sms-console
python3 -m goip_console init-config http://192.0.2.10     # your gateway's address
python3 -m goip_console
```

`init-config` writes `~/.config/goip-sms-console/config.toml` (readable by you only), and prints the
console password once. Edit the `[device]` section if your gateway's login is not the factory one. Then
open `http://<this computer>:8770` and sign in.

To set your own console password, run `python3 -m goip_console hash-password`, and put the result in
`password_hash` under `[web]`.

To run it as a service, see [`deploy/goip-sms-console.service`](deploy/goip-sms-console.service).

## Instant delivery (optional)

Polling alone works with no device changes. For messages to arrive at once, open **Settings → sms** in the
console and set, for each line you use: SMS Server on, the server address of this computer, port `44444`,
any client ID ending in the line number (for example `line7`), and the push password from the config file.
Allow UDP port 44444 from the gateway to this computer in your firewall.

## Settings file

| Key | Meaning |
|-----|---------|
| `poll_interval_s` | Seconds between polls of the device (default 30, minimum 5) |
| `db_path` | Where the SQLite database is kept |
| `[device] url, user, password` | The gateway's web address and login |
| `[web] host, port, password_hash` | Where the console listens, and its login |
| `[ai] ollama_url, model` | The local model for the assistant |
| `[push] host, port, password` | The UDP listener for instant delivery; port `0` or an empty password turns it off |

Set `GOIP_CONSOLE_CONFIG` or pass a path as the first argument to use another file.

## Monitoring and backup

- `GET /api/health` needs no login and answers `200` while the device answers and `503` while it does not.
  It returns only whether the device answers, how long ago, how many lines there are and how many have
  service; no numbers, texts or settings.
- `python3 -m goip_console backup <new file> [config file]` writes a consistent copy of the database while
  the console runs. A plain file copy of a running database may be incomplete.

## On a phone

Open the console's address in the phone's browser and sign in. To keep it as an app:

- **iPhone or iPad (Safari):** Share, then "Add to Home Screen". This works over plain HTTP.
- **Android (Chrome):** menu, then "Install app" or "Add to Home screen". Chrome offers a real install
  only when the page is served over HTTPS; over plain HTTP you get a shortcut that opens in a browser tab.
  The console itself speaks HTTP, so put a TLS proxy in front of it on the same computer (Tailscale Serve,
  Caddy, nginx). Such a proxy must pass the client address in `X-Forwarded-For`, which the console believes
  only from a connection made on the same computer, so that the sign-in lockout still counts per client.

There is no offline mode: the app needs the console to be reachable.

## Security notes

- The console speaks plain HTTP and has one password. Keep it on a network you trust, or put it behind a
  VPN or a reverse proxy with TLS. Do not expose it to the internet.
- Keep the gateway itself on an isolated network segment that only this computer can reach.
- The config file holds the device login and the database holds SMS texts. Both are created owner-only.
- The saved copies of settings pages keep password fields as they were, so that a restore brings them
  back. Guard the database and its backups like a password file.
- Eight wrong passwords within five minutes lock sign-in for five minutes, for the address that made them.
  Sign-ins and wrong tries are in the audit list with the address they came from.
- A sign-in lasts five days and survives a restart of the console. The database keeps only a hash of each
  session token, so a copy of the database cannot be used to sign in.
- Instant delivery needs a push password: with a port but an empty password the listener stays off, because
  any host on the network could otherwise add messages to the inbox.

## Known limits

- One gateway per console.
- With instant delivery on, the same text from the same sender on the same line within about ten minutes
  can be stored as one message: the device's push carries no per-message id or time.
- A USSD code is sent, but showing the network's reply in the page has not been confirmed.
- Only some settings groups have been saved on a real device so far; every save is checked by reading the
  page back, and a failed check is reported.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The tests need no device.

## Licence

MIT. See [LICENSE](LICENSE).
