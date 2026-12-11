<template>

  <CrudResourceList

    :items="arrInstances"

    :item-subtitle="(item: any) => [item.arr_type === 'fileflows' ? 'FileFlows' : capitalize(item.arr_type), item.url, roleOf(item)].filter(Boolean).join(' · ')"

    empty-label="Aucune instance configurée."

    add-label="Ajouter"

    @open-modal="openSheet"

    @toggle="toggleArr"

    @remove="removeArr"

    :item-live="(item: any) => connections.rowFor(`arr-${item.id}`)"
    @test="testArr"

  />



  <ConfirmModal v-bind="confirmDialog" @cancel="resolveConfirm(false)" @confirm="resolveConfirm(true)" />

</template>



<script setup lang="ts">

import { useRoute, useRouter } from 'vue-router';

import { ouvrirFiche } from '@/composables/useMediaOverlay';

import { useMutation } from '@tanstack/vue-query';

import { api } from '@/api';

import { success, fail } from '@/settingsForm';

import CrudResourceList from '../CrudResourceList.vue';

import ConfirmModal from '../../ConfirmModal.vue';

import { useConfirm } from '@/composables/useConfirm';

import { useCrudResource } from '@/composables/useCrudResource';
import { useConnectionsStatus } from './connectionsStatus';

const connections = useConnectionsStatus();



function capitalize(value: string): string { return value ? value.charAt(0).toUpperCase() + value.slice(1) : ''; }

/* Mandataire / suiveuse : dit qui lance les recherches quand plusieurs instances partagent un client. */
function roleOf(item: any): string {
  const list = arrInstances.value || [];
  if (item.leader_id != null) return `Suit ${list.find((other: any) => other.id === item.leader_id)?.name ?? 'une autre instance'}`;
  return list.some((other: any) => other.leader_id === item.id) ? 'Mandataire' : '';
}

const { dialog: confirmDialog, askConfirm, resolveConfirm } = useConfirm();

const { items: arrInstances, toggle: toggleArr, remove } = useCrudResource('/api/arr-instances', {

  confirmTitle: 'Supprimer cette instance ?',

});

function removeArr(instance: any): Promise<void> { return remove(instance, askConfirm); }



/* Ajout et modification se font dans la feuille, a leur propre adresse. */

const route = useRoute();

const router = useRouter();

function openSheet(instance?: any): void {

  ouvrirFiche(router, `/settings/resource/arr/${instance?.id ?? 'new'}`, route.fullPath);

}



const testArrMutation = useMutation({

  mutationFn: (instance: any) => api<any>('/api/test/arr-instance', { method: 'POST', body: JSON.stringify({ id: instance.id, url: instance.url, arr_type: instance.arr_type }) }),

  retry: 0,

});



async function testArr(instance: any): Promise<void> {

  try {

    const data = await testArrMutation.mutateAsync(instance);

    success(data.message || 'Instance joignable.');

  } catch (e) { fail(e); }

}



</script>

