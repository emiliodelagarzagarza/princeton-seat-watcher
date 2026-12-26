# Princeton Seat Watcher

**Checks for open seats every 20 seconds, not every few minutes.**

A small website that runs on your own Mac. Search for a course, press **Watch**, and it pushes to your phone and rings
your Mac the moment a seat opens. It never enrolls you; you still do that yourself in TigerHub.

> Unofficial. Not affiliated with, endorsed by, or supported by Princeton University or TigerSnatch.

## Start it

You need a Mac. Nothing to install: it uses the Python 3.9+ that comes with Apple's command line tools. Put this folder
somewhere outside Documents, Desktop and Downloads, because macOS can block background programs from reading those.

```bash
cp config.example.json config.json
./install_agent.sh
```

Then open **<http://localhost:8274>** and keep the tab. It starts by itself whenever you log in.

The first time, the page walks you through two things under Settings:

1. **Access token.** Drag the "Copy seat token" button to your bookmarks bar, open the
   [registrar's course page](https://registrar.princeton.edu/course-offerings), and click the bookmark. The page
   notices by itself.
2. **Phone alerts.** Install the free ntfy app and add the topic shown. It works like a password: anyone who has it can
   read your alerts and send you fake ones.

## Know this first

**The token expires about once a day.** Princeton's course page gives every visitor a public token, and that is what
this uses. When it dies you get a "Seat watching is PAUSED" push and the page opens on your Mac. Reload it, click the
bookmark, and watching resumes within seconds. **Nothing is watched until you do.** Official keys avoid this (see
[Token](#token)).

**Your Mac has to stay awake.** Keep it plugged in with the lid open. A sleeping Mac checks nothing.

## Commands

The website does everything you need day to day. From a terminal:

```bash
python3 watcher.py --status          # last check, seats, token state, recent alerts
python3 watcher.py --resolve COS226  # list the sections of a course
python3 watcher.py --simulate-open   # pretend a seat opened and send real notifications
python3 watcher.py --ack             # silence the alarm
python3 watcher.py --set-token       # save a new token from the clipboard
python3 -m unittest discover tests
./uninstall_agent.sh
```

Logs are in `logs/watcher.log`. After editing `config.json` by hand, run `./install_agent.sh` again.

## Alerts

| Alert | When | Phone | Sound on the Mac |
|---|---|---|---|
| Seat open | A section with its alarm on is `Open` with free seats | Urgent, every 60 s for 10 minutes, then every 30 minutes | Alarm until `--ack` or the seat is gone, in rounds of 5 minutes |
| Alt section open | A section with its alarm off opened | High | Once |
| Seats free but Closed | Free seats, but the registrar does not list it as Open | High, every 30 min | Once each time |
| Drop | Someone left, but the section is still full | High | Once |
| Watching is PAUSED | The token expired | High, every 2 hours | None |
| Watcher blind | Checks keep failing for another reason, about 3 minutes in | High, every 30 min | None |
| Watcher alive | Daily, after 9 am | Low | None |

`--ack` also mutes the alarm for the next 15 minutes. Pushes keep coming.
A push that fails to send is retried for 15 minutes, as long as the news is still true.

The table is for sections with the alarm on, the default. With it off, "seats free" and "drop" alerts are quieter and
make no sound.

ntfy and the Mac alarm are on by default, along with a macOS banner. Pushover and email are optional in `config.json`;
neither has been tested against the real services.

## How it works

- Seats come from `api.princeton.edu/student-app/courses/seats`, one small request per check however many courses you
  watch.
- A section counts as open only when `pu_calc_status` is `Open`, the rule TigerSnatch uses.
- `detector.py` decides what is worth an alert, `notify.py` sends it, `princeton_api.py` talks to the API, `watcher.py`
  runs the loop, and `web.py` serves `dashboard.html`.
- The website listens on this Mac only, and refuses requests that come from other websites.
- If the API says to slow down, or the token is dead, the watcher backs off instead of retrying every 20 seconds.

### Token

The default token belongs to the registrar's public website, which may not intend it for scripts. Keep your use small:
one watcher per person. The official route is a key from Princeton's OIT API Store
([KB0011770](https://kb.princeton.edu/KB0011770)). If you have one, set `token.source` to `"oit"` and fill in
`consumer_key` and `consumer_secret`; tokens then renew by themselves. That path has only been tested against a fake
server, never with real keys.

Never commit `config.json`. It holds your token and ntfy topic, and `.gitignore` already excludes it.

## Credit

Inspired by [TigerSnatch](https://github.com/TigerAppsOrg/TigerSnatch), whose source showed how to read the seat
status. If you don't want to run anything yourself, use that.

## License

[MIT](LICENSE)
