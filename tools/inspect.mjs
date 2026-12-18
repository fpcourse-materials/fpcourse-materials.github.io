import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { mkdirSync, readFileSync } from 'node:fs';
import { spawn } from 'node:child_process';
const slides = resolve(process.argv[2] || '../slides');
const port = Number(process.argv[3] || 8765);
const require = createRequire(resolve(slides, 'package.json'));
const { chromium } = require('playwright-chromium');
mkdirSync('out/screenshots', { recursive: true });
const server = spawn('python3', ['-m', 'http.server', String(port), '--bind', '127.0.0.1', '--directory', 'out/site'], { stdio: ['ignore', 'ignore', 'pipe'] });
let serverError = '';
server.stderr.on('data', chunk => { serverError += chunk.toString(); });
let browser;
try {
  await new Promise((res, rej) => { server.once('error', rej); setTimeout(res, 600); });
  if (server.exitCode !== null) throw new Error(serverError);
  browser = await chromium.launch({ executablePath: process.env.CHROME || '/usr/bin/chromium' });
  const errors = [];
  // Quarto recognises localhost as an internal preview host and opens other origins in new tabs.
  const origin = `http://localhost:${port}`;
  const catalog = JSON.parse(readFileSync('materials.json', 'utf8'));
  const practice = catalog.lessons.filter(x => x.kind === 'practices').at(-1);
  const lessonPath = lesson => `/${catalog.year}/${lesson.course}/${lesson.kind}/${lesson.id}/`;
  const coursePath = course => `/${catalog.year}/${course}/`;
  const topicURL = lesson => origin + coursePath(lesson.course) + '#' + lesson.id;
  const pages = ['/', `/${catalog.year}/`, coursePath('fp1'), coursePath('fp2')];
  const homework = new Map(catalog.homework.map(item => [`${item.course}/${item.id}`, item]));
  for (const [name, width, height] of [['desktop', 1440, 1000], ['mobile', 390, 844]]) {
    const page = await browser.newPage({ viewport: { width, height } });
    page.on('pageerror', err => errors.push(err.message));
    page.on('response', res => { if (res.status() >= 400) errors.push(`${res.status()} ${res.url()}`); });
    for (let index = 0; index < pages.length; index++) {
      await page.goto(origin + pages[index], { waitUntil: 'networkidle' });
      const services = await page.locator('a[href*="cs-uni.ru/index.php"], a[href^="https://students.carrotcake.ru/"]').evaluateAll(links => links.map(a => decodeURI(a.href)));
      const expected = pages[index] === `/${catalog.year}/fp1/` ? [`https://cs-uni.ru/index.php?title=ФП_5SE_осень_${catalog.year}`, 'https://students.carrotcake.ru/'] : [];
      if (services.join() !== expected.join()) errors.push(`${name} ${pages[index]}: misplaced course services`);
      if (await page.locator('h1').count() !== 1) errors.push(`${name} ${pages[index]}: expected one main heading`);
      if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 2)) errors.push(`${name} ${pages[index]}: horizontal overflow`);
      await page.screenshot({ path: `out/screenshots/${name}-${index}.png` });
      if (index >= 2) {
        const lessons = catalog.lessons.filter(l => coursePath(l.course) === pages[index]);
        const toc = page.locator(name === 'mobile' ? '#topics' : '#TOC');
        if (name === 'mobile') await toc.locator('summary').click();
        const targets = await toc.locator('a').evaluateAll(links => links.map(a => a.hash));
        if (targets.join() !== lessons.map(l => '#' + l.id).join()) errors.push(`${name}: incomplete topic list`);
        await toc.locator('a').nth(3).click();
        const section = page.locator('section#' + lessons[3].id);
        await page.waitForFunction(id => {
          const top = document.getElementById(id).getBoundingClientRect().top;
          return top >= -5 && top < 150;
        }, lessons[3].id, { timeout: 5000 });
        if (name === 'mobile' && !await section.locator('.to-topics').isVisible()) errors.push('Missing mobile contents link');
      }
    }
    // Exercise the search UI and confirm a current lesson appears in results.
    await page.goto(origin + '/', { waitUntil: 'networkidle' });
    await page.locator('#quarto-search button').click();
    await page.locator('.aa-Input').fill(practice.title);
    await page.locator('.aa-Item').first().waitFor();
    if (!(await page.locator('.aa-Panel').innerText()).includes(practice.title)) errors.push(`${name}: search returned no lesson`);
    await page.close();
  }
  const deck = await browser.newPage();
  const lectureURL = lesson => lesson.lecture?.url ?? `${origin}${lessonPath(lesson)}${lesson.id}-publish.html`;
  deck.on('pageerror', err => errors.push(`${deck.url()}: ${err.message}`));
  for (const course of ['fp1', 'fp2']) {
    await deck.goto(origin + coursePath(course));
    if (await deck.locator(`a[href="${catalog.recording_folders[course]}"]`).count() !== 1) errors.push(`${course}: missing recording folder`);
    if ((await deck.locator('main').innerText()).includes('Самостоятельная работа')) errors.push(`${course}: obsolete section`);
  }
  for (const lesson of catalog.lessons) {
    await deck.goto(origin + lessonPath(lesson));
    await deck.waitForURL(topicURL(lesson), { timeout: 5000 });
    const section = deck.locator('section#' + lesson.id);
    const headings = await section.locator('h3').allTextContents();
    if (headings.join() !== (lesson.lecture ? 'Лекция,Практика' : 'Лекция')) errors.push(`${lesson.id}: incorrect resource groups`);
    const videos = await section.locator('.resource-group').first().locator('a.lecture-recording').evaluateAll(links => links.map(a => a.href));
    if (videos.join() !== (lesson.lecture?.recording ?? '')) errors.push(`${lesson.id}: incorrect lecture recording`);
    const actual = await section.locator('a.recording-link').evaluateAll(links => links.map(a => [a.textContent, a.href]));
    const expected = (lesson.recordings || []).map(video => [video.label, video.url]);
    if (JSON.stringify(actual) !== JSON.stringify(expected)) errors.push(`${lesson.id}: incorrect recording links or order`);
    if (lesson.recording_note && !(await section.innerText()).includes(lesson.recording_note)) errors.push(`${lesson.id}: missing recording notice`);
    const link = section.locator('a.lecture-link');
    if (await link.count() !== 1 || !await link.evaluate((a, url) => a.href === url && !a.hasAttribute('download') && !a.target, lectureURL(lesson))) errors.push(`${lesson.id}: missing direct lecture link`);
    const hw = homework.get(`${lesson.course}/${lesson.homework}`);
    const assignment = section.locator('a.homework-link');
    if (await assignment.count() !== Number(!!hw) || (hw && await assignment.getAttribute('href') !== hw.url)) errors.push(`${lesson.id}: incorrect homework link`);
  }
  for (const lesson of catalog.lessons) {
    console.log(`Checking slide navigation for ${lesson.course}/${lesson.id}`);
    for (const mode of lesson.formats.filter(x => x.endsWith('.html')).map(x => x.slice(0, -5))) {
      const topic = topicURL(lesson);
      const slideURL = `${origin}${lessonPath(lesson)}${lesson.id}-${mode}.html`;
      await deck.goto(topic);
      await deck.locator(`section#${lesson.id} a[href$="${lesson.id}-${mode}.html"]`).click();
      await deck.waitForFunction(() => window.Reveal?.isReady(), undefined, { timeout: 15000 })
        .catch(err => { throw new Error(`${slideURL} (opened ${deck.url()}): ${err.message}\n${errors.join('\n')}`); });
      if (await deck.locator('aside.notes').count()) errors.push(`${mode}: speaker notes present`);
      if (await deck.locator('.math').count() && await deck.locator('.math:not(:has(.katex))').count()) errors.push(`${lesson.course}/${lesson.id}/${mode}: unrendered math`);
      await deck.evaluate(() => Reveal.slide(1));
      const before = await deck.evaluate(() => JSON.stringify(Reveal.getIndices()));
      await deck.keyboard.press('ArrowRight');
      if (await deck.evaluate(() => JSON.stringify(Reveal.getIndices())) === before) errors.push(`${mode}: ordinary ArrowRight no longer advances slides`);
      for (const [key, keyCode] of [['ArrowLeft', 37], ['ArrowRight', 39]]) {
        const result = await deck.evaluate(({key, keyCode}) => {
          const before = JSON.stringify(Reveal.getIndices());
          const event = new KeyboardEvent('keydown', { key, code: key, keyCode, which: keyCode, altKey: true, bubbles: true, cancelable: true });
          document.body.dispatchEvent(event);
          return { prevented: event.defaultPrevented, moved: before !== JSON.stringify(Reveal.getIndices()) };
        }, {key, keyCode});
        if (result.prevented || result.moved) errors.push(`${mode}: Reveal intercepts Alt+${key}`);
      }
      // Slide changes replace the hash; browser Back returns to the topic page.
      await deck.goBack({ waitUntil: 'load' });
      if (deck.url() !== topic) errors.push(`${mode}: browser Back did not return to the topic`);
      await deck.goForward({ waitUntil: 'load' });
      if (!deck.url().startsWith(slideURL)) errors.push(`${mode}: browser Forward did not reopen slides`);
    }
  }
  if (errors.length) throw new Error(errors.join('\n'));
  console.log(`Desktop/mobile pages, search, topic navigation, redirects, homework and recording links, FP1/FP2 slide arrow keys and browser Back/Forward verified; screenshots in out/screenshots/`);
} finally {
  if (browser) await browser.close();
  server.kill();
}
