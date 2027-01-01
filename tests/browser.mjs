// The page as a visitor uses it, on a phone and on a computer: writing a briefing, the map, saving, the PDF,
// questions, saved trips and what happens when the server says no. The API is a stand-in here (the real one has
// its own tests, test_security.py and test_quality.py), so nothing is searched, written by AI or saved for real.
// Run: npm run test:browser (needs Playwright and Leaflet, see the README).
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { serve, journeys, noSidewaysScroll } from './browser-helpers.mjs';

const leaflet = join(dirname(createRequire(import.meta.url).resolve('leaflet/package.json')), 'dist');
const { browser, origin } = await serve(fileURLToPath(new URL('..', import.meta.url)));

const GUIDE = `## 🍝 Local Food
* **Bacalhau** at Time Out Market <img src=x onerror=alert(1)>
* Pastries in Alfama

## 🏘️ Neighborhoods
* **Alfama**: steep lanes and fado

## Sources
* [Visit Lisbon](https://example.com/lisbon)

--- PAGE BREAK ---
### Coordinates
Alfama | 38.71 | -9.13`;
const PLACES = [
  { name: 'Alfama', lat: 38.7118, lon: -9.13 },
  { name: 'Time Out Market', lat: 38.7118, lon: -9.13 }, // same spot: the pins must not hide each other
  { name: 'Belém', lat: 38.6976, lon: -9.2068 },
];
const TRIPS = [
  { id: 5, destination: 'Rome [May]', created_at: '2026-12-20T10:00:00Z', current_format: true },
  { id: 4, destination: 'Rome [January]', created_at: '2026-12-10T10:00:00Z', current_format: true },
  { id: 3, destination: 'São Paulo [May]', created_at: '2026-12-01T10:00:00Z', current_format: true },
  { id: 2, destination: 'London [June]', created_at: '2026-01-01T10:00:00Z', current_format: false },
  { id: 1, destination: 'Rome [May]', created_at: '2025-12-20T10:00:00Z', current_format: true },
];

// The stand-in API. `api.calls` lists what the page sent; `api.reply[path]` replaces an answer for one test.
const current = new WeakMap();
async function prepare(page, context) {
  const api = { calls: [], reply: {} };
  current.set(page, api);
  await page.clock.install({ time: new Date('2027-01-15T10:00:00Z') });
  await context.route('https://unpkg.com/leaflet@1.9.4/dist/**', async route => {
    const file = route.request().url().split('/dist/')[1];
    await route.fulfill({ body: await readFile(join(leaflet, file)), contentType: file.endsWith('.css') ? 'text/css' : file.endsWith('.js') ? 'text/javascript' : 'image/png', headers: { 'access-control-allow-origin': '*' } });
  });
  await context.route('https://*.tile.openstreetmap.org/**', route => route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>' }));
  await context.route('http://localhost:8000/**', async route => {
    const request = route.request();
    const headers = { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*' };
    if (request.method() === 'OPTIONS') return route.fulfill({ status: 204, headers });
    const path = new URL(request.url()).pathname;
    const body = request.postDataJSON();
    api.calls.push({ path, body });
    const json = (data, status = 200) => route.fulfill({ status, headers, json: data });
    if (api.reply[path]) return api.reply[path]({ route, json, body, headers });
    if (path === '/health') return json({ status: 'ok' });
    if (path === '/api/itineraries') return json({ trips: TRIPS });
    if (path === '/api/generate-intel') return json({ destination: body.destination, month: body.month, intel: GUIDE, locations: PLACES, cached: false });
    if (path === '/api/save-itinerary') return json({ status: 'success' });
    if (path === '/api/chat') return json({ response: '**Graça** is quiet. <script>alert(1)</script>' });
    if (path === '/api/export-pdf') return route.fulfill({ headers, contentType: 'application/pdf', body: '%PDF-1.4 test' });
    const trip = TRIPS.find(t => path === `/api/itinerary/${t.id}`);
    if (trip) return json({ destination: trip.destination, guide_text: GUIDE, locations: PLACES.slice(0, 1), saved_at: trip.created_at, current_format: trip.current_format });
    return json({ detail: 'Not found' }, 404);
  });
}
const journey = journeys({ browser, origin, prepare });
// Chromium reports every refused request in the console; tests that ask for one allow it.
const REFUSED = [/Failed to load resource/];

const text = (page, selector) => page.locator(selector).innerText();
const waitText = (page, selector, pattern) => page.locator(selector).filter({ hasText: pattern }).waitFor();
const sent = (page, path) => current.get(page).calls.filter(call => call.path === path).map(call => call.body);
async function write(page, city = 'lisbon', month = 'May') {
  await page.goto(origin);
  await page.getByLabel('Destination').fill(city);
  await page.locator('#month').selectOption(month);
  await page.getByRole('button', { name: 'Write the briefing' }).click();
  await page.locator('#result').waitFor();
}

journey('writing a briefing shows the text and the map', async ({ page }) => {
  await page.goto(origin);
  assert.equal(await page.locator('#month').inputValue(), 'January'); // this month to begin with
  await noSidewaysScroll(page);
  await write(page);
  assert.deepEqual(sent(page, '/api/generate-intel'), [{ destination: 'Lisbon', month: 'May', fresh: false }]);
  assert.equal(await text(page, '#result-title'), 'Lisbon in May');
  assert.match(await text(page, '#result-meta'), /Written just now · 3 places on the map/);
  assert.match(await text(page, '#guide'), /Neighbourhoods/);
  assert.doesNotMatch(await text(page, '#guide'), /Coordinates/);
  assert.equal(await page.locator('#guide img, #guide script').count(), 0); // text from the AI stays text
  assert.match(page.url(), /\?destination=Lisbon&month=May$/);

  // Every place has a pin that can be seen, and its name in the text opens it.
  const pins = page.locator('#map .pin');
  assert.equal(await pins.count(), 3);
  const [a, b] = [await pins.nth(0).boundingBox(), await pins.nth(1).boundingBox()];
  assert.ok(Math.hypot(a.x - b.x, a.y - b.y) > 20, 'two pins on the same spot overlap');
  await page.getByRole('button', { name: 'Alfama, pin 1: show on the map' }).click();
  await waitText(page, '.leaflet-popup', 'Alfama');
  await page.locator('#places button').nth(2).click();
  await waitText(page, '.leaflet-popup', 'Belém');
  assert.equal(await page.locator('#map .pin--active').innerText(), '3');

  await page.goBack();
  assert.ok(await page.locator('#result').isHidden());
  await page.goForward();
  await page.locator('#result').waitFor();
  assert.equal(sent(page, '/api/generate-intel').length, 1); // going back and forth never asks again
});

journey('a city that is missing or not a name is refused before anything is sent', async ({ page }) => {
  await page.goto(origin);
  await page.getByRole('button', { name: 'Write the briefing' }).click();
  await waitText(page, '#status', 'Type a city first');
  await page.getByLabel('Destination').fill('<script>1</script>');
  await page.getByRole('button', { name: 'Write the briefing' }).click();
  await waitText(page, '#status', 'Use just the city’s name');
  assert.deepEqual(sent(page, '/api/generate-intel'), []);
});

journey('a briefing that already exists is offered first', async ({ page }) => {
  await page.goto(origin);
  const ask = async () => {
    await page.getByLabel('Destination').fill('rome');
    await page.locator('#month').selectOption('May');
    await page.getByRole('button', { name: 'Write the briefing' }).click();
    await waitText(page, '#existing', 'A briefing for Rome in May already exists');
  };
  await ask();
  await page.getByRole('button', { name: 'Open it' }).click();
  await waitText(page, '#result-meta', /From the shared trips, saved 20 Dec 2026/);
  assert.equal(await text(page, '#result-title'), 'Rome in May');
  assert.ok(await page.getByRole('button', { name: 'Save to trips' }).isHidden());
  await ask();
  await page.locator('#existing-fresh').click();
  await waitText(page, '#result-meta', 'Written just now');
  assert.deepEqual(sent(page, '/api/generate-intel'), [{ destination: 'Rome', month: 'May', fresh: true }]);
});

journey('saving, the PDF and questions', async ({ page }) => {
  await write(page);
  await page.getByRole('button', { name: 'Save to trips' }).click();
  await page.getByRole('button', { name: 'Saved to trips' }).waitFor();
  assert.deepEqual(sent(page, '/api/save-itinerary'), [{ destination: 'Lisbon', month: 'May' }]);

  const [download] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: 'Download PDF' }).click()]);
  assert.equal(download.suggestedFilename(), 'Lisbon May.pdf');
  await page.getByRole('button', { name: 'Download PDF' }).waitFor();

  await page.getByRole('button', { name: 'Ask a question' }).click();
  assert.equal(await page.evaluate(() => document.activeElement.id), 'question');
  await page.getByRole('button', { name: 'Ask', exact: true }).click(); // empty: nothing happens
  await page.getByLabel('Your question').fill('Where is <b>quiet</b>?');
  await page.getByRole('button', { name: 'Ask', exact: true }).click();
  await waitText(page, '#answer', 'Graça is quiet.');
  assert.match(await text(page, '#answer'), /Where is <b>quiet<\/b>\?/i);
  assert.equal(await page.locator('#answer script, #answer b').count(), 0);
  assert.deepEqual(sent(page, '/api/chat'), [{ destination: 'Lisbon', month: 'May', user_query: 'Where is <b>quiet</b>?' }]);
});

journey('saved trips: one card per city, a filter, and the way back', async ({ page }) => {
  await page.goto(origin);
  assert.deepEqual(await page.locator('#examples-list button').allInnerTexts(), ['Rome in May', 'São Paulo in May']);
  await page.getByRole('button', { name: 'Browse saved trips' }).click();
  await waitText(page, '#trip-count', '4 briefings for 3 cities.'); // Rome in May counts once
  assert.deepEqual(await page.locator('.trips__name').allInnerTexts(), ['London', 'Rome', 'São Paulo']);
  await noSidewaysScroll(page);
  await page.getByLabel('Filter').fill('may');
  await waitText(page, '#trip-count', '2 briefings match “may”.');
  await page.getByLabel('Filter').fill('atlantis');
  await waitText(page, '#trips', 'No saved trips match that');
  await page.getByLabel('Filter').fill('');
  await page.getByRole('button', { name: 'Rome in January' }).last().click();
  await waitText(page, '#result-title', 'Rome in January');
  await page.getByLabel('Your question').fill('Is it cold?');
  await page.getByRole('button', { name: 'Ask', exact: true }).click();
  await waitText(page, '#answer', 'Graça');
  assert.deepEqual(sent(page, '/api/chat'), [{ trip_id: 4, user_query: 'Is it cold?' }]);
  await page.getByRole('button', { name: 'All saved trips' }).click();
  await page.locator('#saved').waitFor();
  await page.goBack();
  await waitText(page, '#result-title', 'Rome in January');
});

journey('an old saved briefing says so and offers a fresh one', async ({ page }) => {
  await page.goto(`${origin}/?trip=2`);
  await waitText(page, '#old-format', /saved on 1 Jan 2026, before each section was checked/);
  await page.locator('#old-format-fresh').click();
  await waitText(page, '#result-meta', 'Written just now');
  assert.deepEqual(sent(page, '/api/generate-intel'), [{ destination: 'London', month: 'June', fresh: true }]);
  assert.ok(await page.locator('#old-format').isHidden());
});

journey('links to a briefing and to the saved trips open them', async ({ page }) => {
  await page.goto(`${origin}/?destination=lisbon&month=May`);
  await waitText(page, '#result-title', 'Lisbon in May');
  await page.goto(`${origin}/?trips=1`);
  await waitText(page, '#trip-count', '4 briefings');
  await page.goto(`${origin}/?destination=%3Cimg%3E&month=May`);
  assert.ok(await page.locator('#result').isHidden());
});

journey('a slow server says what it is doing', async ({ page }) => {
  let answer;
  await page.goto(origin);
  await page.locator('#examples-list button').first().waitFor();
  current.get(page).reply['/api/generate-intel'] = ({ json }) => { answer = () => json({ destination: 'Lisbon', month: 'May', intel: GUIDE, locations: [], cached: true }); };
  await page.getByLabel('Destination').fill('Lisbon');
  await page.locator('#month').selectOption('May');
  await page.locator('#generate').click();
  await waitText(page, '#status', 'Looking for Lisbon in May');
  assert.ok(await page.locator('#generate').isDisabled());
  await page.clock.runFor(8000);
  await waitText(page, '#status', /Searching the web for Lisbon.*The server sleeps/);
  await answer();
  await waitText(page, '#result-meta', /^Written earlier for this month$/);
  assert.equal(await text(page, '#map'), 'No places to show on the map.');
  assert.equal(await text(page, '#status'), '');
});

journey('when the server refuses, the page says why and what to do', async ({ page }) => {
  await page.goto(origin);
  const { reply } = current.get(page);
  const ask = async () => {
    await page.getByLabel('Destination').fill('Lisbon');
    await page.locator('#month').selectOption('May');
    await page.locator('#generate').click();
  };
  reply['/api/generate-intel'] = ({ json }) => json({ detail: 'Too many' }, 429);
  await ask();
  await waitText(page, '#status', 'the limit of new briefings for this hour');
  await page.locator('#status-actions button').click();
  await waitText(page, '#trip-count', '4 briefings');

  for (const [answer, message] of [
    [({ json }) => json({ detail: 'The search service is down.' }, 503), 'The search service is down.'],
    [({ json }) => json({ detail: [{ msg: 'x' }] }, 422), 'couldn’t accept that request'],
    [({ route, headers }) => route.fulfill({ status: 500, headers, body: 'oops' }), 'Something went wrong'],
    [({ route }) => route.abort(), 'Couldn’t reach the server'],
  ]) {
    reply['/api/generate-intel'] = answer;
    await ask();
    await waitText(page, '#status', message);
  }
  delete reply['/api/generate-intel'];
  await page.getByRole('button', { name: 'Try again' }).click();
  await waitText(page, '#result-title', 'Lisbon in May');

  reply['/api/save-itinerary'] = reply['/api/export-pdf'] = reply['/api/chat'] = ({ json }) => json({ detail: 'Not now.' }, 500);
  await page.locator('#save').click();
  await page.getByRole('button', { name: 'Couldn’t save. Try again' }).waitFor();
  await page.locator('#pdf').click();
  await waitText(page, '#status', 'Not now.');
  await page.getByLabel('Your question').fill('Why?');
  await page.locator('#ask').click();
  await waitText(page, '#answer', 'Not now.');
  reply['/api/chat'] = ({ json }) => json({}, 429);
  await page.locator('#ask').click();
  await waitText(page, '#answer', 'the limit of questions for this hour');
}, { allow: REFUSED });

journey('the briefing still reads when the map cannot load', async ({ page, context }) => {
  await context.route('https://unpkg.com/**', route => route.abort());
  await write(page);
  assert.equal(await text(page, '#map'), 'The map could not load.');
  assert.match(await text(page, '#guide'), /Bacalhau/);
}, { allow: REFUSED });

journey('dark mode is remembered', async ({ page }) => {
  await page.goto(origin);
  const toggle = page.getByRole('button', { name: 'Dark mode' });
  const light = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  await toggle.click();
  await page.reload();
  assert.equal(await toggle.getAttribute('aria-pressed'), 'true');
  assert.notEqual(await page.evaluate(() => getComputedStyle(document.body).backgroundColor), light);
});
