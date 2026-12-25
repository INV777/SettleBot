# Sign-in for the web console

[Back to the README](../README.md) · [The web console](running.md#the-web-console)

Without sign-in, whoever opens the console types the name a decision is recorded under. That is fine for trying it on your own computer. For real approvals, turn sign-in on. The name then comes from the person's own sign-in, so nobody can approve as someone else, and one person can't be both approvers of a large payment.

It is off until you add the first person, and never on in the public demo.

```bash
python main.py people add "Asha Rao" --role admin      # asks for a password, and turns sign-in on
python main.py people add Ravi --role approver
python main.py people list
python main.py people set-password Ravi                # also signs Ravi out everywhere
python main.py people disable Ravi                     # at once, in every open page
```

A console that is already running picks up changes at once. If you start the console with `--data-dir`, give `people` the same one.

| | Viewer | Approver | Admin |
| --- | --- | --- | --- |
| Read runs, reasons, evidence, costs. Download results | Yes | Yes | Yes |
| Upload files, start and resume runs | | Yes | Yes |
| Approve, reject, pay, post releases | | Yes | Yes |
| Clear a vendor hold | | | Yes |
| Crash a worker (to test recovery) | | | Yes |

Anything new in the API needs an approver to change something and a viewer to read, unless it says otherwise.

## Good to know

- **To turn it off**, disable everyone, the last admin last. The command says when it is off.
- **A session lasts 8 hours.** Signing out, a new password, a new role or being disabled ends it at once.
- **Passwords** need 12 characters and are kept only as scrypt hashes. After 10 wrong tries a name waits 5 minutes.
- **The terminal** can't tell who is typing, so `approve` and `holds --clear` refuse to work on a state file with sign-in on. Whoever can log in to that computer can still change the file itself, so limit who can.
- **Decisions made before** sign-in was on still count, under the name typed then.
- **Other computers.** The console speaks plain HTTP, so a password could be read on the way. Put it behind a proxy with HTTPS before anyone opens it from another computer. Started on an open address without sign-in, it prints a warning.
- **The first password** is set by whoever runs the command, so that person knows it. Let people type their own.
