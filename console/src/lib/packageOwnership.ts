// Package-owned resources (managed_by "pkg:<install>") are read-only in the
// console: the API refuses edits and deletes of them (409), except operator
// state such as switching one off. Detaching makes one a manual resource on
// purpose. Pure functions (tested in tests/package-ownership.test.mjs).

export interface DetachedFromInfo {
  install_name: string;
  package_name?: string | null;
  detached_at?: string | null;
  detached_by?: string | null;
  detached_by_email?: string | null;
  backfilled?: boolean;
}

export interface OwnedRow {
  managed_by?: string | null;
  detached_from?: DetachedFromInfo | null;
}

/** The install name of the package that owns the row, or null. */
export function packageOf(row: OwnedRow | null | undefined): string | null {
  const managedBy = row?.managed_by;
  return managedBy && managedBy.startsWith('pkg:') ? managedBy.slice(4) || null : null;
}

/** Why edit and delete are off on a package's resource (a tooltip or banner).
 * `adaptable`: the kind can be adapted with an overlay (agents). */
export function packageOwnedHint(install: string, options: { adaptable?: boolean } = {}): string {
  const head = `Belongs to package "${install}": it can't be edited or deleted here.`;
  return options.adaptable
    ? `${head} Adapt it to change it for your organization (the package keeps updating it), or detach it from the package to manage it by hand.`
    : `${head} Detach it from the package to manage it by hand.`;
}

/** The confirmation shown before detaching. */
export function detachConfirmMessage(label: string, key: string, install: string): string {
  return (
    `Detach ${label} "${key}" from package "${install}"?\n\n` +
    `It becomes a resource you manage by hand, with the values it has now. ` +
    `The package no longer updates it, and uninstalling the package leaves it in place. ` +
    `Installing the package again with "take over hand-made resources" (adoptUnmanaged) hands it back.`
  );
}

/** "Detached from package X by Y on 2026-12-21." or null. */
export function detachedNote(detached: DetachedFromInfo | null | undefined): string | null {
  if (!detached?.install_name) return null;
  const who = detached.detached_by_email || detached.detached_by;
  const when = detached.detached_at ? detached.detached_at.slice(0, 10) : null;
  return `Detached from package "${detached.install_name}"${who ? ` by ${who}` : ''}${when ? ` on ${when}` : ''}.`;
}
