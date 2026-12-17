const form = document.querySelector('#settings');
const feedback = document.querySelector('#feedback');
const field = name => form.elements.namedItem(name);
let csrf;

function element(tag, text, parent) {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
}

function date(timestamp) {
  return new Date(timestamp * 1000).toLocaleString('ru-RU');
}

async function refresh(fill = false) {
  const response = await fetch('/api/state');
  if (!response.ok) throw new Error('Не удалось загрузить состояние');
  const { settings, feeds, matches, telegram, csrf: token, interval } = await response.json();
  csrf = token;
  if (fill) {
    for (const [name, value] of Object.entries(settings)) {
      if (name === 'sources') field(name).value = value.join('\n');
      else if (typeof value === 'boolean') field(name).checked = value;
      else field(name).value = value || '';
    }
  }
  document.querySelector('#monitor').textContent = !settings.enabled ? 'Приостановлено'
    : settings.sources.length ? `Проверка каждые ${interval} сек.` : 'Нет источников';
  const list = document.querySelector('#feeds');
  list.replaceChildren();
  settings.sources.forEach((url, i) => {
    const { error, checked } = feeds[i];
    element('li', `${new URL(url).hostname} · ${error || (checked ? date(checked) : 'Ожидает первой проверки')}`, list);
  });

  const tg = document.querySelector('#tg');
  tg.textContent = !telegram.configured ? 'На сервере не задан токен бота.'
    : telegram.error ? 'Ошибка связи или отправки в Telegram.'
    : telegram.name !== null ? `Подключено${telegram.name ? ' · ' + telegram.name : ''}`
    : 'Подключите бота, чтобы получать совпадения.';
  document.querySelector('#pair').disabled = !telegram.configured;
  const pairInfo = document.querySelector('#pair-info');
  pairInfo.replaceChildren();
  if (telegram.pair) {
    const link = element('a', 'Открыть бота в Telegram', pairInfo);
    link.href = `https://t.me/${telegram.pair.username}?start=${telegram.pair.code}`;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    element('p', 'В боте нажмите «Запустить». Ссылка действует 10 минут.', pairInfo);
  }
  const history = document.querySelector('#matches');
  history.replaceChildren();
  if (!matches.length) element('p', 'Здесь появятся новые объявления по вашим параметрам.', history);
  for (const item of matches) {
    const entry = element('article', '', history);
    entry.className = 'match';
    const link = element('a', item.title, entry);
    link.href = item.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    const price = item.price ? `${item.price.toLocaleString('ru-RU')} ₽` : 'Цена не указана';
    element('p', [price, item.area && `${item.area} м²`, item.floor && `${item.floor} этаж`].filter(Boolean).join(' · '), entry);
    element('p', [item.city, item.district, item.address].filter(Boolean).join(', '), entry);
    element('small', [date(item.found), item.delivered ? 'Отправлено' : 'Ожидает отправки',
      item.suspicious && 'Требует проверки'].filter(Boolean).join(' · '), entry);
  }
}

async function action(path, message, payload = {}) {
  try {
    const response = await fetch('/api/' + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Tracker-Token': csrf },
      body: JSON.stringify(payload)
    });
    if (!response.ok) throw new Error((await response.json()).error || 'Запрос не выполнен');
    feedback.textContent = message;
    await refresh();
  } catch (error) {
    feedback.textContent = error.message;
  }
}

form.addEventListener('submit', event => {
  event.preventDefault();
  const settings = Object.fromEntries(new FormData(form));
  for (const key of ['skip_first', 'owner_only', 'hide_suspicious', 'enabled']) settings[key] = field(key).checked;
  settings.sources = field('sources').value.split(/\r?\n/).map(url => url.trim()).filter(Boolean);
  action('settings', 'Параметры сохранены.', settings);
});
document.querySelector('#check').onclick = () => action('check', 'Запрошена проверка активных лент.');
document.querySelector('#pair').onclick = () => action('pair', 'Ссылка для подключения создана.');
refresh(true).catch(error => { feedback.textContent = error.message; });
setInterval(() => refresh().catch(() => {}), 6000);
