// Headless capture of scene.html (replay) key states. Usage: node capture.js [baseURL] [outdir]
const path = require('path'), fs = require('fs'), os = require('os');
function core(){ const npx = path.join(os.homedir(), '.npm/_npx'); for (const d of fs.readdirSync(npx)) { try { return require(path.join(npx, d, 'node_modules/playwright-core')); } catch (e) {} } return require('playwright-core'); }
function exe(){ if (process.env.HEADLESS_SHELL) return process.env.HEADLESS_SHELL; const root = path.join(os.homedir(), 'Library/Caches/ms-playwright');
  for (const d of fs.readdirSync(root).sort().reverse()) { const p = path.join(root, d, 'chrome-headless-shell-mac-arm64/chrome-headless-shell'); if (d.startsWith('chromium_headless_shell') && fs.existsSync(p)) return p; } }
(async () => {
  const base = process.argv[2] || 'http://127.0.0.1:8091';
  const out = process.argv[3] || path.join(__dirname, 'shots'); fs.mkdirSync(out, {recursive:true});
  const page_ = process.env.PAGE || 'scene';
  const b = await core().chromium.launch({ headless:true, executablePath: exe(), args:[...(process.env.GL==='metal'?['--use-angle=metal','--enable-gpu']:['--use-angle=swiftshader','--enable-unsafe-swiftshader','--use-gl=angle']),'--ignore-gpu-blocklist','--hide-scrollbars','--force-color-profile=srgb'] });
  const W = page_==='studio' ? 1920 : 960;
  const p = await b.newPage({ viewport:{width:W, height:1080} });
  p.on('console', m => { if (m.type()==='error' || m.type()==='warning') console.log('[console]', m.type(), m.text()); });
  p.on('pageerror', e => console.log('[pageerror]', e.message));
  const states = (process.env.STATES || '4,10.5,14,16.6,25.5,30,38,40').split(',');
  for (const t of states){
    const url = page_==='studio' ? `${base}/studio.html?replay=replay_sample.jsonl&t=${t}` : `${base}/scene.html?replay=replay_sample.jsonl&t=${t}${process.env.EXTRA||""}`;
    await p.goto(url, {waitUntil:'load', timeout:20000});
    await p.waitForTimeout(parseFloat(process.env.WAIT || '2500'));
    const fps = page_==='scene' ? await p.evaluate(() => window.__fps).catch(()=>null) : null;
    const f = path.join(out, `${page_}_t${t}.png`); await p.screenshot({path:f});
    console.log(f, 'fps', fps && fps.toFixed(1));
  }
  await b.close();
})().catch(e => { console.error(e); process.exit(1); });
