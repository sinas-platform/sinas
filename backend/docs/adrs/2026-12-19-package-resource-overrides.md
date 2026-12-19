# ADR: Overrides on package-owned resources

- **Status:** Proposed
- **Date:** 2026-12-19
- **Authors:** Kjeld Oostra (with Claude)
- **Related code:**
  - `backend/app/services/resources/base.py`: `ApplyContext`, `ownership_decision`, `ResourceApplier.apply`
  - `backend/app/services/resources/agents.py`: `AgentApplier` (reference checks, `_check_mcp_bindings`)
  - `backend/app/services/resources/registry.py`, `history.py`; `backend/app/models/config_revision.py`
  - `backend/app/services/package_service.py`: `_install_one`, `uninstall`, `package_role_violations`, `_package_namespaces`
  - `backend/app/services/package_dependencies.py` (`requires`, install names)
  - `backend/app/services/config_apply/service.py`: `_apply_kind`, `_prune_missing`, `_users_of`
  - `backend/app/schemas/spec/agent.py`, `backend/app/schemas/config.py`
  - `console/src/pages/AgentDetail.tsx`, `Agents.tsx`

## Context

A package ships an agent with fixed config: tools, instructions, model. The
org that installs it often needs to change a few things. Mostly it wants to
add tools the author couldn't know about, such as its own connectors. It may
also want to flip a switch (`systemTools: [codeExecution]`) or add
instructions. What it can do today:

- **Install variables** (`${{ vars.X }}`, `PackageService._resolve_variables`).
  They are typed `text`, `boolean`, `enum`, `resource_ref` or `secret`, and
  each one is substituted as a single string, so a variable can never add an
  item to a list. They also only cover what the author thought of.
- **Per chat**, an agent's tools can be narrowed but never added to.
- **Edit the agent.** A REST write to a package-managed row is
  `write_detach` (`ownership_decision`): it clears `managed_by`. From then on
  the package no longer owns the agent. Upgrades skip it with a warning, and
  only `adoptUnmanaged` takes it back, which overwrites the edit. Uninstall
  no longer removes it, and the package's fixed config, which is there for
  governance, is gone.

Two rules apply to any solution. Nothing may write into a shared agent at
chat time, because everyone using the agent shares it and its config is
fixed for governance. And there will be no "enable a wildcard, then disable
tools per request".

## Decision

**1. An override is its own resource kind, `overrides`.** It points at one
resource that a package owns and lists structured changes to it. The first
cut supports agents only. Overrides get a namespace and name like every
other kind, so history, export and permissions work the way they already do.
They can come from three places:

- **An operator,** in the console, through REST, or in a config file
  (`managed_by` NULL or `config`). This is the main case.
- **A package,** whose override is stamped `pkg:<name>`. It may only target
  resources of a package it `requires`: the target's `managed_by` must be
  `pkg:<install name>` of one of its requirements. Any other target is a hard
  error at install, like `emailDomain` on a role. Uninstalling the target
  package is already refused while the shipping package is installed
  (`PackageInUse`).

**2. The effective config is materialized on the agent row.** The agent row
holds the base with every override applied on top. The runtime, the REST
reads, delegation, tool discovery and approvals keep reading `agents` as they
do now, and nothing changes at chat time. The row is written only when the
package or an override changes, by someone with permission, inside the
applier transaction. The base is not stored a second time:
`Package.source_yaml` already holds the package with its variables
substituted (`_install_one`), so the base agent is read from there. The
other approach, merging at read time, would mean changing every reader of
`Agent.enabled_*`, and history would never show the config that actually
ran.

**3. Whitelisted fields, one merge rule per field.**

| Operation | Agent fields |
|---|---|
| `add` / `remove`, matched by reference key | `enabledFunctions`, `enabledQueries`, `enabledPipelines`, `enabledComponents`, `enabledAgents`, `enabledConnectors` (by `connector`), `enabledSkills` (by `skill`), `enabledStores` (by `store`), `enabledCollections` (by `collection`), `enabledMcpServers` (by `server`), `systemTools` (by name) |
| `set` / `unset` keys | `functionParameters`, `queryParameters` |
| `appendInstructions` | `systemPrompt`: appended after a blank line |
| `prependApprovalRules` | `toolApprovals.rules`: put ahead of the package's rules, so they match first |
| `set` (replace) | `llmProviderName`, `model`, `temperature`, `maxTokens`, `providerOverrides`, `defaultJobTimeout`, `defaultKeepAlive`, `retentionDays`, `toolApprovals.default` |

Not overridable: `namespace`, `name`, `inputSchema`, `outputSchema` and
`initialMessages`, which are the agent's contract with its callers.
`statusTemplates`, `description` and `icon` are left out too. `hooks` are
left out because they run code on every message. Replacing `systemPrompt`
is not allowed. `isActive` and `isDefault` are already operator state that
survives upgrades (`keep_unless_declared`). Wildcard references (`ns/*`) are
refused in `add`, so every tool an override adds is named.

**4. Order.** The base comes first. Package overrides follow, ordered by key,
and operator overrides come last, so the installer wins. Within one override
the order is `remove`, then `add`, then `set` and `append`. If two overrides
set the same scalar, or one adds what another removes, the later one wins and
both get a warning. The merge is one pure function,
`compose(base, operator_state, overrides) -> AgentSpec`, so it can be unit
tested.

**5. Writing.** `ResourceApplier` gains a `compose(spec, ctx, row)` hook. It
does nothing by default. `AgentApplier` uses it to apply overrides to what a
package writes, before the change is computed. An upgrade that leaves the
base alone then reports `unchanged`, and a preview shows the effective diff.
Creating, changing or deleting an override calls `AgentApplier.recompose`,
which rebuilds the agent from its base and the current overrides. It writes
the row and records an `agents` revision without going through the ownership
state machine. The row stays `pkg:<name>` and is never detached, and its
checksum stays the base's. Lock order: the target agent row first, then the
override rows. A package apply already locks the agent first and then writes
`review` on its overrides, so taking the locks the other way round would
deadlock.

**6. Upgrades, uninstall, reinstall.** When a package upgrade applies an
agent, it compares the old base (the `source_yaml` still on the record, which
is only replaced after the apply) with the new one, for every field an
override touches:
- If the package changed a field the override `set`s, there is a warning
  ("package now sets `model: b`, was `a`; override keeps `c`").
- If the package changed the system prompt and an override appends to it,
  there is a warning to review it.
- If an added item is now in the base, or a removed item is gone from it,
  the operation is reported as redundant.

The warnings appear in the preview and the install result. They are also
stored on the override (`review`) until someone saves it again. Overrides are
structured operations, so a textual three-way merge isn't needed. The only
question is whether the base moved under a field the override touches.

If the composed agent fails validation, the upgrade fails all-or-nothing and
the error names the override (see open question 3). `_users_of` must check
the composed specs, or a prune could remove a function that only an
override uses.

Uninstalling the target package, or an upgrade that drops the agent, deletes
the agent as it does today. The override stays, marked **dormant** (computed,
not stored), and the result includes a warning. A reinstall composes it again.
A package override goes with its own package (`deleted_with_package`), and
removing it recomposes the target.

**7. Permissions and governance.**
- Writing an override needs `sinas.agents/<ns>/<name>.override:all` on the
  target, plus `.read`. The grant comes through a role like any other, and it
  can be scoped per namespace.
- `recompose` runs with the override's author as the actor. So
  `check_new_references` and `_check_mcp_bindings` judge what the override
  adds: an override can't bind an MCP server, or its credentials, that the
  author can't read.
- Adding a tool gives nobody new rights. Function tools check the chat
  user's `sinas.functions/<ns>/<name>.execute` when the tool is called
  (`function_tools.py`), connectors check access (`connector_tools.py`), and
  `packageManagement` checks `sinas.packages.*`. `codeExecution` has no
  per-user check, which is why turning it on is an override that needs this
  permission and leaves a revision.
- **Closing a bypass in `package_role_violations`.** `_package_namespaces`
  counts the namespace of every item in the package spec. If override items
  counted, a package could name its override `support/x` and its roles could
  then grant `sinas.*/support/...` without `allowBroadRolePermissions`. So
  `overrides` items are left out of `_package_namespaces`.
- A package override may only add references in the package's own
  namespaces or those of its required packages. Anything else is listed as
  broad and needs the existing operator consent.
- Overrides never target `roles`. That kind is excluded permanently, not
  just in the first cut.
- History: overrides have an applier, so their create, update and delete are
  recorded and can be restored. Every recompose records the agent's
  effective change. A new nullable `config_revisions.via_override` column
  names the override that caused it.

**8. Config apply.** `overrides` becomes a `SinasConfig.spec` section. Its
applier comes right after `AgentApplier` in `_applier_classes`, so targets
exist before their overrides. Ownership, pruning (`deleted_with_package =
True`), dry runs and export work the same as for every other applied kind.
`PACKAGE_SKIP_TYPES` is unchanged. Only package-managed targets can be
overridden: an agent made by hand or declared in config is edited directly.

**9. Install variables vs overrides.** Variables are the author's knobs. They
are substituted into the YAML before parsing, so they shape the base.
Overrides are the installer's, and they apply on top of the base. The two
overlap only on scalars: an author's `model: ${{ vars.MODEL }}` and an
override's `set: {model}` both decide the model, and the override wins. Lists
never overlap, because a variable can't add a list item. The guidance is:
use the variable when the author offers one, and an override for everything
else.

## Sketch

```yaml
spec:
  overrides:
    - namespace: acme
      name: triage-crm
      target: agents/support/triage
      add:
        enabledConnectors: [{connector: acme/crm, operations: [lookup_customer]}]
        systemTools: [codeExecution]
      remove:
        enabledFunctions: [support/escalate-email]
      prependApprovalRules: [{match: "acme_crm_*", action: ask}]
      appendInstructions: |
        Look the customer up in the CRM before answering.
      set:
        model: claude-sonnet-5-5
```

The table is `overrides`, with these columns: `id`, `namespace`, `name`,
`target_kind`, `target_key`, `ops` (JSON), `review` (JSON, nullable),
`user_id`, `managed_by`, `config_name`, `config_checksum`, timestamps.
Uniqueness is on `(namespace, name)`. REST: `/overrides` CRUD, and
`GET /agents/{ns}/{name}` gains `managed_by` and an `overrides` summary,
neither of which `AgentResponse` exposes today.

## Impact

| Component | Change |
|---|---|
| `resources/base.py` | `compose` hook, called after `keep`/`pinned` in `apply` |
| `resources/agents.py` | `compose` (reads base from `source_yaml`), `recompose`, upgrade review |
| `resources/overrides.py` (new) | applier: target checks, whitelist, permissions, lock order |
| `package_service.py` | exclude overrides from `_package_namespaces`; target-in-`requires` and broad-reference checks |
| `config_apply/service.py` | `_users_of` checks composed specs |
| models / migration | `overrides` table; `config_revisions.via_override` |
| `schemas/config.py`, `config_export.py` | `overrides` section |
| console | "Package: x" and "Overridden" badges on the agent list and detail; an override editor in place of Edit on package agents; "Needs review" flag; **Reset to package** (deletes operator overrides, restorable from history) |
| runtime (chat, tools) | none |

## What we'd NOT do

- Merge at read time, or write anything per chat.
- Overrides on other kinds in the first cut. Each later kind gets its own
  whitelist, and `roles` never get one.
- Replace the system prompt, override hooks or schemas, or add wildcards.
- Textual three-way merges.

## Next steps

1. Pure `compose` plus unit tests (whitelist, order, conflict warnings).
2. `overrides` model, migration, applier, REST, history column. Operator
   overrides only.
3. `AgentApplier.compose` and `recompose`, upgrade review, dormant handling,
   `_users_of` fix.
4. Console: badges, override editor, reset, review flag.
5. Package-shipped overrides: the `requires` target rule, the
   `_package_namespaces` exclusion, broad-reference consent, docs.

## Open questions (for Kjeld)

1. **Direct edits of package agents.** Today a REST write detaches the row.
   Should that write be refused (409, "use an override") once overrides
   exist, or always for package-managed agents, keeping detaching as an
   explicit action?
2. **Loosening approvals.** May an override make approvals looser:
   `toolApprovals.default: auto`, or an `auto` rule ahead of the package's
   `ask`? Or may it only make them stricter?
3. **A composed agent that no longer validates after an upgrade.** Should
   the upgrade fail and name the override (proposed, and consistent with
   all-or-nothing), or should it skip that override, mark it dormant and
   install anyway?
4. **Package-shipped overrides in the first release,** or operator overrides
   only (steps 1 to 4) and packages later?
5. **Permission shape.** A new action on the target
   (`sinas.agents/<ns>/<name>.override:all`, proposed), or reuse
   `.update:all`?
6. **Warn about variable overlap?** An override that sets a field the
   package exposes through a variable could be flagged at preview. That
   needs the raw YAML, because `source_yaml` is stored substituted.
