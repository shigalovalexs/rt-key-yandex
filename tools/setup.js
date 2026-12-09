// RT Key / Alice — browser installer. Run on https://key.rt.ru.
// Проверяет аккаунт и при явном выборе создаёт новую PUSH-подписку.
(async () => {
  'use strict';
  const RT = 'https://household.key.rt.ru';
  const API = 'https://keyapis.key.rt.ru';
  const PUSH = `${API}/notification/api/v1/push_token`;
  const APP_VERSION = '46b81f'; // Version used in the verified registration.
  const log = (...args) => console.log('[RT SETUP]', ...args);
  class Cancelled extends Error {}

  function ask(message, initial = '') {
    const value = prompt(message, initial);
    if (value === null) throw new Cancelled();
    return value.trim();
  }
  function approve(message) {
    if (!confirm(message)) throw new Cancelled();
  }
  function positiveId(value) {
    const id = Number(value);
    if (!Number.isSafeInteger(id) || id <= 0) throw new Error('Некорректный ID');
    return id;
  }
  const bearer = token => ({ Authorization: `Bearer ${token}` });
  const b64 = value => btoa(String.fromCharCode(...new Uint8Array(value)))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

  async function request(url, { method = 'GET', headers = {}, body } = {}, label) {
    const response = await fetch(url, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(20000)
    });
    if (!response.ok) throw new Error(`${label}: HTTP ${response.status}`);
    let result;
    try { result = await response.json(); }
    catch { throw new Error(`${label}: ответ не JSON`); }
    if (!result || result.error || result.result?.error) {
      throw new Error(`${label}: API вернул ошибку`);
    }
    return result;
  }
  function download(name, data) {
    const blob = new Blob([JSON.stringify(data, null, 2) + '\n'], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    log('Запрошено сохранение', name);
  }

  function readSessionConfig() {
    const rawConfig = localStorage.getItem('key-front-config');
    if (!rawConfig) throw new Error('Войдите в аккаунт Ростелеком Ключ и повторите запуск.');
    let config;
    try { config = JSON.parse(rawConfig); }
    catch { throw new Error('Некорректный JSON key-front-config'); }
    const token = [config?.tokens?.hh, config?.tokens?.vc]
      .find(value => typeof value === 'string' && value.trim());
    if (!token) throw new Error('Токен не найден. Войдите в аккаунт и повторите запуск.');
    const firebase = config.firebase;
    if (!firebase?.apiKey || !firebase.projectId || !firebase.appId || !firebase.vapidKey) {
      throw new Error('Неполная конфигурация Firebase в key-front-config');
    }
    return { token: token.replace(/^Bearer\s+/i, '').trim(), firebase };
  }

  async function checkAccount(token) {
    const headers = bearer(token);
    const user = (await request(RT + '/api/v3/app/users/current', { headers }, 'Профиль')).data;
    const flats = new Set();
    for (const building of user.buildings)
      for (const entrance of building.entrances)
        for (const floor of entrance.floors)
          for (const flat of floor.flats) flats.add(positiveId(flat.id));
    const devices = (await request(RT + '/api/v2/app/devices/intercom', { headers }, 'Домофоны')).data.devices;
    log('Квартир:', flats.size, 'Домофонов:', devices.filter(d => d.is_active).length);
    if (flats.size !== 1) log('Автовыпуск кода требует ровно одну квартиру.');
  }

  function registrationList(response) {
    const list = Array.isArray(response) ? response : response.result?.data ?? response.data;
    if (!Array.isArray(list)) throw new Error('Неизвестный формат списка PUSH-регистраций');
    return list.map(entry => entry.result?.data ?? entry.data ?? entry);
  }

  async function createPush(token, firebase) {
    const headers = bearer(token);
    const existing = registrationList(await request(`${PUSH}/list?filter.types=PWA_FCM`, { headers }, 'Список PUSH-регистраций'));
    const pwa = existing.filter(r => r.type === 'PWA_FCM');
    if (pwa.length) approve(`Уже есть PWA_FCM-регистрации: ${pwa.length}.\nСоздать ЕЩЁ ОДНУ подписку? Старые регистрации не будут изменены или удалены.`);
    const functionId = ask('ID Cloud Function (20 символов)');
    if (!/^[a-z0-9]{20}$/.test(functionId)) throw new Error('Некорректный ID Cloud Function');
    const endpoint = new URL(`https://functions.yandexcloud.net/${functionId}`);
    endpoint.searchParams.set('push_secret', b64(crypto.getRandomValues(new Uint8Array(32))));
    approve(`Создать новую Firebase Installation и PUSH-подписку для ${functionId}?`);
    const f = firebase;
    const fidBytes = crypto.getRandomValues(new Uint8Array(17));
    fidBytes[0] = 0x70 | (fidBytes[0] & 0x0f);
    const requestedFid = b64(fidBytes).slice(0, 22);
    const installation = await request(`https://firebaseinstallations.googleapis.com/v1/projects/${encodeURIComponent(f.projectId)}/installations`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'x-goog-api-key': f.apiKey },
      body: { fid: requestedFid, appId: f.appId, authVersion: 'FIS_v2', sdkVersion: 'w:0.6.4' }
    }, 'Firebase Installation');
    if (!installation.authToken?.token || !installation.refreshToken) throw new Error('Неполный ответ Firebase Installation');
    const fid = installation.fid || requestedFid;
    log('Firebase Installation создана');
    const keys = await crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
    const publicKey = b64(await crypto.subtle.exportKey('raw', keys.publicKey));
    const privateKey = b64(await crypto.subtle.exportKey('pkcs8', keys.privateKey));
    const auth = b64(crypto.getRandomValues(new Uint8Array(16)));
    const fcm = await request(`https://fcmregistrations.googleapis.com/v1/projects/${encodeURIComponent(f.projectId)}/registrations`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'x-goog-api-key': f.apiKey,
        'x-goog-firebase-installations-auth': `FIS ${installation.authToken.token}` },
      body: { web: { endpoint: endpoint.href, auth, p256dh: publicKey, applicationPubKey: f.vapidKey } }
    }, 'FCM registration');
    if (!fcm.token) throw new Error('FCM не вернул токен');
    const userAppId = crypto.randomUUID();
    const credentials = {
      endpoint: endpoint.href,
      fcm: { token: fcm.token, projectId: f.projectId, appId: f.appId },
      webpush: { publicKey, privateKey, auth, vapidKey: f.vapidKey },
      installation: { fid, refreshToken: installation.refreshToken }
    };
    // Preserve keys BEFORE registering with Rostelecom, even if its API fails.
    download('rt-push-credentials.json', credentials);
    approve('Убедитесь, что файл rt-push-credentials.json сохранён. Зарегистрировать новый токен в Ростелекоме?');
    const registered = await request(PUSH, {
      method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
      body: { data: { appVersion: APP_VERSION, userAppId, type: 'PWA_FCM', token: fcm.token } }
    }, 'Регистрация Ростелекома');
    const id = registered.result?.data?.id ?? registered.data?.id;
    if (!id) throw new Error('Ответ регистрации без ID: проверьте список регистраций, не запускайте создание повторно');
    log('PUSH зарегистрирован. ID:', id);
    return credentials;
  }

  try {
    if (location.origin !== 'https://key.rt.ru' || !isSecureContext) throw new Error('Запустите скрипт на https://key.rt.ru');
    const { token, firebase } = readSessionConfig();
    const mode = ask('RT Key — настройка\n1 — проверить аккаунт и создать НОВУЮ PUSH-подписку\n2 — только проверить аккаунт\n3 — только НОВАЯ PUSH-подписка', '2');
    if (!['1', '2', '3'].includes(mode)) throw new Error('Неизвестный режим');
    if (mode !== '3') await checkAccount(token);
    if (mode !== '2') await createPush(token, firebase);
    download('rt-env.json', {RT_ACCESS_TOKEN: token});
    log('Готово. Перенесите содержимое сохранённых файлов в переменные Cloud Function.');
  } catch (error) {
    if (error instanceof Cancelled) log('Отменено. Уже выполненные запросы не откатываются.');
    else console.error('[RT SETUP]', error.message);
  }
})();
