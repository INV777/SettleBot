# Backups

[Back to the README](../README.md) · [Crash recovery](how-it-works.md#crash-recovery)

Everything SettleBot knows about a run is in one file: `state.db`, or `console_data/console.db` for the web console. It also stops an invoice from being paid twice, so losing it is worse than losing a report.

**Don't copy the file by hand.** While SettleBot runs, the newest data is in a second file, `state.db-wal`. A plain copy can have no tables at all. Use:

```bash
python main.py backup                                   # backups/state-20261225-060000-….db, beside the state file
python main.py backup --db console_data/console.db --to /mnt/safe/console-friday.db
```

It works while runs and payments go on, reads the copy back in full before giving it its name, and never writes over an older copy. To run it every night, put it in cron or Task Scheduler. It ends with 4 if there is no good copy. Old copies are not deleted for you. Keep some on another machine.

## Going back

```bash
python main.py restore backups/state-20261225-060000-….db
```

- The copy is checked first. A damaged one is refused, and nothing changes.
- The state file as it was is kept, and the command says where.
- It is refused while a worker runs. A console may stay open.
- **It is refused when payments were made after the copy.** SettleBot would forget them, and could pay such an invoice again from another file. Deal with those payments first, then add `--forget-payments`.
- The same goes for a state file too damaged to read, since nobody can tell what was paid. Compare with the payment provider first.
- **Refusals and vendor holds made after the copy are forgotten too.** The command says how many. Make them again before anyone pays.
- Sign-in accounts, if you use them, stay as they are now, so someone you disabled after the copy stays out. If the state file is lost or damaged, they come from the copy: check them with `python main.py people list`.

Only the state file is covered. Copy `config.yaml`, the vendor master and `.env` yourself. In the console, runs started after the copy stay in the list, and have no lines.

## Versions

A state file now says which version of the tables it has. One from a newer SettleBot is refused with a clear message; it used to fail in the middle of a run. When a later version changes the tables, it makes a backup first and changes all or nothing.

New state files, copies and the console's folder can be read only by the user who made them (Linux and macOS). Files that already exist keep their permissions: `chmod 600 state.db`.
