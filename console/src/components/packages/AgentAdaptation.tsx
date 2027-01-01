import { useEffect, useState, type ReactNode } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Layers, Lock, Pencil, Plus, RotateCcw, X } from 'lucide-react';
import { apiClient } from '../../lib/api';
import { useToast } from '../../lib/toast-context';
import { packageOf } from '../../lib/packageOwnership';
import {
  LIST_FIELDS,
  SET_FIELDS,
  allLocked,
  clearField,
  draftFromOperations,
  entryText,
  layerRows,
  lockedInUse,
  lockedReason,
  newAddEntry,
  operationText,
  operationsFromDraft,
  overlayField,
  overlayPayload,
  overlayStatusInfo,
  refOf,
  serverErrors,
  valueText,
  type AddEntry,
  type OverlayDraft,
  type OverlayTargetInfo,
  type StatusTone,
} from '../../lib/overlays';

const TONE: Record<StatusTone, string> = {
  ok: 'bg-green-900/30 text-green-400',
  warn: 'bg-yellow-900/30 text-yellow-400',
  error: 'bg-red-900/30 text-red-400',
  muted: 'bg-surface-2 text-gray-400',
};

export function OverlayStatusBadge({ status }: { status: string }) {
  const info = overlayStatusInfo(status);
  return (
    <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${TONE[info.tone]}`} title={info.help}>
      {info.label}
    </span>
  );
}

interface Props {
  agent: { namespace: string; name: string; managed_by?: string | null };
  /** References that exist, per list field (suggestions while typing). */
  suggestions: Record<string, string[]>;
  /** Operation names, per connector reference. */
  connectorOperations: Record<string, string[]>;
  /** Names of the LLM providers that are switched on. */
  providers: string[];
}

/** On an agent a package installed: adapt it for the organization with an
 * overlay (Adapt), see what the package and the overlay each set (Layers),
 * or go back to the package's version (Reset to package). */
export function AgentAdaptation({ agent, suggestions, connectorOperations, providers }: Props) {
  const queryClient = useQueryClient();
  const { showError, showSuccess } = useToast();
  const install = packageOf(agent);
  const key = `${agent.namespace}/${agent.name}`;
  const [mode, setMode] = useState<'closed' | 'edit' | 'layers'>('closed');

  const { data: info, error: infoError } = useQuery({
    queryKey: ['overlay-target', install, key],
    queryFn: () => apiClient.getOverlayTarget(install!, key),
    enabled: !!install,
    retry: false,
  });
  const overlayId = info?.overlay_id ?? null;
  const { data: overlay } = useQuery({
    queryKey: ['overlay', overlayId],
    queryFn: () => apiClient.getOverlay(overlayId!),
    enabled: !!overlayId,
  });

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['overlay-target', install, key] });
    queryClient.invalidateQueries({ queryKey: ['overlay'] });
    queryClient.invalidateQueries({ queryKey: ['agent', agent.namespace, agent.name] });
    queryClient.invalidateQueries({ queryKey: ['agents'] });
    queryClient.invalidateQueries({ queryKey: ['config-history'] });
  };

  const reset = useMutation({
    mutationFn: () => apiClient.deleteOverlay(overlayId!),
    onSuccess: () => {
      refresh();
      setMode('closed');
      showSuccess(`Agent "${key}" is back to the package's version`);
    },
    onError: (e: any) => showError(e?.message || 'Reset failed'),
  });

  if (!install) return null;
  if (infoError) {
    // No adapt or read permission on this agent's layers: nothing to show.
    return null;
  }

  const locked = allLocked(info);
  const onReset = () => {
    if (
      confirm(
        `Reset agent "${key}" to package "${install}"?\n\n` +
          `Your organization's adaptation is removed and the agent goes back to the package's version now. ` +
          `You can restore the adaptation from change history.`,
      )
    ) {
      reset.mutate();
    }
  };

  return (
    <div className="card space-y-4">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div className="min-w-0">
          <h2 className="text-lg font-semibold text-gray-100 flex items-center gap-2">
            Adapted for your organization
            {overlay && <OverlayStatusBadge status={overlay.status} />}
          </h2>
          <p className="text-sm text-gray-400 mt-1">
            {overlay
              ? 'Your changes are layered over the package\'s version and kept when the package updates.'
              : `Add your own tools, instructions or model, or make it stricter. Your changes are kept when package "${install}" updates.`}
          </p>
          {overlay && overlay.status !== 'applied' && (
            <p className="text-sm text-gray-400 mt-1">
              {overlayStatusInfo(overlay.status).help}
              {overlay.status_reason && <span className="block text-xs text-gray-500 mt-0.5">{overlay.status_reason}</span>}
            </p>
          )}
          {locked && (
            <p className="text-sm text-gray-500 mt-1 flex items-center gap-1.5">
              <Lock className="w-3.5 h-3.5" /> Package "{install}" doesn't let this agent be adapted.
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 flex-shrink-0 max-w-full">
          <button
            type="button"
            onClick={() => setMode(mode === 'layers' ? 'closed' : 'layers')}
            disabled={!info}
            className="btn btn-secondary inline-flex items-center gap-1.5 text-sm disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <Layers className="w-4 h-4" />
            {mode === 'layers' ? 'Hide layers' : 'Layers'}
          </button>
          <button
            type="button"
            onClick={() => setMode(mode === 'edit' ? 'closed' : 'edit')}
            disabled={!info || (locked && !overlay) || (!!overlayId && !overlay)}
            className="btn btn-primary inline-flex items-center gap-1.5 text-sm disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <Pencil className="w-4 h-4" />
            {overlay ? 'Edit adaptation' : 'Adapt'}
          </button>
          {overlay && (
            <button
              type="button"
              onClick={onReset}
              disabled={reset.isPending}
              className="btn btn-secondary inline-flex items-center gap-1.5 text-sm disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <RotateCcw className="w-4 h-4" />
              {reset.isPending ? 'Resetting...' : 'Reset to package'}
            </button>
          )}
        </div>
      </div>

      {mode === 'layers' && info && <LayersView info={info} operations={overlay?.operations} install={install} />}

      {mode === 'edit' && info && (
        <OverlayEditor
          key={overlay?.id ?? 'new'}
          info={info}
          install={install}
          overlay={overlay ?? null}
          suggestions={suggestions}
          connectorOperations={connectorOperations}
          providers={providers}
          onCancel={() => setMode('closed')}
          onSaved={() => {
            refresh();
            setMode('closed');
            showSuccess(`Saved the adaptation of "${key}"`);
          }}
        />
      )}
    </div>
  );
}

// ------------------------------------------------------------ layers

function LayersView({ info, operations, install }: { info: OverlayTargetInfo; operations: any; install: string }) {
  const rows = layerRows(info, operations);
  return (
    <div className="border border-line-soft rounded-lg overflow-x-auto">
      <p className="text-xs text-gray-500 px-3 pt-3">
        Package <span className="font-mono">{install}</span>
        {info.package_version && <> {info.package_version}</>}, your organization's changes, and what the agent runs with now.
      </p>
      {rows.length === 0 ? (
        <p className="text-sm text-gray-400 p-3">Nothing to show.</p>
      ) : (
        <table className="w-full text-sm mt-2">
          <thead>
            <tr className="text-left text-xs text-gray-500 border-b border-line-soft">
              <th className="px-3 py-2 font-medium">Field</th>
              <th className="px-3 py-2 font-medium">Package</th>
              <th className="px-3 py-2 font-medium">Your organization</th>
              <th className="px-3 py-2 font-medium">In effect</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.field} className="border-b border-line-soft last:border-0 align-top">
                <td className="px-3 py-2 text-gray-300 whitespace-nowrap">
                  <span className="inline-flex items-center gap-1">
                    {r.label}
                    {r.locked && (
                      <span title={lockedReason(r.name, info.locked, install) ?? undefined}>
                        <Lock className="w-3 h-3 text-gray-500" />
                      </span>
                    )}
                  </span>
                </td>
                <td className="px-3 py-2"><Value text={r.packageValue} /></td>
                <td className="px-3 py-2">{r.overlay ? <Value text={r.overlay} /> : <span className="text-gray-600">—</span>}</td>
                <td className={`px-3 py-2 ${r.changed ? 'bg-primary-900/10' : ''}`}><Value text={r.effectiveValue} strong={r.changed} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function Value({ text, strong = false }: { text: string; strong?: boolean }) {
  return (
    <div className={`whitespace-pre-wrap break-words max-h-40 overflow-y-auto text-xs font-mono ${strong ? 'text-gray-100' : 'text-gray-400'}`}>
      {text}
    </div>
  );
}

// ------------------------------------------------------------ the editor

interface EditorProps {
  info: OverlayTargetInfo;
  install: string;
  overlay: { id: string; operations: any; description: string | null } | null;
  suggestions: Record<string, string[]>;
  connectorOperations: Record<string, string[]>;
  providers: string[];
  onCancel: () => void;
  onSaved: () => void;
}

function OverlayEditor({ info, install, overlay, suggestions, connectorOperations, providers, onCancel, onSaved }: EditorProps) {
  const [draft, setDraft] = useState<OverlayDraft>(() => draftFromOperations(overlay?.operations, overlay?.description));
  const [serverError, setServerError] = useState<{ general: string[]; byField: Record<string, string[]> } | null>(null);
  const { operations, errors } = operationsFromDraft(draft);
  const base = info.base ?? {};

  // A change clears what the server said about the previous attempt.
  useEffect(() => setServerError(null), [draft]);

  const save = useMutation({
    mutationFn: () =>
      overlay
        ? apiClient.updateOverlay(overlay.id, overlayPayload(draft, operations))
        : apiClient.createOverlay(overlayPayload(draft, operations, info.target)),
    onSuccess: onSaved,
    onError: (e: any) => {
      const detail = e?.response?.data?.detail ?? e?.message ?? 'Save failed';
      setServerError(serverErrors(detail, info.target.key));
    },
  });

  const nothing = Object.keys(operations).length === 0;
  const invalid = Object.keys(errors).length > 0;
  const fieldErrors = (name: string): string[] => [
    ...(errors[name] ? [errors[name]] : []),
    ...(serverError?.byField[name] ?? []),
  ];
  const lockOf = (name: string) => lockedReason(name, info.locked, install);
  const update = (patch: Partial<OverlayDraft>) => setDraft((d) => ({ ...d, ...patch }));
  // Changes to fields a package update locked since: shown, not editable,
  // and removable one by one (the server refuses a save that keeps them).
  const blocked = lockedInUse(operations, info.locked);
  const lockedChange = (name: string) => {
    const f = overlayField(name);
    if (!f || !blocked.includes(name)) return {};
    return {
      inUse: operationText(f.field, operations[f.field]) ?? 'changed',
      onRemove: () => setDraft((d) => clearField(d, name)),
    };
  };

  return (
    <form
      className="space-y-5 border-t border-line-soft pt-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (!invalid && !nothing && blocked.length === 0) save.mutate();
      }}
    >
      {!info.owned_by_package && (
        <p className="text-sm text-yellow-400">
          This agent isn't the package's right now, so the adaptation is saved but doesn't apply until it is.
        </p>
      )}

      <Section title="Tools" help="Add your own tools, or remove ones the package gives the agent. Tools the package adds later still arrive.">
        {LIST_FIELDS.map((f) => {
          const baseEntries: any[] = base[f.field] ?? [];
          const list = draft.lists[f.field];
          const open = baseEntries.length > 0 || list.add.length > 0 || list.remove.length > 0;
          return (
            <FieldBlock key={f.field} name={f.name} label={f.label} lock={lockOf(f.name)} {...lockedChange(f.name)} errors={fieldErrors(f.name)} collapsible open={open}>
              <ListEditor
                field={f.field}
                baseEntries={baseEntries}
                value={list}
                suggestions={suggestions[f.field] ?? []}
                connectorOperations={connectorOperations}
                onChange={(next) => update({ lists: { ...draft.lists, [f.field]: next } })}
              />
            </FieldBlock>
          );
        })}
      </Section>

      <Section title="Instructions">
        <FieldBlock name="systemPrompt" label="Added after the package's instructions" lock={lockOf('systemPrompt')} {...lockedChange('systemPrompt')} errors={fieldErrors('systemPrompt')}>
          {base.system_prompt && (
            <details className="text-xs text-gray-500 mb-2">
              <summary className="cursor-pointer">The package's instructions</summary>
              <div className="whitespace-pre-wrap font-mono mt-1 max-h-48 overflow-y-auto">{base.system_prompt}</div>
            </details>
          )}
          <textarea
            value={draft.append}
            onChange={(e) => update({ append: e.target.value })}
            rows={4}
            placeholder="For example: answer in Dutch."
            className="input w-full text-sm"
          />
        </FieldBlock>
      </Section>

      <Section title="Model" help="Your value wins, also when the package changes its own later.">
        {SET_FIELDS.map((f) => {
          const s = draft.sets[f.field];
          const setOn = (on: boolean) => update({ sets: { ...draft.sets, [f.field]: { ...s, on } } });
          const setVal = (value: string) => update({ sets: { ...draft.sets, [f.field]: { ...s, value } } });
          return (
            <FieldBlock key={f.field} name={f.name} label={f.label} lock={lockOf(f.name)} {...lockedChange(f.name)} errors={fieldErrors(f.name)}>
              <div className="flex items-start gap-3">
                <label className="flex items-center gap-2 text-sm text-gray-300 pt-2 whitespace-nowrap">
                  <input type="checkbox" checked={s.on} onChange={(e) => setOn(e.target.checked)} className="w-4 h-4 rounded border-line" />
                  Set
                </label>
                <div className="flex-1 min-w-0">
                  {f.field === 'llm_provider_name' ? (
                    <select value={s.value} disabled={!s.on} onChange={(e) => setVal(e.target.value)} className="input w-full text-sm">
                      <option value="">The default provider</option>
                      {[...new Set([...providers, ...(s.value ? [s.value] : [])])].map((p) => (
                        <option key={p} value={p}>{p}</option>
                      ))}
                    </select>
                  ) : f.field === 'provider_overrides' ? (
                    <textarea
                      value={s.value}
                      disabled={!s.on}
                      onChange={(e) => setVal(e.target.value)}
                      rows={3}
                      placeholder='{"reasoning_effort": "low"}'
                      className="input w-full text-sm font-mono"
                    />
                  ) : (
                    <input
                      type={f.field === 'model' ? 'text' : 'number'}
                      step={f.field === 'temperature' ? 'any' : '1'}
                      value={s.value}
                      disabled={!s.on}
                      onChange={(e) => setVal(e.target.value)}
                      placeholder="Empty: the default"
                      className="input w-full text-sm"
                    />
                  )}
                  <p className="text-xs text-gray-500 mt-1">Package: {valueText(f.field, base[f.field])}</p>
                </div>
              </div>
            </FieldBlock>
          );
        })}
      </Section>

      <Section title="Platform tools" help="You can switch off platform tools the package turns on, not switch new ones on.">
        <FieldBlock name="systemTools" label="Switch off" lock={lockOf('systemTools')} {...lockedChange('systemTools')} errors={fieldErrors('systemTools')}>
          {(() => {
            const names: string[] = [
              ...new Set([
                ...((base.system_tools ?? []) as any[]).map((t) => (typeof t === 'string' ? t : t?.name)).filter(Boolean),
                ...draft.removeTools,
              ]),
            ];
            if (names.length === 0) return <p className="text-sm text-gray-500">The package turns on no platform tools.</p>;
            return (
              <div className="flex flex-wrap gap-x-5 gap-y-2">
                {names.map((n) => (
                  <label key={n} className="flex items-center gap-2 text-sm text-gray-300">
                    <input
                      type="checkbox"
                      checked={draft.removeTools.includes(n)}
                      onChange={(e) =>
                        update({ removeTools: e.target.checked ? [...draft.removeTools, n] : draft.removeTools.filter((x) => x !== n) })
                      }
                      className="w-4 h-4 rounded border-line"
                    />
                    <span className="font-mono">{n}</span>
                  </label>
                ))}
              </div>
            );
          })()}
        </FieldBlock>
      </Section>

      <Section title="Approvals" help="Only stricter: your rules come before the package's and can only ask.">
        <FieldBlock name="toolApprovals" label="Ask before tools run" lock={lockOf('toolApprovals')} {...lockedChange('toolApprovals')} errors={fieldErrors('toolApprovals')}>
          <label className="flex items-center gap-2 text-sm text-gray-300">
            <input
              type="checkbox"
              checked={draft.approvals.askByDefault}
              onChange={(e) => update({ approvals: { ...draft.approvals, askByDefault: e.target.checked } })}
              className="w-4 h-4 rounded border-line"
            />
            Ask before every tool, unless a rule says otherwise
            {base.tool_approvals?.default === 'ask' && <span className="text-xs text-gray-500">(the package already does)</span>}
          </label>
          <p className="text-xs text-gray-500 mt-3 mb-1">Always ask first for tools whose name matches:</p>
          <div className="space-y-2">
            {draft.approvals.rules.map((rule, i) => (
              <div key={i} className="flex items-center gap-2">
                <input
                  type="text"
                  value={rule}
                  onChange={(e) => {
                    const rules = [...draft.approvals.rules];
                    rules[i] = e.target.value;
                    update({ approvals: { ...draft.approvals, rules } });
                  }}
                  placeholder="connector__*__comment-on-issue"
                  className="input flex-1 text-sm font-mono"
                />
                <RemoveButton
                  onClick={() => update({ approvals: { ...draft.approvals, rules: draft.approvals.rules.filter((_, j) => j !== i) } })}
                />
              </div>
            ))}
            <AddButton onClick={() => update({ approvals: { ...draft.approvals, rules: [...draft.approvals.rules, ''] } })}>
              Add a rule
            </AddButton>
          </div>
        </FieldBlock>
      </Section>

      <div>
        <label className="block text-sm font-medium text-gray-300 mb-1">Note (optional)</label>
        <input
          type="text"
          value={draft.description}
          onChange={(e) => update({ description: e.target.value })}
          placeholder="Why the organization adapts this agent"
          className="input w-full text-sm"
        />
      </div>

      {serverError && serverError.general.length > 0 && (
        <div className="p-3 bg-red-900/20 border border-red-900/30 rounded text-sm text-red-400 whitespace-pre-wrap">
          {serverError.general.join('\n')}
        </div>
      )}
      {serverError && serverError.general.length === 0 && (
        <p className="text-sm text-red-400">Not saved: see the fields marked above.</p>
      )}

      <div className="flex items-center justify-end gap-2">
        {blocked.length > 0 && (
          <span className="text-xs text-yellow-400 mr-auto">
            Package "{install}" no longer lets you change {blocked.map((n) => overlayField(n)?.label ?? n).join(', ')}.
            Remove those changes to save the rest.
          </span>
        )}
        {blocked.length === 0 && nothing && (
          <span className="text-xs text-gray-500 mr-auto">
            {overlay ? 'Nothing left to adapt: use Reset to package instead.' : 'Nothing adapted yet.'}
          </span>
        )}
        <button type="button" onClick={onCancel} className="btn btn-secondary text-sm">Cancel</button>
        <button
          type="submit"
          disabled={save.isPending || invalid || nothing || blocked.length > 0}
          className="btn btn-primary text-sm disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {save.isPending ? 'Saving...' : 'Save adaptation'}
        </button>
      </div>
    </form>
  );
}

function Section({ title, help, children }: { title: string; help?: string; children: ReactNode }) {
  return (
    <div className="space-y-3">
      <div>
        <h3 className="text-sm font-semibold text-gray-200">{title}</h3>
        {help && <p className="text-xs text-gray-500">{help}</p>}
      </div>
      {children}
    </div>
  );
}

/** One adaptable field: disabled with the reason when the package locks it,
 * with what was wrong with it underneath. A change the overlay already makes
 * to a field locked since (`inUse`) can still be removed (`onRemove`). */
function FieldBlock({
  name,
  label,
  lock,
  errors,
  collapsible = false,
  open = true,
  inUse,
  onRemove,
  children,
}: {
  name: string;
  label: string;
  lock: string | null;
  errors: string[];
  collapsible?: boolean;
  open?: boolean;
  inUse?: string;
  onRemove?: () => void;
  children: ReactNode;
}) {
  const body = (
    <>
      {lock && (
        <p className="text-xs text-gray-500 flex items-center gap-1.5 mb-2">
          <Lock className="w-3 h-3" /> {lock}
        </p>
      )}
      {lock && inUse && (
        <div className="flex items-start justify-between gap-3 p-2 mb-2 rounded bg-yellow-900/20 border border-yellow-900/30">
          <p className="text-xs text-yellow-400 min-w-0 break-words">
            Your organization's change here is no longer allowed: {inUse}
          </p>
          {onRemove && (
            <button
              type="button"
              onClick={onRemove}
              className="text-xs text-yellow-300 hover:text-yellow-200 underline whitespace-nowrap"
            >
              Remove this change
            </button>
          )}
        </div>
      )}
      <fieldset disabled={!!lock} className={`border-0 p-0 m-0 min-w-0 ${lock ? 'opacity-50' : ''}`}>
        {children}
      </fieldset>
      {errors.map((e, i) => (
        <p key={i} className="text-xs text-red-400 mt-1.5">{e}</p>
      ))}
    </>
  );
  const head = (
    <span className="inline-flex items-center gap-1.5 text-sm font-medium text-gray-300">
      {label}
      {lock && <Lock className="w-3 h-3 text-gray-500" />}
    </span>
  );
  if (collapsible) {
    return (
      <details open={open || errors.length > 0 || !!inUse} className="border border-line-soft rounded-lg" data-field={name}>
        <summary className="cursor-pointer px-3 py-2 hover:bg-hover rounded-lg">{head}</summary>
        <div className="px-3 pb-3">{body}</div>
      </details>
    );
  }
  return (
    <div data-field={name}>
      <div className="mb-1.5">{head}</div>
      {body}
    </div>
  );
}

function ListEditor({
  field,
  baseEntries,
  value,
  suggestions,
  connectorOperations,
  onChange,
}: {
  field: string;
  baseEntries: any[];
  value: { add: AddEntry[]; remove: string[] };
  suggestions: string[];
  connectorOperations: Record<string, string[]>;
  onChange: (next: { add: AddEntry[]; remove: string[] }) => void;
}) {
  const baseRefs = baseEntries.map((e) => refOf(field, e)).filter((r): r is string => !!r);
  // Removals of something the package no longer has stay visible, to tidy up.
  const stale = value.remove.filter((r) => !baseRefs.includes(r));
  const toggleRemove = (ref: string, remove: boolean) =>
    onChange({ ...value, remove: remove ? [...value.remove, ref] : value.remove.filter((r) => r !== ref) });
  const setAdd = (add: AddEntry[]) => onChange({ ...value, add });
  const listId = `overlay-suggest-${field}`;
  const label = overlayField(field)?.label.toLowerCase() ?? field;

  return (
    <div className="space-y-3">
      <div>
        <p className="text-xs text-gray-500 mb-1">From the package (tick to remove):</p>
        {baseEntries.length === 0 && stale.length === 0 ? (
          <p className="text-sm text-gray-500">None.</p>
        ) : (
          <div className="space-y-1">
            {baseEntries.map((e, i) => {
              const ref = refOf(field, e);
              return (
                <label key={`${ref}-${i}`} className="flex items-center gap-2 text-sm text-gray-300">
                  <input
                    type="checkbox"
                    checked={!!ref && value.remove.includes(ref)}
                    disabled={!ref}
                    onChange={(ev) => ref && toggleRemove(ref, ev.target.checked)}
                    className="w-4 h-4 rounded border-line"
                  />
                  <span className={`font-mono ${ref && value.remove.includes(ref) ? 'line-through text-gray-500' : ''}`}>
                    {entryText(field, e)}
                  </span>
                </label>
              );
            })}
            {stale.map((ref) => (
              <label key={`stale-${ref}`} className="flex items-center gap-2 text-sm text-gray-400">
                <input type="checkbox" checked onChange={() => toggleRemove(ref, false)} className="w-4 h-4 rounded border-line" />
                <span className="font-mono line-through">{ref}</span>
                <span className="text-xs text-yellow-400">the package no longer has this</span>
              </label>
            ))}
          </div>
        )}
      </div>

      <div>
        <p className="text-xs text-gray-500 mb-1">Your organization adds:</p>
        <datalist id={listId}>
          {suggestions.map((s) => (
            <option key={s} value={s} />
          ))}
        </datalist>
        <div className="space-y-2">
          {value.add.map((entry, i) => {
            const change = (patch: Partial<AddEntry>) => setAdd(value.add.map((x, j) => (j === i ? { ...x, ...patch } : x)));
            const ops = field === 'enabled_connectors' ? connectorOperations[entry.ref.trim()] : undefined;
            return (
              <div key={i} className="p-2 bg-surface-2 rounded space-y-2">
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    list={listId}
                    value={entry.ref}
                    onChange={(e) => change({ ref: e.target.value })}
                    placeholder="namespace/name"
                    className="input flex-1 text-sm font-mono"
                  />
                  {(field === 'enabled_stores' || field === 'enabled_collections') && (
                    <select
                      value={entry.access}
                      onChange={(e) => change({ access: e.target.value as AddEntry['access'] })}
                      className="input text-sm w-36"
                    >
                      <option value="readonly">Read only</option>
                      <option value="readwrite">Read and write</option>
                    </select>
                  )}
                  {field === 'enabled_skills' && (
                    <label className="flex items-center gap-1.5 text-xs text-gray-400 whitespace-nowrap">
                      <input
                        type="checkbox"
                        checked={entry.preload}
                        onChange={(e) => change({ preload: e.target.checked })}
                        className="w-4 h-4 rounded border-line"
                      />
                      Preload
                    </label>
                  )}
                  <RemoveButton onClick={() => setAdd(value.add.filter((_, j) => j !== i))} />
                </div>
                {(field === 'enabled_connectors' || field === 'enabled_mcp_servers') && (
                  <div>
                    <input
                      type="text"
                      value={entry.detail}
                      onChange={(e) => change({ detail: e.target.value })}
                      placeholder={field === 'enabled_connectors' ? 'Operations, comma-separated (empty: all)' : 'Tool patterns, comma-separated (empty: all)'}
                      className="input w-full text-sm font-mono"
                    />
                    {ops && ops.length > 0 && (
                      <p className="text-xs text-gray-500 mt-1 break-words">Operations: {ops.join(', ')}</p>
                    )}
                  </div>
                )}
              </div>
            );
          })}
          <AddButton onClick={() => setAdd([...value.add, newAddEntry(field)])}>Add {label === 'agents it can call' ? 'an agent' : `to ${label}`}</AddButton>
        </div>
      </div>
    </div>
  );
}

function AddButton({ onClick, children }: { onClick: () => void; children: ReactNode }) {
  return (
    <button type="button" onClick={onClick} className="inline-flex items-center gap-1 text-sm text-primary-400 hover:text-primary-300">
      <Plus className="w-3.5 h-3.5" />
      {children}
    </button>
  );
}

function RemoveButton({ onClick }: { onClick: () => void }) {
  return (
    <button type="button" onClick={onClick} className="p-1 text-gray-500 hover:text-red-400 rounded" title="Remove">
      <X className="w-4 h-4" />
    </button>
  );
}
