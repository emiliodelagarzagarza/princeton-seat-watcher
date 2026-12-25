# Princeton Seat Watcher

Watches the sections of a Princeton course and alerts you the moment a seat opens: a push to your phone and a loud
alarm on your Mac. It checks every 20 seconds. It never enrolls you; you still do that yourself in TigerHub.

macOS only. Python 3.9+, no packages to install.

> Unofficial. Not affiliated with, endorsed by, or supported by Princeton University or TigerSnatch.

## Know this first

**You have to refresh a token about once a day.** The watcher uses the public token that the registrar's course
offerings page gives every visitor, and that token stops working after roughly a day. When it does, you get a
"Seat watching is PAUSED" push and the page opens on your Mac. Reload it, click the bookmark, and watching resumes
within seconds. **Nothing is watched until you do.** Official OIT keys would avoid this (see [Token](#token)).

**Your Mac has to stay awake.** Keep it plugged in with the lid open. A sleeping Mac checks nothing.

## Setup

Put this folder somewhere outside Documents, Desktop and Downloads. macOS can block background programs from reading
those.

1. Create your config:

   ```bash
   cp config.example.json config.json
   ```

2. Make the bookmark described in [`bookmarklet.js`](bookmarklet.js), open
   <https://registrar.princeton.edu/course-offerings>, click the bookmark, then save the token:

   ```bash
   python3 watcher.py --set-token
   ```

   This also creates a random ntfy topic and prints it. The topic works like a password: anyone who has it can read
   your alerts and send you fake ones.

3. Set `term` in `config.json` (`1274` is Spring 2027, `1272` is Fall 2026), then list the sections of your course:

   ```bash
   python3 watcher.py --resolve MAT202
   ```

   Copy the printed `course_id` and the class numbers you want into `config.json`. `"primary": true` marks the section
   that sets off the loud alarm. One watcher follows one course.

4. Install the **ntfy** app on your phone, subscribe to your topic, and check that a push arrives:

   ```bash
   python3 watcher.py --test-notify
   ```

5. Check that a live poll works, then install the background agent (it starts at login and restarts if it dies):

   ```bash
   python3 watcher.py --once
   ./install_agent.sh
   ```

   A minute later, `python3 watcher.py --status` should show a recent poll.

After you edit `config.json`, run `./install_agent.sh` again to restart the watcher. A new token does not need a restart.

## Commands

```bash
python3 watcher.py --status          # last poll, seats, token state, recent alerts
python3 watcher.py --simulate-open   # pretend a seat opened and send real notifications
python3 watcher.py --ack             # silence the alarm
python3 watcher.py --set-token       # save a new token from the clipboard
python3 -m unittest discover tests
./uninstall_agent.sh
```

Logs are in `logs/watcher.log`.

## Alerts

| Alert | When | Phone | Sound on the Mac |
|---|---|---|---|
| Seat open | A primary section is `Open` with free seats | Urgent, every 60 s while open | Alarm until `--ack` or the seat is gone, in rounds of 5 minutes |
| Alt section open | Another watched section opened | High | Once |
| Seats free but Closed | Free seats, but the registrar does not list it as Open | High for a primary section, every 30 min | Once each time for a primary section |
| Drop | Someone left, but the section is still full | High for a primary section | Once for a primary section |
| Watching is PAUSED | The token expired | High, every 2 hours | None |
| Watcher blind | Checks keep failing for another reason, about 3 minutes in | High, every 30 min | None |
| Watcher alive | Daily, after 9 am | Low | None |

`--ack` also mutes the alarm for the next 15 minutes. Pushes keep coming.
A push that fails to send is retried for 15 minutes, as long as the news is still true.

ntfy and the Mac alarm are on by default, along with a macOS banner. Pushover and email are optional in `config.json`;
neither has been tested against the real services.

## How it works

- Seats come from `api.princeton.edu/student-app/courses/seats`, one small request per check for one course.
- A section counts as open only when `pu_calc_status` is `Open`, the rule TigerSnatch uses.
- `detector.py` decides what is worth an alert, `notify.py` sends it, `princeton_api.py` talks to the API, and
  `watcher.py` runs the loop.
- If the API says to slow down, or the token is dead, the watcher backs off instead of retrying every 20 seconds.

### Token

The default token belongs to the registrar's public website, which may not intend it for scripts. Keep your use small:
one course, one watcher. The official route is a key from Princeton's OIT API Store
([KB0011770](https://kb.princeton.edu/KB0011770)). If you have one, set `token.source` to `"oit"` and fill in
`consumer_key` and `consumer_secret`; tokens then renew by themselves. That path has only been tested against a fake
server, never with real keys.

Never commit `config.json`. It holds your token and ntfy topic, and `.gitignore` already excludes it.

## Credit

Inspired by [TigerSnatch](https://github.com/TigerAppsOrg/TigerSnatch), whose source showed how to read the seat
status. If you don't want to run anything yourself, use that.

## License

[MIT](LICENSE)
