# Environment-scoped pins

Status: implemented on feat/env-scoped-pins (12-08): pins on named shared environments, served commits, validation. Mash-up pins dropped (decided 12-08). Pending adversarial review, commit, PR and the 0.7.127 release.

## Problem

A manifest entry has one pin (`install.commit`). Every environment that contains the entry gets that pin, and
`environments.py` refuses two entries that install the same distribution in one environment (lines 101-103). So one
environment name cannot carry a different commit of a package than another environment carries, even when both need
the package for a real reason. Today this blocks two lines of work:

- Maya's study 01: her parca cache was built from origin/main's packaged state (`5b41600d…`), so her runs need a
  v2ecoli commit whose packaged state is that one.
- Rashmi's strain line: its batch feature (`perturbations`) lives on `b6e5b884` (v2ecoli #1050, unmerged), and that
  commit's packaged state is `77d147a4…`.

Neither can give up the other's commit, so both need their own environment name with their own pin.

## Design

A pin belongs to the environment, not to the entry alone.

1. **Entry default.** A manifest entry keeps `install.commit` as its default pin. Nothing about existing entries changes.
2. **Environment override.** An environment in `environments.yaml` may carry `pins: {<entry id>: <commit>}`. At
   composition, the effective commit for that entry in that environment is the override if present, else the entry's
   default. The override must be a commit of the entry's own source repository, checked at lock time, not at declaration: a commit the lock
   cannot fetch fails the version with "its entries do not resolve together". Declaration checks the form only.
3. **Resolution unchanged.** Module-to-entry resolution (`manifest.py`, `entry_for_module`) is unchanged: one entry per
   module per environment. Overrides change which commit is installed, not which entry owns a module.
4. **Distinct installs unchanged.** The check at `environments.py:101` still applies: two entries may not install the
   same distribution in one environment. An override is an entry's pin, not a second entry.
5. **Identity.** A named environment records its effective pins with its spec. Mash-ups take no pins (decided 12-08):
   a mash-up is built from the default entries, and a mash-up's name (D7.6) is unchanged.
6. **Evidence per environment.** Compliance cases run against the environment's effective commits. A pinned
   environment is checked on its own versions; nothing passes across environments.
7. **Served.** `GET /registry/environments` and the manifest for an environment show the effective commit per entry, so
   a run's environment names the commit it installed.

## Applied to the two lines

- Rashmi's line: environment `mash-f3ae3f0e91` stays as it is, with v2ecoli at its default pin. No change.
- Maya's line: a named environment with the same entries and `pins: {v2ecoli: bfc177d2af5122c0648ffdb6b12f0ef4ff98b9d8}`
  (origin/main). Its name differs from `mash-f3ae3f0e91` because its effective commits differ.

## Not in this plan

- No change to which entry owns a module, or to the entry list of any existing environment.
- No change to `level` or to evidence already recorded on entries.
- No duplicate entries.

## Work, in order

1. Schema: `pins` on environment specs in `environments.yaml`; format validation (a full 40-character commit, on an entry
   that installs from git, and listed by the environment). A commit that is not in the source repo is not checked at
   declaration: the lock fails on it, and the version says so ("its entries do not resolve together").
2. Composition: apply overrides when an environment is built, so the pixi TOML, the recorded entries and the evidence
   check all carry the effective commit.
3. Mash-ups: no pins (decided 12-08). The mash-up name is unchanged.
4. Serving: effective commits in the environment responses (`EntryRef.commit`).
5. Tests: override applied to the lock and not the manifest; no override leaves composition as it was; each refused
   form (unlisted entry, non-git entry, short commit); the served commit is the pin.
6. Docs: `docs/plan-environment-composition.md` gets a pointer to this plan.

## Review questions

- Resolved 12-08: overrides are for named shared environments only.
- Open (not decided here): the override commit is any commit the lock can fetch; it is not required to be on the source
  repo's main history.
