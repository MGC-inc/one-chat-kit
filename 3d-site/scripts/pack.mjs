// 自分のモデルを、このページで使える形にする。使い方: npm run pack-model -- /path/to/model.glb [名前]
// 軽くして public/models/ に置き、部品の名前を出し、machines.js に貼る下書きを作る。
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';

const [file, given] = process.argv.slice(2);
if (!file || !/\.glb$/i.test(file) || !fs.existsSync(file)) { console.error('使い方: npm run pack-model -- /path/to/model.glb [名前]'); process.exit(2); }
const id = (given ?? path.basename(file, path.extname(file))).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'model';
const root = path.resolve(import.meta.dirname, '..'), out = path.join(root, 'public/models', `${id}.glb`);
if (fs.existsSync(out) && !process.argv.includes('--force')) { console.error(`${id} はもうあります。別の名前にするか、最後に --force をつけてください。`); process.exit(1); }

// Draco makes the shapes small and leaves every part's place alone, so the moving parts still fit
const done = spawnSync(path.join(root, 'node_modules/.bin/gltf-transform'), ['draco', path.resolve(file), out], { encoding: 'utf8' });
if (done.status !== 0) { console.error(done.stderr || '軽くできませんでした。先に npm install をしてください。'); process.exit(1); }
const motion = file.replace(/\.glb$/i, '.json'), moving = fs.existsSync(motion);
if (moving) fs.copyFileSync(motion, out.replace(/\.glb$/, '.json'));

const raw = fs.readFileSync(file), scene = JSON.parse(raw.subarray(20, 20 + raw.readUInt32LE(12)).toString('utf8'));   // the first piece of a .glb is its list of contents
const parts = scene.nodes.filter(n => n.mesh !== undefined).map(n => n.name ?? ''), named = parts.filter(Boolean), kb = f => Math.round(fs.statSync(f).size / 1024);
console.log(`${out}\n${kb(file)} KB を ${kb(out)} KB にしました。部品は ${parts.length} 個です。\n${named.join(', ')}\n`);
if (parts.length < 2) console.log('部品が一つのかたまりなので、ばらせません。モデルを作るAIに「部品を一つずつ分けて、名前を付けて」と頼み直してください。\n');
if (named.length < parts.length) console.log(`名前のない部品が ${parts.length - named.length} 個あります。名前がない部品は、動かしたり番号を付けたりできません。\n`);
console.log(`src/machines.js に足す下書き:
  { id: '${id}', trade: '分類', name: '名前', yaw: 30, tilt: 12, burst: [1, 1, 1], run: 'on', speed: 60,${moving ? '' : `
    moves: { '${named[1] ?? named[0] ?? '部品の名前'}': { turn: 1, axis: [0, 1, 0] } },`}
    about: '何をする物か。', said: '頼んだ言葉。', use: 'どこで使えるか。', note: 'まだ確かめていないこと。',
    parts: [${named.slice(0, 5).map(n => `['${n}', '見せる名前', 'ひとこと']`).join(', ')}] },`);
