<template>
  <UiCheckboxField v-model="form[`${channel.key}_enabled`]" :label="`Activer ${channel.label}`" />
  <template v-if="channel.key==='discord'">
    <ConfigureField label="Webhook" help="Sur le serveur Discord : Paramètres du salon → Intégrations → Webhooks → Nouveau webhook → Copier l'URL." for-id="discord-webhook">
      <input id="discord-webhook" v-model="form.discord_webhook_url" type="password" placeholder="Laisser vide pour conserver">
    </ConfigureField>
  </template>
  <template v-else-if="channel.key==='telegram'">
    <ConfigureField label="Token bot" help="Créez un bot avec @BotFather sur Telegram, qui vous donne ce token." for-id="telegram-token">
      <input id="telegram-token" v-model="form.telegram_bot_token" type="password">
    </ConfigureField>
    <ConfigureField label="Chat ID" help="Identifiant numérique du salon ou canal à notifier : envoyez un message au bot puis récupérez-le avec @userinfobot ou l'API Telegram." for-id="telegram-chat">
      <input id="telegram-chat" v-model="form.telegram_chat_id">
    </ConfigureField>
  </template>
  <template v-else-if="channel.key==='ntfy'">
    <ConfigureField label="URL" help="Serveur ntfy, ex. https://ntfy.sh (public) ou l'adresse de votre instance auto-hébergée." for-id="ntfy-url">
      <input id="ntfy-url" v-model="form.ntfy_url">
    </ConfigureField>
    <ConfigureField label="Topic" help="Nom du canal ntfy auquel s'abonner dans l'application pour recevoir ces notifications." for-id="ntfy-topic">
      <input id="ntfy-topic" v-model="form.ntfy_topic">
    </ConfigureField>
    <ConfigureField label="Token" help="Uniquement si le topic est protégé par un token d'accès ntfy." for-id="ntfy-token">
      <input id="ntfy-token" v-model="form.ntfy_token" type="password">
    </ConfigureField>
  </template>
  <template v-else>
    <ConfigureField label="URL" help="Adresse de votre serveur Gotify." for-id="gotify-url">
      <input id="gotify-url" v-model="form.gotify_url">
    </ConfigureField>
    <ConfigureField label="Token" help="Token d'application, créé dans Gotify sous Apps → Create Application." for-id="gotify-token">
      <input id="gotify-token" v-model="form.gotify_token" type="password">
    </ConfigureField>
  </template>
  <ConfigureTest :testing="testing" label="Envoyer un test" @test="emit('test')" />
</template>

<script setup lang="ts">
import UiCheckboxField from '@/components/ui/UiCheckboxField.vue';
import ConfigureField from '@/components/templates/configure/ConfigureField.vue';
import ConfigureTest from '@/components/templates/configure/ConfigureTest.vue';
import { form } from '@/settingsForm';

defineProps<{
  channel: { key: string; label: string };
  testing: boolean;
}>();
const emit = defineEmits<{ test: [] }>();
</script>
