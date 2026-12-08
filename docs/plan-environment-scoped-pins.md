# Environment-scoped pins

Status: design, for review. Nothing here is implemented.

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
   default. The override must be a commit of the entry's own source repository, checked when the environment is
   composed.
3. **Resolution unchanged.** Module-to-entry resolution (`manifest.py`, `entry_for_module`) is unchanged: one entry per
   module per environment. Overrides change which commit is installed, not which entry owns a module.
4. **Distinct installs unchanged.** The check at `environments.py:101` still applies: two entries may not install the
   same distribution in one environment. An override is an entry's pin, not a second entry.
5. **Identity.** A mash-up's name (D7.6) hashes its sorted entry ids and their effective commits. Same entries with
   different pins are different environments, and the name shows it. A named environment records its effective pins
   the same way.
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

1. Schema: `pins` on environment specs in `environments.yaml`; validation of the commit against the source repo.
2. Composition: apply overrides when an environment is built; record effective commits on the environment and version.
3. Mash naming: include effective commits in the D7.6 hash; tests that the same entries with different pins get
   different names, and that the existing `mash-f3ae3f0e91` name does not change.
4. Serving: effective commits in the environment and manifest responses.
5. Tests: override applied; override refused for a commit not in the source repo; name differs with pins; name
   unchanged without pins; the distinct-install check still refuses two entries installing one distribution.
6. Docs: `docs/plan-environment-composition.md` gets a pointer to this plan.

## Review questions

- Should an override be allowed only for `kind: shared` environments, or for mash-ups too?
- Should the override's commit have to be on the source repo's main history, or any commit? (Current proposal: any commit.)
