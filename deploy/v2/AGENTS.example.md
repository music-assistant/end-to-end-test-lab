# House rules of this bench

<!--
Template of a bench's house rules. The bench owner copies it to /srv/lab/AGENTS.md on the host,
fills in every <...> and removes what does not apply, this comment included. /srv/lab is the
shared volume, so every session reads the file at that path. Keep it short: an agent reads it
before every session. Every session can read it, so put no secrets in it.
-->

The owner of this bench wrote these rules. Read them before you book and before you work in a
session. They come first when another instruction about this bench disagrees.

## What you may test

<What sessions may use and change: everything on the bench, or the parts open to others.>

## Off limits

<Devices, networks and settings that no session may touch, and why. Name the owner's production
devices, if any, and say whether the lab network can reach them.>

## Bench devices

<The devices in the registry, `[devices]` in /srv/lab/lab.toml. `bin/lab-book --list` gives the
resource names. Input is how the lab hears a device: `mic:<n>` a room microphone, `line:<n>` a line
input.>

| Name | Device | Provider | Input |
|---|---|---|---|
| `device:<id>` | <the name MA shows> | <provider, and others it is on> | <`mic:1`, `line:1` or none> |

## Sharing the bench

- Capacity is <n>: at most <n> runs at a time on the whole bench, across all sessions.
- Never end, release or preempt another session or its runs. Queue and wait.
- <How long a session may hold bench hardware, and when to end it.>

## Quiet hours

<Times when nobody works on the bench, and why, for example the nightly rebuild of the session
template.>

## Sound

<Volume limits for speakers in rooms where people are, if any.>

## Contact

<How to reach the bench owner.>
