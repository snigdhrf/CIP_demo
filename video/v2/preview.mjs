// Stills of the v2 composition at PREVIEW_TIMES (video seconds) into v2/build/pv/.
export default async function run(page) {
  const ctx = await page.context().browser().newContext({viewport: {width: 1920, height: 1080}, deviceScaleFactor: 1});
  const p = await ctx.newPage();
  const errs = []; p.on('pageerror', (e) => errs.push(String(e)));
  await p.goto('http://127.0.0.1:8765/v2/comp/index.html'); await p.evaluate(() => window.ready);
  const times = process.env.PREVIEW_TIMES.split(',').map(Number);
  for (const t of times) { await p.evaluate((t) => render(t), t); await p.screenshot({path: `/Users/snigdh/Desktop/Rinsewise/video/v2/build/pv/${t}.jpg`, type: 'jpeg', quality: 80}); }
  await ctx.close();
  return {errs, n: times.length};
}
