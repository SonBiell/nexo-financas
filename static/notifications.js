const expenseType = document.querySelector('#auto-expense-type');
const fuelTypeField = document.querySelector('#fuel-type-field');
const fuelType = document.querySelector('#fuel-type');
const syncFuelField = () => {
  if (!expenseType || !fuelTypeField || !fuelType) return;
  const isFuel = expenseType.value === 'fuel';
  fuelTypeField.hidden = !isFuel;
  fuelType.disabled = !isFuel;
};
expenseType?.addEventListener('change', syncFuelField);
syncFuelField();

document.querySelectorAll('[data-scroll-to]').forEach((button) => {
  button.addEventListener('click', () => {
    document.getElementById(button.dataset.scrollTo)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });
});

const notificationCard = document.querySelector('.notification-card');
const notificationButton = document.querySelector('.notification-toggle');
const notificationFeedback = document.querySelector('.notification-feedback');
const notificationStatus = document.querySelector('.notification-status');

function urlBase64ToUint8Array(value) {
  const padding = '='.repeat((4 - value.length % 4) % 4);
  const base64 = (value + padding).replace(/-/g, '+').replace(/_/g, '/');
  return Uint8Array.from(window.atob(base64), (character) => character.charCodeAt(0));
}

function csrfHeaders() {
  return {
    'Content-Type': 'application/json',
    'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '',
  };
}

function showNotificationState(active) {
  if (!notificationButton || !notificationStatus) return;
  notificationButton.dataset.enabled = String(active);
  notificationButton.textContent = active ? 'Desativar neste dispositivo' : 'Ativar notificações';
  notificationStatus.classList.toggle('is-active', active);
  notificationStatus.querySelector('span').textContent = active
    ? 'Ativas neste dispositivo'
    : 'Desativadas neste dispositivo';
}

async function notificationRegistration() {
  if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
    throw new Error('Este navegador não oferece notificações Web Push.');
  }
  await navigator.serviceWorker.register('/static/service-worker.js');
  return navigator.serviceWorker.ready;
}

async function refreshNotificationState() {
  if (!notificationButton) return;
  try {
    const registration = await notificationRegistration();
    showNotificationState(Boolean(await registration.pushManager.getSubscription()));
  } catch (error) {
    notificationButton.disabled = true;
    if (notificationFeedback) {
      notificationFeedback.textContent = error.message;
      notificationFeedback.classList.add('error');
    }
  }
}

notificationButton?.addEventListener('click', async () => {
  notificationButton.disabled = true;
  notificationFeedback.textContent = '';
  notificationFeedback.classList.remove('error');
  try {
    const registration = await notificationRegistration();
    let subscription = await registration.pushManager.getSubscription();
    if (subscription) {
      const response = await fetch('/notifications/unsubscribe', {
        method: 'POST', headers: csrfHeaders(), body: JSON.stringify({ endpoint: subscription.endpoint }),
      });
      if (!response.ok) throw new Error((await response.json()).error || 'Não foi possível desativar.');
      await subscription.unsubscribe();
      showNotificationState(false);
      notificationFeedback.textContent = 'Notificações desativadas neste dispositivo.';
      return;
    }

    const permission = await Notification.requestPermission();
    if (permission !== 'granted') throw new Error('A permissão de notificação não foi concedida.');
    subscription = await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(notificationCard.dataset.vapidKey),
    });
    const response = await fetch('/notifications/subscribe', {
      method: 'POST',
      headers: csrfHeaders(),
      body: JSON.stringify({
        subscription: subscription.toJSON(),
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'America/Sao_Paulo',
      }),
    });
    if (!response.ok) {
      await subscription.unsubscribe();
      throw new Error((await response.json()).error || 'Não foi possível ativar.');
    }
    showNotificationState(true);
    notificationFeedback.textContent = 'Notificações ativadas com sucesso.';
  } catch (error) {
    notificationFeedback.textContent = error.message || 'Não foi possível alterar as notificações.';
    notificationFeedback.classList.add('error');
  } finally {
    notificationButton.disabled = false;
  }
});

refreshNotificationState();
