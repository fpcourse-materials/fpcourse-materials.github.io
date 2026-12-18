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
  const pages = ['/', `/${catalog.year}/`, `/${catalog.year}/fp1/`, lessonPath(practice), `/${catalog.year}/fp2/`, lessonPath(catalog.lessons.at(-1)), lessonPath(catalog.lessons[1]), lessonPath(catalog.lessons[0])];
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
      const overlaps = await page.locator('.lesson-nav a').evaluateAll(links => {
        const boxes = links.map(a => a.getBoundingClientRect());
        return boxes.some((a, i) => boxes.slice(i + 1).some(b =>
          a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom));
      });
      if (overlaps) errors.push(`${name} ${pages[index]}: lesson navigation buttons overlap`);
      await page.screenshot({ path: `out/screenshots/${name}-${index}.png`, fullPage: true });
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
  async function checkRecordings(lesson) {
    const actual = await deck.locator('.material-links a.recording-link').evaluateAll(links => links.map(a => [a.textContent, a.href]));
    const expected = (lesson.recordings || []).map(video => [video.label, video.url]);
    if (JSON.stringify(actual) !== JSON.stringify(expected)) errors.push(`${deck.url()}: incorrect recording links or order`);
  }
  deck.on('pageerror', err => errors.push(`${deck.url()}: ${err.message}`));
  // Each topic has the homework for its own course; indexes contain no homework list.
  for (const lesson of catalog.lessons) {
    await deck.goto(origin + lessonPath(lesson));
    await checkRecordings(lesson);
    if (lesson.recording_note && !(await deck.locator('main').innerText()).includes(lesson.recording_note)) errors.push(`${lesson.id}: missing recording notice`);
    const link = deck.locator('.material-links a.lecture-link');
    if (await link.count() !== 1 || !await link.evaluate((a, url) => a.href === url && !a.hasAttribute('download') && !a.target, lectureURL(lesson))) errors.push(`${lesson.id}: missing direct lecture link`);
    const hw = homework.get(`${lesson.course}/${lesson.homework}`);
    const button = deck.locator('.material-links a').filter({ hasText: 'Домашнее задание' });
    if (!lesson.homework) {
      if (await button.count()) errors.push(`${lesson.course}/${lesson.id}: unexpected homework button`);
      continue;
    }
    if (!hw || await button.count() !== 1 || await button.getAttribute('href') !== hw.url) errors.push(`${lesson.course}/${lesson.id}: incorrect homework button`);
  }
  for (const course of ['fp1', 'fp2']) {
    await deck.goto(`${origin}/${catalog.year}/${course}/`, { waitUntil: 'networkidle' });
    if (await deck.locator('a[href^="https://github.com/fpcourse-students/"]').count()) errors.push(`${course}: homework links should be on topic pages`);
    const links = await deck.locator('.lesson-list a').evaluateAll(nodes => nodes.map(a => a.pathname));
    const expected = catalog.lessons.filter(x => x.course === course).map(lessonPath);
    if (links.join() !== expected.join()) errors.push(`${course}: expected one link to each topic`);
    if (await deck.locator(`a[href="${catalog.recording_folders[course]}"]`).count() !== 1) errors.push(`${course}: missing recording folder`);
    const courseURL = deck.url();
    await deck.locator('.lesson-list a').first().click();
    for (const [i, path] of expected.entries()) {
      await deck.waitForURL(origin + path, { timeout: 5000 });
      const nav = deck.locator('.lesson-nav');
      const prev = nav.locator('.prev-lesson');
      const next = nav.locator('.next-lesson');
      if (await prev.count() !== Number(i > 0) || await next.count() !== Number(i < expected.length - 1)) throw new Error(`Unexpected navigation at ${path}`);
      if (i > 0 && await prev.evaluate(a => a.pathname) !== expected[i - 1]) errors.push(`${path}: incorrect previous topic`);
      if (i < expected.length - 1) await next.click();
    }
    await deck.locator('.prev-lesson').click();
    await deck.waitForURL(origin + expected.at(-2), { timeout: 5000 });
    await deck.locator('.all-lessons').click();
    await deck.waitForURL(courseURL, { timeout: 5000 });
  }
  for (const lesson of catalog.lessons) {
    console.log(`Checking slide navigation for ${lesson.course}/${lesson.id}`);
    for (const mode of lesson.formats.filter(x => x.endsWith('.html')).map(x => x.slice(0, -5))) {
      const topic = origin + lessonPath(lesson);
      const slideURL = `${topic}${lesson.id}-${mode}.html`;
      await deck.goto(topic);
      await deck.locator(`.material-links a[href$="${lesson.id}-${mode}.html"]`).click();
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
  console.log(`Desktop/mobile pages, search, configured homework buttons, FP1/FP2 slide arrow keys and browser Back/Forward verified; screenshots in out/screenshots/`);
} finally {
  if (browser) await browser.close();
  server.kill();
}
