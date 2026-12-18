// Renders every frame of comp/index.html to build/frames/%05d.jpg at 30 fps.
// node <browser-automation>/browser.mjs http://127.0.0.1:8765/v2/comp/index.html --script video/render.mjs
export default async function run(page) {
  const FPS = 30, OUT = '/Users/snigdh/Desktop/Rinsewise/video/v2/build/frames/';
  const ctx = await page.context().browser().newContext({viewport: {width: 1920, height: 1080}, deviceScaleFactor: 1});
  const p = await ctx.newPage();
  await p.goto('http://127.0.0.1:8765/v2/comp/index.html'); await p.evaluate(() => window.ready);
  const total = Math.round(await p.evaluate(() => window.DURATION) * FPS);
  const t0 = Date.now();
  for (let f = 0; f < total; f++) {
    await p.evaluate((t) => render(t), f / FPS);
    await p.screenshot({path: OUT + String(f).padStart(5, '0') + '.jpg', type: 'jpeg', quality: 94});
  }
  await ctx.close();
  return {frames: total, seconds: Math.round((Date.now() - t0) / 1000)};
}
