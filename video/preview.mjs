// Stills at chosen times: node browser.mjs <url> --script video/preview.mjs   (PREVIEW_TIMES="1,2.5")
export default async function run(page) {
  const ctx = await page.context().browser().newContext({viewport: {width: 1920, height: 1080}, deviceScaleFactor: 1});
  const p = await ctx.newPage();
  const errs = []; p.on('pageerror', (e) => errs.push(String(e)));
  await p.goto('http://127.0.0.1:8765/comp/index.html'); await p.evaluate(() => window.ready);
  const times = (process.env.PREVIEW_TIMES || '2.6,5.2,7.2,8.4,11,13.6,16.2,18.3,20.3,22,24.6,26.2,29,32').split(',').map(Number);
  for (const t of times) { await p.evaluate((t) => render(t), t); await p.screenshot({path: `/Users/snigdh/Desktop/Rinsewise/video/build/pv_${t}.jpg`, type: 'jpeg', quality: 80}); }
  await ctx.close();
  return {errs, times};
}
