# Workplace mode

PC Link has two modes, chosen with one line in `config.yaml`:

```yaml
mode: parental     # time limits and parental controls (the default)
mode: workplace    # activity statistics of employees
```

In **workplace mode** PC Link records how the working time at a PC is spent:
time at **work** programs and websites, time at **other** ones, and **idle**,
**away** and **locked** time. Nothing is limited or blocked, no screenshots are
taken, and no window titles or page addresses are recorded. The tray icon
always says that activity is recorded, and every employee can open their own
figures from it.

> [!IMPORTANT]
> Monitoring employees is regulated. In the EU, the GDPR and national labour
> law apply. Typical duties: a legal basis (usually legitimate interest, since
> consent between employer and employee is rarely free), informing employees in
> writing **before** recording starts, keeping only what is needed for as short
> a time as possible, and often a data protection impact assessment and
> consultation with the works council or union. Check the rules where the PC
> is before you switch this mode on. This page describes what the software
> does; it is not legal advice.

## What is recorded and what is not

| Recorded | Never recorded |
|---|---|
| when somebody is logged in, and whether they are at the PC: active, idle (no input for a while), away, screen locked | screenshots |
| the name of the program in front (`excel`) | window titles, document or file names |
| in a browser: the website (`github.com`) | page addresses (paths, searches, query strings) |
| time per day at work programs and websites, and at other ones | what is typed, the titles of music or videos |

Window titles and page addresses are removed **in the employee's own
session**, by the agent, before anything is sent to the service. The service
removes them again from whatever arrives. So they are never stored, published
to Home Assistant or written to the service's log. The name of the website
stays, because work websites are recognised by it.

The figures are kept for `storage.retention_days` (90 by default) and then
deleted. Set it as low as you need: what you have to keep is often shorter
than that. The minimum is 8 days.

## Configuration

```yaml
mode: workplace

workplace:
  # what counts as work
  work_apps: [excel.exe, winword.exe, outlook.exe, ms-teams.exe, code.exe]
  work_sites: [office.com, sharepoint.com, github.com]   # subdomains included
  work_categories: [reference]       # site categories from activity.site_categories
  unknown_sites_are_work: false      # a browser page whose address cannot be read
  # when
  work_hours: {mon-fri: "08:00-17:00"}   # nothing at all is recorded outside them
  # whom
  exclude_users: [administrator]     # never recorded (IT and service accounts)
  # users: [anna, bob]               # only these (default: everybody else)
  # the employees' own figures
  my_data: true
  my_data_port: 47393                # on 127.0.0.1 only
  # notice: "..."                    # shown from the tray once a day
```

- **A browser is judged by its website**, not by the browser program:
  `github.com` and `gist.github.com` are work with `work_sites: [github.com]`,
  `youtube.com` is not. A browser listed in `work_apps` only covers its windows
  without a page (a new tab, its settings). Work websites need
  `activity.url_method: uia` (the default) for anything more specific than the
  registrable domain (`docs.google.com` rather than all of `google.com`).
- **`work_hours`** works like `allowed_hours`: `"08:00-17:00"` every day, or
  per day (`{mon-fri: "08:00-17:00", sat: "09:00-12:00"}`). A day not listed is
  a day off, and a night shift may run past midnight (`"22:00-06:00"`).
  Without `work_hours`, activity is recorded whenever somebody is logged in.
- **`exclude_users` / `users`**: excluded accounts are not recorded at all and
  do not appear in Home Assistant.
- The `time_limits:` section stays in the file but is not in force. Switching
  back to `mode: parental` brings it back.

`pclink.exe check-config` shows what is recorded, for whom and when, as
`config.yaml` says it. Home Assistant may have changed the lists and hours
since (see below); the PC's *Work programs and websites* sensor shows what is
in force.

`work_hours` can also be written on one line, the form Home Assistant uses:
`work_hours: "mon-fri 08:00-12:00, 13:00-17:00; sat 09:00-12:00"` (a day not
named, or `off`, is a day off).

## Changing it from Home Assistant

What counts as work and the work hours can be changed from Home Assistant
without touching `config.yaml`. This is admin level, like reloading the
configuration: with `api.admin_token` set on the PC, only that token may do it
(enter it in the integration instead of `api.token`), and the everyday token
gets "this needs the PC's admin token"; without an admin token, `api.token`
may do everything. See [HOMEASSISTANT.md](HOMEASSISTANT.md) and
[API.md](API.md#authentication). In Home Assistant, the action can only be
called by an administrator or an automation.

```yaml
action: pclink.set_workplace
data:
  add: [code.exe, gitlab.com]         # programs (name.exe) or websites, one by one
  remove: [spotify.exe]
  work_hours: "mon-fri 08:00-17:00; sat 09:00-12:00"   # or "always"
  # work_apps / work_sites / work_categories: replace a whole list
  # reset: true                       # everything back to config.yaml (or a list of the fields)
```

Only the fields given change. The PC has entities for the same: **Work
programs and websites** (sensor; the lists, the hours and which of them were
set in Home Assistant as attributes), **Work hours** (a text field holding the
hours on one line), **Add work program or website** and **Remove work program
or website** (text fields), and **Reset work settings to config.yaml** (button).
Sending the PC Link (all PCs) device the action changes every PC.

- The changes are stored on the PC and survive restarts. A list (or the hours)
  set in Home Assistant is used instead of the one in `config.yaml`, also
  after the file changes, until it is reset. A value that matches
  `config.yaml` is not stored.
- A change applies from that moment on. Days already recorded are not counted
  again.
- Each change is written to the PC's event log (`workplace_set`, with what it
  was changed to) and raises the `workplace_changed` device trigger.
- Employees see the lists and hours in force on their *My activity* page.
  When the work hours change, the tray tells them the new hours.
- An empty work-hours text is refused rather than read as "always", so that
  emptying the field by accident cannot widen the recording.

## What the employee sees

- **The tray icon** is always there in workplace mode (`agent.tray_icon: false`
  is ignored). It is **violet** while activity is recorded and **slate blue**
  outside the work hours. Its tooltip and the first line of its menu say which.
- **A notice**, as a tray balloon, at the first logon of every day and again
  whenever its text changes. The default text says what is and is not
  recorded; set your own with `workplace.notice` (at most 255 characters).
  When the work hours change, a balloon gives the new ones.
- **"My activity..."** in the tray menu opens the employee's own figures in the
  browser: today and the last 7 days (work, other, idle, away, locked), the
  week so far, today's programs and websites with how each was counted, what
  counts as work, the work hours, and how long the figures are kept. "What is
  recorded" shows the notice again.

The page comes from a small web server of the service that listens on
`127.0.0.1` only (`workplace.my_data_port`), so it cannot be reached from
other computers. When an employee chooses *My activity*, their agent asks the
service for a link. The service decides whose figures the link shows from the
session the agent runs in, not from anything the agent says. The link carries
a random token, works for 8 hours and does not survive a service restart; the
page moves it out of the address bar at once. Each employee sees their own
figures only, also on a multiseat PC where several are logged in at the same
time.

## What the employer sees

Home Assistant gets, per recorded employee:

| Entity | |
|---|---|
| *work time today* | minutes at work programs and websites; attributes: idle, away, locked and unknown minutes today, this week's work, other and idle minutes, whether recording is on now |
| *non-work time today* | minutes at everything else; attributes: the programs and websites that took it, longest first |
| *idle time today*, *away time today* | as in parental mode |
| *usage in the last N h* | programs and websites of the last hours (names only) |
| *status*, *presence*, *activity*, *current app*, *current website*, *logged in* | as in parental mode, without the window title or page address |

Next to them are the administrator's controls that are not parental: volume,
display, log off, lock, message. The PC gets a *Mode* sensor (diagnostic), the
*PC Link mode* select (see [Switching modes](#switching-modes)), the
work-settings entities described above, and the `mode_changed` and
`workplace_changed` device triggers.

The local API needs a token for every read in workplace mode, also from the
PC itself. Otherwise one employee could read another's figures from
`http://127.0.0.1:47392/api/users`.

## What is switched off

Time limits, allowed hours, bedtime, login blocking, per-app and per-site
rules and block lists, focus mode, break reminders, rewards, *ask for more
time*, profiles, the parent PIN and screenshots. Their entities are not
created. Their commands (`add_minutes`, `block`, `focus`, `screenshot`, ...)
are refused with "this PC is in workplace mode". The agent refuses a
screenshot request too, whatever sends it.

## Switching modes

Change `mode:` and save. The service applies it without a restart: the agents
restart with the new settings, Home Assistant gets the new entities, and the
*My activity* server starts or stops.

Or switch it from Home Assistant: the PC's **PC Link mode** select
(*parental* / *workplace*). It is a configuration entity, disabled until you
enable it (*Settings > Devices & services > PC Link >* the PC *> Entities*),
because workplace mode switches all parental control off. Choosing a mode needs
the admin token (`api.admin_token`; without one, `api.token`), also when
`api.allow_config_edit` is off. The service changes only the `mode:` line of
`config.yaml` (its comment and everything else stay as they were) and applies
the file as after an edit by hand, so the file always says which mode is in
force. If that line cannot be changed safely (`mode:` written twice, for
example), nothing is written and the answer says to change it by hand. The
same through the API: `{"action": "set_mode", "mode": "workplace"}`. The event
log records `mode_set`, then `mode` with the `mode_changed` trigger.

On the switch to workplace mode, the accounts of `time_limits:` whose login is
blocked get it back, with the logon hours an administrator had given them
before the first block. This happens once, also when the switch is made while
the service is stopped. `pclink.exe unblock-all` does the same by hand.

## Limits

- An employee with an administrator account can stop the service or the agent,
  as in parental mode (see the warning in the README). Give employees standard
  accounts.
- The figures are approximate: they are counted in steps of a few seconds, and
  idle and away are judged by input, sound, full-screen video and the display
  (see [Presence](PRESENCE.md)).
- Websites are read through UI Automation from the browsers listed in
  `activity.browsers`. A browser that is not listed counts as an ordinary
  program; a page whose address cannot be read counts as other (or as work,
  with `unknown_sites_are_work`).
- The statistics group websites by registrable domain (`google.com`). On the
  *My activity* page such a site can be marked *partly work* when only a part
  of it (`docs.google.com`) is on the work list. The work and other totals
  are always counted on the full host name.
