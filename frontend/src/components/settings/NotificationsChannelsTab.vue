<template>
  <ConfigureTemplate :sections="sections" v-bind="page.bind.value" @save="page.save" @cancel="page.cancel">
    <template #section-email>
      <UiCheckboxField v-model="form.email_enabled" label="Activer les emails" />
      <ConfigureField label="Expéditeur" help="Adresse « De : » utilisée pour tous les emails envoyés par Watchdeck." for-id="smtp-from">
        <input id="smtp-from" v-model="form.smtp_from" type="email">
      </ConfigureField>
      <ConfigureField label="Email administrateur" help="Destinataire des alertes techniques (imports bloqués, échecs), distinct des notifications envoyées aux utilisateurs." for-id="admin-email">
        <input id="admin-email" v-model="form.admin_notification_email">
      </ConfigureField>
      <UiCheckboxField v-model="form.notify_import_blocked" label="Alerter l'administrateur en cas d'import Sonarr bloqué" hint="Distinct d'un échec de transmission. Se déclenche souvent avec les épisodes « TBA » : désactivez si trop fréquent." />
      <p class="check-hint">L'adresse publique des liens dans les emails se règle dans <RouterLink to="/settings/security">Sécurité &amp; API</RouterLink>.</p>
      <ConfigureTest label="Envoyer un email de test" :testing="testingKey === 'email'" @test="testSmtp" />
    </template>

    <template v-for="channel in channels" :key="channel.key" #[`section-${channel.key}`]>
      <NotificationChannelForm :channel="channel" :testing="testingKey === channel.key" @test="testChannel(channel.key)" />
    </template>

    <template #section-providers><EmailProvidersList/></template>
  </ConfigureTemplate>
</template>
<script setup lang="ts">
import UiCheckboxField from '@/components/ui/UiCheckboxField.vue';
import { RouterLink } from 'vue-router';
import { Bell, Mail, Megaphone, MessageSquare, Send, Server } from '@lucide/vue';
import { computed, ref } from 'vue';
import { api } from '@/api';
import { form, success, fail, testSaved, save } from '@/settingsForm';
import ConfigureTemplate from '@/components/templates/ConfigureTemplate.vue';
import ConfigureField from '@/components/templates/configure/ConfigureField.vue';
import ConfigureTest from '@/components/templates/configure/ConfigureTest.vue';
import NotificationChannelForm from './NotificationChannelForm.vue';
import { useSettingsPage } from '@/composables/useSettingsPage';
import EmailProvidersList from './EmailProvidersList.vue';
import { useQuery, useQueryClient } from '@tanstack/vue-query';
import { channelState, type LastSend } from './channelLastSend';

/* Dernier envoi de chaque canal : la ligne dit si le canal fonctionne vraiment. */
const queryClient = useQueryClient();
const lastQuery = useQuery({
  queryKey: ['settings', 'notification-channels-last'],
  queryFn: () => api<Record<string, LastSend | null>>('/api/notifications/channels/last'),
  staleTime: 30_000,
});
const stateOf = (key: string) => channelState(Boolean(form[`${key}_enabled`]), lastQuery.data.value?.[key]);
const refreshLast = () => queryClient.invalidateQueries({ queryKey: ['settings', 'notification-channels-last'] });
/* Le resultat d'un test passe par une notification : la section n'affiche que « en cours ». */
const testingKey = ref('');
async function testChannel(key: string): Promise<void> {
  testingKey.value = key;
  try {
    await testSaved(`/api/test/${key}`);
  } finally {
    testingKey.value = '';
  }
  void refreshLast();
}

const channels = [
  { key: 'discord', label: 'Discord', icon: MessageSquare, subtitle: 'Un salon Discord, via un webhook', keywords: 'webhook salon' },
  { key: 'telegram', label: 'Telegram', icon: Send, subtitle: 'Un bot Telegram vers un salon ou canal', keywords: 'bot token chat id' },
  { key: 'ntfy', label: 'ntfy', icon: Bell, subtitle: 'Notifications push via ntfy.sh ou votre instance', keywords: 'push url topic token' },
  { key: 'gotify', label: 'Gotify', icon: Megaphone, subtitle: 'Notifications push via votre serveur Gotify', keywords: 'push url token' },
];

async function testSmtp(): Promise<void> {
  testingKey.value = 'email';
  try {
    await save();
    const recipient = prompt('Adresse de test', form.admin_notification_email || form.smtp_from);
    if (!recipient) return;
    try {
      const data = await api('/api/test/smtp', { method: 'POST', body: JSON.stringify({ recipient }) });
      success(data.message || 'Email envoyé.');
    } catch (e) { fail(e); }
  } finally {
    testingKey.value = '';
  }
  void refreshLast();
}

const page = useSettingsPage();
/* Une section par canal : son etat (d'apres le dernier envoi) dit s'il fonctionne vraiment. */
function describe(key: string, base: string): string {
  const state = stateOf(key);
  return [state.text, state.status === 'error' ? state.detail : [base, state.detail].filter(Boolean).join(' · ')].filter(Boolean).join(' — ');
}
const sections = computed(() => [
  { key: 'email', title: 'Email', description: describe('email', form.smtp_from ? `Depuis ${form.smtp_from}` : 'Notifications par email (demandes, disponibilité, échecs)'), icon: Mail, keywords: ['smtp', 'expéditeur', 'administrateur', 'import bloqué'] },
  ...channels.map((channel) => ({ key: channel.key, title: channel.label, description: describe(channel.key, channel.subtitle), icon: channel.icon, keywords: channel.keywords.split(' ') })),
  { key: 'providers', title: 'Fournisseurs d\'envoi d\'email', description: 'Plusieurs fournisseurs peuvent être actifs : en cas d\'échec, l\'envoi bascule sur le suivant, dans l\'ordre de la liste.', icon: Server, keywords: ['smtp', 'gmail', 'oauth', 'bascule'] },
]);
</script>
