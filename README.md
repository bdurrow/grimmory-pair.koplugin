# Pair with Grimmory

[![CI](https://github.com/bdurrow/grimmory-pair.koplugin/actions/workflows/ci.yml/badge.svg)](https://github.com/bdurrow/grimmory-pair.koplugin/actions/workflows/ci.yml)

Set up KOReader on an e-reader for a [Grimmory](https://github.com/grimmory-tools/grimmory) server without
typing any login on the device. It works like pairing a TV (the OAuth 2.0 *device authorization grant*,
RFC 8628):

1. On the e-reader: **Tools → Pair with Grimmory → Pair this device**. It shows a short code and a QR code.
2. On your phone: scan the QR code (or open the page and type the code) and sign in with your Grimmory
   account. An **admin** picks which reader the device is for; **anyone else** pairs it for themselves.
   Then tick what to set up and, for Library Sync, pick the shelf or library it keeps on the device.
3. A few seconds later the e-reader has written KOReader's settings and offers to restart.

Made for a household: a parent sets up a child's Kindle for the child's own Grimmory account, with logins
that exist only on that device, and a reader can set up their own.

> [!IMPORTANT]
> **Pairing a device for someone else does not work with stock Grimmory.** Readers pairing their own device
> (admins included) use endpoints every Grimmory has (`/api/v2/opds-users`, `/api/v1/koreader-users/me`;
> checked against v3.6.0). An admin pairing a device **for another reader** needs four admin endpoints,
> `/api/v1/users/{userId}/device-logins…`, that let an admin create another user's OPDS and KOReader-sync
> logins. They are **not part of upstream Grimmory** (checked against v3.6.0) and have not been offered
> upstream yet. Until they are available there, that needs a Grimmory built from the
> `feat/admin-device-logins` branch of <https://github.com/bdurrow/grimmory> (one commit on top of v3.6.0,
> no database change). Without them, creating the logins for another reader fails.

## What is here

| Part | File | Runs on |
|---|---|---|
| KOReader plugin | `grimmory-pair.koplugin/` | the e-reader |
| Pairing service (Python 3.10+, standard library only, one file) | `grimmory_pair.py` | next to Grimmory, for example as a container |
| Example container definition | `compose.example.yaml` | |
| Tests | `test_grimmory_pair.py`, `test_plugin.lua` | anywhere |
| ZenPM source | `manifest.json`, `zenpm/versions.json`, built by `tools/release.py` | |
| Tests and releases on GitHub | `.github/workflows/ci.yml`, `.github/workflows/release.yml` | GitHub Actions |
| Landing page of the ZenPM source | `index.html` | GitHub Pages |
| Licence | `LICENSE` (AGPL-3.0) | |

## What a pairing sets up

Each item is a checkbox on the approval page. A reader pairing for themselves sees the items their
Grimmory permissions don't allow greyed out, and never gets a metadata account (creating one takes an
admin); the page and the device's summary say so.

| Item | In Grimmory, owned by the chosen reader | On the e-reader |
|---|---|---|
| KOReader progress sync | The reader's KOReader-sync login, with a new random password. Grimmory keeps one per user, so this replaces an earlier one. It is set last, when the settings are sent. | Server, username and key for KOReader's progress sync, with auto sync on. On devices that switch Wi-Fi on by themselves (Kindles), the plugin also sets **Network → Action when Wi-Fi is off** to "turn on" and says so, because KOReader otherwise switches auto sync off again at every start. |
| OPDS catalog | An OPDS login named after the reader and the device, with a random password | A "Grimmory" entry at the top of KOReader's OPDS catalogs |
| [Library Sync](https://github.com/komadorirobin/library-sync.koplugin) | Uses that OPDS login | Library Sync's server, login, the shelf or library you pick on the phone (nothing is picked in advance, and "Send" waits for a choice; "All books" is one of the choices), mirror mode if ticked, download folder = KOReader's home folder. The device's summary names what was picked. |
| Metadata account (optional, with Library Sync) | A separate web account with no permissions, the reader's libraries and a copy of the reader's content restrictions | Library Sync's "Grimmory account" fields |

Pairing the same device again for the same reader removes what the previous pairing created for it. If a
step fails, what was created is removed again and the same code can be used for another try.

## Install

### 1. Grimmory

Stock Grimmory for readers pairing their own devices; for pairing other readers' devices, one with the admin
device-login endpoints (see the note at the top). Also needed: the OPDS server enabled in Grimmory's
settings, and the reader's account has the OPDS and/or KOReader-sync permission.

### 2. The pairing service

Copy `grimmory_pair.py` next to your Grimmory compose file and add the service from
`compose.example.yaml`, replacing the three addresses. It needs no build, no volume and no secrets.

| Variable | Meaning |
|---|---|
| `GRIMMORY_URL` | How the service reaches Grimmory |
| `DEVICE_SERVER_URL` | Grimmory's address as the e-readers reach it; written into their settings |
| `PAIR_PUBLIC_URL` | The service's own address as the e-readers and your phone reach it |
| `LISTEN_HOST`, `LISTEN_PORT` | Default `0.0.0.0`, `8080` |
| `CODE_TTL`, `POLL_INTERVAL`, `SESSION_TTL`, `APPROVAL_GRACE`, `REDELIVER_WINDOW` | Seconds; defaults 600, 5, 900, 300, 120 |

Check: `curl http://<address>:30383/healthz` answers `ok`.

### 3. The plugin

With [ZenPM](https://github.com/xZenLabs/zen-pm): add this repository as a source (ZenPM → Sources),
`https://bdurrow.github.io/grimmory-pair.koplugin/`, then install **Pair with Grimmory**.

By hand: download `grimmory-pair.koplugin.zip` from the latest
[release](https://github.com/bdurrow/grimmory-pair.koplugin/releases), unzip it into KOReader's `plugins`
folder so that `plugins/grimmory-pair.koplugin/main.lua` exists, and restart KOReader.

The first pairing asks once for the pairing service's address (`PAIR_PUBLIC_URL`). It is kept in KOReader's
settings and can be changed under **Tools → Pair with Grimmory → Pairing service address**.

## Security

- **KOReader stores logins in plain text.** Anyone with the device and a USB cable can read the OPDS
  password and Library Sync's passwords. That is why each device gets its own random OPDS login, which can
  do only what the reader can, and why Library Sync's web login is a separate account without permissions
  and not the reader's own password, which never reaches the device. For a lost device, delete its OPDS
  login and metadata account in Grimmory and pair the reader's other device again.
- **Plain HTTP is assumed**, on a home network: the Grimmory password of whoever signs in (any user, not
  only admins) crosses it once per sign-in, as it does when they sign in to Grimmory itself over HTTP, and
  the settings once per pairing. Use it only on a network you trust, or put the service's pages behind HTTPS
  (`PAIR_PUBLIC_URL` may be an `https://` address; the session cookie is then marked `Secure`). You can also
  stop the service whenever nothing is being paired.
- **The service stores nothing**: no database, no files, no secrets in its configuration. The signed-in
  user's Grimmory session, pending codes and generated passwords live in memory and are dropped on confirmation,
  expiry or restart. Its log has no request bodies or query strings.
- Codes are 8 letters from a 20-letter alphabet and valid for 10 minutes; entering one needs a Grimmory
  sign-in, with 5 wrong tries per sign-in. At most 20 pairings wait at once. The device confirms once it
  has written its settings; until then, for at most 2 minutes, only the device that asked can fetch them
  again.
- The pages use an `HttpOnly`, `SameSite=Strict` session cookie, a CSRF token in every form, a strict
  Content-Security-Policy, refuse framing and escape everything they show. Any Grimmory user can sign in; only an admin can pick
  another reader, and a reader's own pairing is decided on the server from their session, never from the
  form.

## Limits

- One KOReader-sync login per Grimmory user: pairing a second device of the same reader for progress sync
  stops the first one syncing until it is paired again. Untick progress sync to leave it alone.
- Two devices of the same model (KOReader's model name, cut to 16 characters) paired for the same reader
  share a name prefix, so pairing one removes the other's OPDS login.
- **Changing the shelf leaves the old shelf's books.** Library Sync's mirror mode tracks books per source
  (server and shelf), not per login: after pairing again with a different shelf, books that only the earlier
  shelf had stay on the device, outside mirror mode's reach (the same happens when the shelf is changed in
  Library Sync's own menu). Delete them by hand.
- A reader pairing their own device can't remove a metadata account an admin made for that device earlier
  (accounts are users, which only an admin can delete).
- The metadata account is a copy made at pairing time. After changing a reader's libraries or content
  restrictions in Grimmory, pair that reader's device again.
- The plugin writes other plugins' settings directly, because none of them offers an interface for it:
  KOReader's progress sync and OPDS, and Library Sync (checked against Library Sync 0.7.7). If Library Sync
  no longer has a setting the plugin knows, it writes nothing there and says so.

## Status

Young, and used by one household.

| What | How far it has been tested |
|---|---|
| Service | 36 unit tests against a stand-in for Grimmory's API. An earlier version was run end to end against real Grimmory 3.5.1 and 3.6.0 with the endpoints above. Pairing for oneself (0.4.0) has not yet run against real Grimmory. |
| Plugin | 35 headless tests with stand-ins for KOReader's modules. An earlier version (0.1.0) was run in the KOReader emulator (v2026.07.2) with Library Sync 0.7.7. 0.3.0 paired a real Kindle Voyage (progress sync, OPDS and Library Sync all set up); 0.4.0's full-screen QR code has not yet run inside KOReader. |
| Installing through ZenPM | Not yet tried. |

## Development

```sh
python3 -m unittest test_grimmory_pair    # the service
lua test_plugin.lua                       # the plugin; any Lua 5.1 to 5.4 or LuaJIT, no KOReader needed
python3 tools/release.py --check          # the ZenPM files and the README describe this commit's plugin
```

Every push to `main` and every pull request runs the **CI** workflow: the service tests on Python 3.10 and
on the newest stable Python, the plugin tests on LuaJIT (what KOReader runs), Lua 5.1 and Lua 5.4, the
release check above, and a start of the service in the container that `compose.example.yaml` describes.

Releasing:

1. Change `version` in `grimmory-pair.koplugin/_meta.lua`.
2. Run `python3 tools/release.py`. It builds `dist/grimmory-pair.koplugin.zip`, which is the same bytes on
   any machine, and rewrites `manifest.json` and `zenpm/versions.json`.
3. Commit, then `git tag v<version>` and `git push origin main v<version>`.

The **Release** workflow does the rest: it runs CI, checks that the tag, the plugin's version and the
committed ZenPM files agree, attaches the ZIP to the GitHub release, and then downloads what ZenPM would
download to confirm it is what was built. Started by hand from the Actions page, it publishes nothing and
only rehearses those checks.

## Licence

Copyright © 2026 Brad Durrow.

Licensed under the GNU Affero General Public License, version 3 (AGPL-3.0), the licence of KOReader,
Grimmory and Grimmory's own KOReader plugin; see [LICENSE](LICENSE). The release ZIP carries a copy inside
the plugin folder.
