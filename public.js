const form = document.querySelector('#search');
const feedback = document.querySelector('#feedback');
const link = document.querySelector('#open-bot');
const button = form.querySelector('button');
const city = form.elements.namedItem('city');

async function loadCities() {
  try {
    const response = await fetch('/api/cities');
    if (!response.ok) throw new Error();
    const { cities } = await response.json();
    city.replaceChildren(new Option(cities.length ? 'Выберите город' : 'Нет доступных городов', ''));
    for (const name of cities) city.add(new Option(name, name));
    if (cities.length === 1) city.value = cities[0];
    button.disabled = !cities.length;
  } catch {
    city.replaceChildren(new Option('Не удалось загрузить города', ''));
  }
}

loadCities();

form.addEventListener('input', () => {
  link.hidden = true;
  link.removeAttribute('href');
  feedback.textContent = '';
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  button.disabled = true;
  link.hidden = true;
  feedback.textContent = '';
  const settings = Object.fromEntries(new FormData(form));
  for (const key of ['skip_first', 'owner_only', 'hide_suspicious']) {
    settings[key] = form.elements.namedItem(key).checked;
  }
  try {
    const response = await fetch('/api/subscribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(settings)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Не удалось подготовить поиск.');
    link.href = result.url;
    link.hidden = false;
    feedback.textContent = 'Параметры готовы. Ссылка действует 10 минут.';
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
