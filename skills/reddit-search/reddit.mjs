#!/usr/bin/env node
// Redditを読むCLI: node reddit.mjs "search words" ["more words" ...]
//
// 自分のパソコンのChromeを、これ専用の設定で開いて、検索結果と上位のコメントを文字で出します。普段のログインや履歴には触りません。
// 読むだけ。ログイン、投稿、投票はしません。人が読むくらいの間隔（9〜13秒に1ページ）で開き、
// 初めてのときは、Redditが「人間ですか」と確認を出します。開いた窓で、あなたが答えてください（3分待ちます）。
// 一度済ませると覚えています。このCLIが代わりに答えることはありません。
//   SUB=LocalLLaMA  この掲示板の中だけを探す        TIME=month  week / month / year / all
//   PER_SEARCH=3    一つの検索で読む投稿の数（8まで） CHROME=/path/to/chrome
//   BODY_CHARS=1500 投稿の本文を何文字まで出すか（切れたところには印が付く）
//   OUT=ファイル     出力を画面とファイルの両方に書く（前の中身は消えます）
//   GAP_MS=9000     ページの間隔を長くする（9秒より短くはできません）
//   PORT=9222       すでに開いているChrome（--remote-debugging-port つき）を使う
// Node 22以上。ほかに入れるものはありません。
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const words = process.argv.slice(2).filter(w => w.trim());
if (!words.length || words[0] === '--help') { console.error('使い方: node reddit.mjs "search words" ["more words" ...]'); process.exit(2); }
if (typeof WebSocket === 'undefined') { console.error(`Node 22以上が必要です（今は ${process.version}）`); process.exit(2); }
const { SUB = '', TIME = 'year' } = process.env, PER_SEARCH = Math.min(Number(process.env.PER_SEARCH) || 3, 8);
if (SUB && !/^\w+$/.test(SUB)) { console.error('SUB は掲示板の名前だけを書いてください（例: SUB=LocalLLaMA）'); process.exit(2); }

const sleep = ms => new Promise(ok => setTimeout(ok, ms));
const chrome = [process.env.CHROME, '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/usr/bin/google-chrome', '/usr/bin/chromium',
  ...['PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'].map(k => process.env[k] && path.join(process.env[k], 'Google/Chrome/Application/chrome.exe'))].find(p => p && fs.existsSync(p));
const PORT = Number(process.env.PORT) || 0;
if (!PORT && !chrome) { console.error('Google Chrome が見つかりません。CHROME=場所 で教えてください'); process.exit(3); }

const home = path.join(os.homedir(), '.cache', 'one-chat-kit', 'reddit-chrome'), portFile = path.join(home, 'DevToolsActivePort');
const BODY_CHARS = Math.min(Number(process.env.BODY_CHARS) || 1500, 40000), GAP = Math.max(Number(process.env.GAP_MS) || 9000, 9000);
const OUT = process.env.OUT;
if (OUT) try { fs.mkdirSync(path.dirname(path.resolve(OUT)), { recursive: true }); fs.writeFileSync(OUT, ''); }
  catch (error) { console.error(`OUT に書けません: ${error.message}`); process.exit(2); }
const say = line => { console.log(line); if (OUT) fs.appendFileSync(OUT, `${line}\n`); };
let browser;
if (!PORT) {
  fs.mkdirSync(home, { recursive: true }); fs.rmSync(portFile, { force: true });
  browser = spawn(chrome, [`--user-data-dir=${home}`, '--remote-debugging-port=0', '--no-first-run', '--no-default-browser-check', '--mute-audio', '--window-size=900,800', 'about:blank'], { stdio: 'ignore' });
}
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => { browser?.kill(); process.exit(130); });   // no Chrome left behind
let code = 0, ws, base, tab, searched = 0, got = 0, missed = 0;
const waiting = new Map();
let id = 0;
const send = (method, params = {}, ms = 25000) => new Promise((ok, no) => {
  const n = ++id, timer = setTimeout(() => { if (waiting.delete(n)) no(new Error(`${method} timed out`)); }, ms);
  waiting.set(n, d => { clearTimeout(timer); ok(d); });
  ws.send(JSON.stringify({ id: n, method, params }));
});
const inPage = async fn => (await send('Runtime.evaluate', { expression: `(${fn})()`, returnByValue: true, awaitPromise: true })).result?.result?.value;
let last = 0;
async function open(url, ready) {
  await sleep(Math.max(0, last + GAP + Math.random() * 4000 - Date.now()));
  last = Date.now();
  await send('Page.navigate', { url }, 30000);
  for (let i = 0; i < 20; i++) { await sleep(1000); if (await inPage(ready).catch(() => false)) return true; }
  return false;
}
const oneLine = (text, most) => { const t = (text ?? '').trim().replace(/\s+/g, ' '); return t.length > most ? `${t.slice(0, most)} …(切れています)` : t; };
const refused = async () => /captcha|prove your humanity|blocked by network/i.test(await inPage('() => location.href + " " + document.title + " " + document.body.innerText.slice(0, 300)').catch(() => '') ?? '');
async function person() {   // the check is for a person, so a person answers it
  if (!await refused()) return false;
  if (!PORT) {
    console.error('Redditが「人間ですか」と確認を出しています。開いたChromeの窓で答えてください。3分待ちます。');
    for (let i = 0; i < 90; i++) { await sleep(2000); if (!await refused()) { await sleep(2000); return true; } }
  }
  throw new Error('Redditの確認が済んでいないので、止めました。パソコンの前にいるときに、もう一度実行してください');
}
try {
  for (let i = 0; i < 40 && !PORT && !fs.existsSync(portFile); i++) await sleep(250);
  if (!PORT && !fs.existsSync(portFile)) throw new Error('Chromeを開けませんでした');
  base = `http://127.0.0.1:${PORT || fs.readFileSync(portFile, 'utf8').split('\n')[0]}`;
  tab = await fetch(`${base}/json/new?about:blank`, { method: 'PUT' }).then(r => r.json())
    .catch(() => { code = 3; throw new Error(`${base} のChromeにつながりません（隔離された環境の中では、つながれないことがあります）`); });
  ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((ok, no) => { ws.onopen = ok; ws.onerror = () => no(new Error('Chromeとつながりませんでした')); });
  ws.onmessage = m => { const d = JSON.parse(m.data); waiting.get(d.id)?.(d); waiting.delete(d.id); };
  await send('Page.enable');
  const seen = new Set();
  for (const q of words) {
    say(`\n##### SEARCH: ${q}${SUB ? `  (r/${SUB})` : ''}`);
    const search = () => open(`https://www.reddit.com/${SUB ? `r/${SUB}/` : ''}search/?q=${encodeURIComponent(q)}&type=posts&sort=relevance&t=${encodeURIComponent(TIME)}`,
      `() => document.querySelectorAll('a[href*="/comments/"]').length > 2`);
    let ready = await search();
    if (await person()) ready = await search();
    if (!ready) say(`not ready: ${oneLine(await inPage('() => location.href.split("?")[0] + " | " + document.body.innerText.slice(0, 160)').catch(() => ''), 240)}`);
    const hits = await inPage(`() => { const m = new Map(); for (const a of document.querySelectorAll('a[href*="/comments/"]')) { const h = a.href.split('?')[0], t = (a.innerText || a.getAttribute('aria-label') || '').trim(); if (t.length > 10 && !m.has(h)) m.set(h, t); } return [...m]; }`) ?? [];
    say(`${hits.length} posts found`);
    searched++;
    let read = 0;
    for (const [href, title] of hits) {
      if (read >= PER_SEARCH) break;
      if (seen.has(href)) continue;
      seen.add(href); read++;
      const openPost = () => open(href, `() => !!document.querySelector('shreddit-post') && document.querySelectorAll('shreddit-comment').length > 0`);
      await openPost();
      if (await person()) await openPost();
      const post = await inPage(`() => { const p = document.querySelector('shreddit-post'), at = k => p?.getAttribute(k); return { sub: at('subreddit-prefixed-name'), score: at('score'), count: at('comment-count'), when: at('created-timestamp')?.slice(0, 10),
        body: p?.querySelector('[slot="text-body"]')?.innerText, comments: [...document.querySelectorAll('shreddit-comment')].slice(0, 14).map(c => [c.getAttribute('score'), c.querySelector('[slot="comment"]')?.innerText]) }; }`);
      if (!post?.sub) { missed++; say(`\n--- ${oneLine(title, 110)}\n${href}\n(could not be read)`); continue; }
      got++;
      say(`\n--- ${oneLine(title, 110)}\n${href}\n${post.sub} | score ${post.score} | comments ${post.count} | ${post.when}`);
      if (post.body?.trim()) say(`POST: ${oneLine(post.body, BODY_CHARS)}`);
      for (const [score, text] of post.comments) if (text?.trim()) say(`[${score}] ${oneLine(text, 400)}`);
    }
  }
} catch (error) { say(`STOPPED: ${error.message}`); code ||= 1; }
finally {
  say(`\n##### DONE: searches ${searched}/${words.length} | posts read ${got} | not read ${missed}`);
  if (tab) await fetch(`${base}/json/close/${tab.id}`).catch(() => {});
  if (ws && browser) await send('Browser.close', {}, 3000).catch(() => {});   // only the Chrome this program opened
  ws?.close(); browser?.kill();
}
process.stdout.write('', () => process.exit(code));   // let a long piped output finish
