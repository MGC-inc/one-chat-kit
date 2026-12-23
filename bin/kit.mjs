#!/usr/bin/env node
// npx github:MGC-inc/one-chat-kit                      何が入っているかを見る
// npx github:MGC-inc/one-chat-kit add reddit-search    スキルを Claude Code（と Codex）に入れる
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const from = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'skills');
const skills = fs.readdirSync(from).filter(name => fs.existsSync(path.join(from, name, 'SKILL.md')));
const about = name => /^description: (.*)$/m.exec(fs.readFileSync(path.join(from, name, 'SKILL.md'), 'utf8'))?.[1] ?? '';
const [command = 'list', name, ...rest] = process.argv.slice(2), force = rest.includes('--force');

if (command === 'add' && skills.includes(name)) {
  const places = ['.claude', '.codex'].map(app => path.join(os.homedir(), app)).filter((home, i) => i === 0 || fs.existsSync(home));
  for (const home of places) {
    const to = path.join(home, 'skills', name);
    if (fs.existsSync(to) && !force) { console.log(`もう入っています: ${to}\n上書きするときは、最後に --force をつけてください。`); continue; }
    fs.cpSync(path.join(from, name), to, { recursive: true });
    console.log(`入れました: ${to}`);
  }
  console.log('新しいチャットを開いて、普通の言葉で頼むと使われます。例:「Redditで、MacのローカルAIを速くする方法を調べて」');
} else if (command === 'list') {
  // the tools, from the table in the README, which npm always brings along
  const readme = fs.readFileSync(path.join(from, '..', 'README.md'), 'utf8');
  const tools = [...readme.split('## スキル')[0].matchAll(/^\| ([^|]+) \| ([^|]+) \| \[`([^`]+)`\]/gm)];
  console.log('CLI（AIが使う小さなプログラム）と、ひな形\n');
  for (const [, tool, what, where] of tools) console.log(`・${tool}（${where}）\n  ${what}`);
  console.log(`\n使うには、Claude Code か Codex にこう頼みます。\n  https://github.com/MGC-inc/one-chat-kit を読んで、「${tools.find(t => t[3] === 'recall/')[1]}」を使えるようにして。何を変えるかを先に説明して。\n`);
  console.log('スキル（AIに渡す手順書。1行で入ります）\n');
  for (const skill of skills) console.log(`・${skill}\n  ${about(skill)}\n  入れる: npx github:MGC-inc/one-chat-kit add ${skill}`);
} else {
  console.error(`使えるのは: list / add <${skills.join(' | ')}> [--force]`);
  process.exit(2);
}
