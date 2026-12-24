import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Info, Package, Unlink } from 'lucide-react';
import { apiClient, getApiErrorMessage } from '../../lib/api';
import { useToast } from '../../lib/toast-context';
import {
  detachConfirmMessage,
  detachedNote,
  packageOf,
  packageOwnedHint,
  type OwnedRow,
} from '../../lib/packageOwnership';

interface Props {
  row: OwnedRow | null | undefined;
  /** The resource kind as change history names it (agents, functions, databaseTriggers, ...). */
  kind: string;
  /** Its key: namespace/name, or the name (a webhook: its path). */
  resourceKey: string;
  /** "agent", "function", ...: used in the confirmation. */
  label: string;
  className?: string;
  /** In a list row: a small package badge with a Detach button, nothing for
   * a manual resource. */
  compact?: boolean;
  /** The kind can be adapted with an overlay (agents): the hint says so. */
  adaptable?: boolean;
}

/** On a resource a package owns: why it is read-only here, and a Detach
 * action (with a confirmation). On one detached earlier: a short note. */
export function PackageOwnership({ row, kind, resourceKey, label, className = '', compact = false, adaptable = false }: Props) {
  const queryClient = useQueryClient();
  const { showError, showSuccess } = useToast();
  const install = packageOf(row);
  const detach = useMutation({
    mutationFn: () => apiClient.detachFromPackage(install!, kind, resourceKey),
    onSuccess: () => {
      // Every view of it (list, detail, history) now shows a manual resource.
      queryClient.invalidateQueries();
      showSuccess(`Detached from package "${install}"`);
    },
    onError: (error: unknown) => {
      showError(getApiErrorMessage(error, 'Detach failed'));
    },
  });

  const onDetach = () => {
    if (install && confirm(detachConfirmMessage(label, resourceKey, install))) detach.mutate();
  };

  if (compact) {
    if (!install) return null;
    return (
      <span className={`inline-flex items-center gap-1 ${className}`}>
        <span
          className="inline-flex items-center gap-1 px-2 py-0.5 text-xs bg-surface-2 text-gray-400 rounded"
          title={packageOwnedHint(install, { adaptable })}
        >
          <Package className="w-3 h-3" />
          {install}
        </span>
        <button
          type="button"
          onClick={onDetach}
          disabled={detach.isPending}
          className="p-1 text-gray-500 hover:text-primary-400 hover:bg-hover-strong rounded transition-colors"
          title="Detach from package"
        >
          <Unlink className="w-3.5 h-3.5" />
        </button>
      </span>
    );
  }

  if (!install) {
    const note = detachedNote(row?.detached_from);
    if (!note) return null;
    return (
      <div className={`p-3 bg-surface-1 border border-line-soft rounded-lg text-sm text-gray-400 flex items-start gap-2 ${className}`}>
        <Info className="w-4 h-4 flex-shrink-0 mt-0.5" />
        <span>{note} It is managed by hand now.</span>
      </div>
    );
  }

  return (
    <div className={`p-3 bg-surface-1 border border-line-soft rounded-lg text-sm text-gray-300 flex items-center gap-3 ${className}`}>
      <Package className="w-4 h-4 flex-shrink-0 text-primary-400" />
      <span className="flex-1">{packageOwnedHint(install, { adaptable })}</span>
      <button
        type="button"
        onClick={onDetach}
        disabled={detach.isPending}
        className="btn btn-secondary inline-flex items-center gap-1.5 text-xs px-2.5 py-1 flex-shrink-0"
      >
        <Unlink className="w-3.5 h-3.5" />
        {detach.isPending ? 'Detaching...' : 'Detach from package'}
      </button>
    </div>
  );
}
