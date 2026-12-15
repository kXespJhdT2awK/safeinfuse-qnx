// node capture_live.js <url> <out.png> [width] [waitms]  -- headless, Metal ANGLE (real GPU)
const path=require('path'),fs=require('fs'),os=require('os');
function core(){ const npx=path.join(os.homedir(),'.npm/_npx'); for (const d of fs.readdirSync(npx)) { try { return require(path.join(npx,d,'node_modules/playwright-core')); } catch(e){} } }
function exe(){ const root=path.join(os.homedir(),'Library/Caches/ms-playwright'); for (const d of fs.readdirSync(root).sort().reverse()){ const p=path.join(root,d,'chrome-headless-shell-mac-arm64/chrome-headless-shell'); if (d.startsWith('chromium_headless_shell')&&fs.existsSync(p)) return p; } }
(async()=>{ const [url,out,w,wait]=process.argv.slice(2);
  const b=await core().chromium.launch({headless:true,executablePath:exe(),args:['--use-angle=metal','--enable-gpu','--hide-scrollbars','--force-color-profile=srgb']});
  const p=await b.newPage({viewport:{width:+(w||1920),height:1080}});
  p.on('pageerror',e=>console.log('[pageerror]',e.message));
  await p.goto(url,{waitUntil:'load',timeout:20000}); await p.waitForTimeout(+(wait||4000));
  const fps = await p.evaluate(()=>{ const f=document.querySelector('#scene'); return (f&&f.contentWindow.__fps)||window.__fps; }).catch(()=>null);
  await p.screenshot({path:out}); console.log(out,'fps',fps); await b.close(); })();
