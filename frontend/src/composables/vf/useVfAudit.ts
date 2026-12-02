import { computed, ref, watch } from 'vue';
import { refDebounced } from '@vueuse/core';
import { useQuery, useQueryClient } from '@tanstack/vue-query';
import { api } from '@/api';
import { humanizeError } from '@/utils/apiError';
import { canFixStreams } from '@/utils/vfUpgradeLabels';
import type { AuditCounts, AuditItem, Notify, StreamsFixPatch } from './types';

const emptyCounts = (): AuditCounts => ({
  total: 0,
  audio_secondary: 0,
  sub_fr_not_default: 0,
  forced_sub_not_default: 0,
  partial_vf: 0,
});

/** Anomalies que l'alignement des pistes corrige : elles disparaissent apres coup. */
const FIXED_BY_ALIGNMENT = ['audio_secondary', 'forced_sub_not_default', 'sub_fr_not_default'];

interface AuditResponse { items?: AuditItem[]; counts?: AuditCounts; limit?: number; offset?: number; has_more?: boolean }
interface AuditFilters { query?: string; mediaType?: string }

const AUDIT_PAGE = 100;


export const VF_AUDIT_KEY = ['vf-upgrades', 'audit'] as const;

function countsOf(items: readonly AuditItem[]): AuditCounts {
  const next = emptyCounts();
  for (const item of items) {
    next.total++;
    for (const issue of item.issues || []) {
      if (next[issue] !== undefined) next[issue]++;
    }
  }
  return next;
}

/** Les compteurs serveur portent sur tout l'audit. Une correction locale les décrémente
 *  au lieu de les recalculer sur la seule page chargée. */
function adjustCounts(counts: AuditCounts, before: readonly AuditItem[], after: readonly AuditItem[]): AuditCounts {
  const next = { ...counts };
  const afterById = new Map(after.map((item) => [item.id, item]));
  for (const item of before) {
    const updated = afterById.get(item.id);
    if (!updated) continue;
    const previous = new Set(item.issues || []);
    const current = new Set(updated.issues || []);
    if (previous.size && current.size === 0) next.total = Math.max(0, next.total - 1);
    for (const issue of previous) {
      if (!current.has(issue) && next[issue] !== undefined) next[issue] = Math.max(0, next[issue] - 1);
    }
  }
  return next;
}

/** Copie corrigee d'un media : l'element du cache n'est jamais modifie en place. */
function fixedItem(item: AuditItem, patch: StreamsFixPatch): AuditItem {
  const target = { ...item };
  if (patch.has_vf !== undefined) target.has_vf = patch.has_vf;
  if (patch.fr_is_default !== undefined) target.fr_is_default = patch.fr_is_default;
  else if (target.has_vf) target.fr_is_default = true;

  if (patch.forced_fr_status !== undefined) target.forced_fr_status = patch.forced_fr_status;
  else if (target.forced_fr_status === 'not_default') target.forced_fr_status = 'ok';

  if (patch.sub_fr_status !== undefined) target.sub_fr_status = patch.sub_fr_status;
  else if (target.sub_fr_status === 'not_default') target.sub_fr_status = 'ok';
  else if (target.sub_fr_status === 'forced_not_default') target.sub_fr_status = 'forced_default';

  target.issues = (target.issues || []).filter((issue) => !FIXED_BY_ALIGNMENT.includes(issue));
  return target;
}

/**
 * Audit des pistes Plex (onglet « Alignement des pistes »).
 *
 * Une projection de disponibilité est relue après correction, pour garder son état
 * cohérent avec le serveur. Les anciennes réponses restent corrigées par copie.
 * L'audit vit dans le cache partagé TanStack Query (`VF_AUDIT_KEY`).
 */
export function useVfAudit(notify: Notify, filters?: () => AuditFilters) {
  const queryClient = useQueryClient();
  const requestedQuery = computed(() => (filters?.().query || '').trim());
  const requestedType = computed(() => filters?.().mediaType || '');
  const debouncedQuery = refDebounced(requestedQuery, 300);
  const queryKey = computed(() => (
    debouncedQuery.value || requestedType.value
      ? [...VF_AUDIT_KEY, debouncedQuery.value, requestedType.value]
      : VF_AUDIT_KEY
  ));
  function auditPath(offset: number): string {
    const params = new URLSearchParams({ limit: String(AUDIT_PAGE), offset: String(offset) });
    if (debouncedQuery.value) params.set('query', debouncedQuery.value);
    if (requestedType.value) params.set('media_type', requestedType.value);
    return `/api/vf-upgrades/audit?${params}`;
  }
  const auditQuery = useQuery({
    queryKey,
    queryFn: ({ signal }) => api<AuditResponse>(auditPath(0), { signal }),
  });
  watch(auditQuery.error, (e) => { if (e) notify(humanizeError(e), 'error'); });
  const items = computed<AuditItem[]>(() => auditQuery.data.value?.items || []);
  const counts = computed<AuditCounts>(() => ({ ...emptyCounts(), ...auditQuery.data.value?.counts }));
  const hasMore = computed(() => Boolean(auditQuery.data.value?.has_more));
  const loadingMore = ref(false);
  /** Premier chargement seulement : une relecture laisse l'audit affiche. */
  const loading = computed(() => auditQuery.isPending.value && auditQuery.isFetching.value);
  const fixingAll = ref(false);

  const totalCount = computed(() => counts.value.total || items.value.length || 0);
  const eligibleFixCount = computed(() => items.value.filter((item) => canFixStreams(item)).length);

  /** Relit l'audit ; un echec est signale par `notify`, jamais leve. */
  async function load(_options: { silent?: boolean } = {}): Promise<void> {
    await auditQuery.refetch();
  }

  /** Corrige des medias dans le cache et recalcule les compteurs. */
  function applyFixes(ids: readonly number[], patch: StreamsFixPatch = {}): void {
    const wanted = new Set(ids);
    const current = queryClient.getQueryData<AuditResponse>(queryKey.value);
    if (current?.items?.some(item => wanted.has(item.id) && (item.availability || item.problems))) {
      void queryClient.invalidateQueries({ queryKey: VF_AUDIT_KEY });
      return;
    }
    queryClient.setQueryData<AuditResponse>(queryKey.value, (data) => {
      if (!data?.items?.some((item) => wanted.has(item.id))) return data;
      const next = data.items.map((item) => (wanted.has(item.id) ? fixedItem(item, patch) : item));
      return { ...data, items: next, counts: data.counts ? adjustCounts(data.counts, data.items, next) : countsOf(next) };
    });
  }

  async function loadMore(): Promise<void> {
    const data = queryClient.getQueryData<AuditResponse>(queryKey.value);
    if (!data?.has_more || loadingMore.value) return;
    loadingMore.value = true;
    try {
      const start = (data.offset || 0) + (data.limit || AUDIT_PAGE);
      const next = await api<AuditResponse>(auditPath(start));
      queryClient.setQueryData<AuditResponse>(queryKey.value, {
        ...next,
        items: [...(data.items || []), ...(next.items || [])],
        counts: next.counts || data.counts,
        offset: data.offset || 0,
        limit: start + (next.limit || AUDIT_PAGE) - (data.offset || 0),
      });
    } catch (e) {
      notify(humanizeError(e), 'error');
    } finally {
      loadingMore.value = false;
    }
  }

  function applyStreamsFixInPlace(itemId: number, patch: StreamsFixPatch = {}): void {
    applyFixes([itemId], patch);
  }

  /** Aligne d'un coup les medias alignables parmi `source` -- ceux affiches, filtres
   *  compris : « Tout aligner » ne touche jamais un media masque par un filtre. */
  async function fixAll(source: readonly AuditItem[] = items.value): Promise<void> {
    const eligible = source.filter((item) => canFixStreams(item));
    if (!eligible.length) return;
    fixingAll.value = true;
    try {
      const itemIds = eligible.map((item) => item.id);
      const res = await api<{ processed_items?: number }>('/api/vf-upgrades/audit/fix-streams-batch', {
        method: 'POST',
        body: JSON.stringify({ item_ids: itemIds }),
      });
      notify(`${res.processed_items || 0} média(s) réaligné(s) sur Plex.`);
      applyFixes(itemIds);
    } catch (e) {
      notify(humanizeError(e), 'error');
    } finally {
      fixingAll.value = false;
    }
  }

  /** Lance la recherche de sous-titres francais d'un media ; le resultat est annonce par `notify`. */
  async function searchSubtitles(item: AuditItem): Promise<void> {
    try {
      const result = await api<{ message?: string }>(`/api/subtitles/library/${item.id}/search`, { method: 'POST', body: '{}' });
      notify(`${item.title || 'Sous-titres'} : ${result.message || 'recherche lancée.'}`);
    } catch (e) {
      notify(`${item.title || 'Sous-titres'} : ${humanizeError(e)}`, 'error');
    }
  }

  return {
    items, counts, loading, loadingMore, hasMore, fixingAll, totalCount, eligibleFixCount,
    load, loadMore, applyStreamsFixInPlace, fixAll, searchSubtitles,
  };
}
