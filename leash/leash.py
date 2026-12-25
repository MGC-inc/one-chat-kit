#!/usr/bin/env python3
"""AIに仕事を少しずつ渡すCLI（手綱を握る役）

何百件、何千件もの「読まないと決められない仕事」を、一つのAIに続けてやってもらうためのもの。
順番、分かれ道、答えてよい言葉はこのプログラムが持つ。AIは、渡された分を読んで答えるだけ。

  start  <job.json> <data.csv>   粗いふるいにかけて、仕事を始める（ここではAIを使わない）
  next   --as <名前>             次の数件と、その段階で要る説明だけを出す
  save   --as <名前> 3=変更 …    答えを受け取る。決まりに合わなければ、理由を言って受け取らない
  status                         いまどの段階か、あと何件か
  test   <job.json>              決まりが壊れていないかを、答えの分かっている例で確かめる（回帰テスト）

段階:  ふるい → 分ける → 見直す（別のAI） → 終わり
"""
import csv
import json
import random
import re
import sys
from pathlib import Path

HOME = Path('.leash')
STATE = HOME / 'state.json'
# どこから、どこへ進んでよいか。ここに書いていない道は通れない。AIはこの表を変えられない
FLOW = {'screen': 'sort', 'sort': 'check', 'check': 'done'}
NAMES = {'screen': 'ふるい', 'sort': '分ける', 'check': '見直す', 'done': '終わり'}   # 同じ段階は、いつも同じ名前で呼ぶ
REMIND = 10   # 長い説明は初めの一回だけ。あとは、この回数ごとに出し直す（毎回読ませると、その分だけ使う量が増える）


class No(Exception):
    """受け取れない理由。AIはこれを読んで、自分で直す"""


def load_job(path):
    job = json.loads(Path(path).read_text(encoding='utf-8'))
    missing = [k for k in ('question', 'choices') if not job.get(k)]
    if missing:
        raise No(f'{path} に {", ".join(missing)} がありません')
    for rule in job.get('rules', []):
        re.compile(rule['match'])
        if rule['answer'] not in job['choices']:
            raise No(f'ふるいの答え「{rule["answer"]}」が choices にありません')
    return job


def screen(job, text):
    """粗いふるい。言葉を読まなくても決まるものは、AIに渡さない"""
    for rule in job.get('rules', []):
        if re.search(rule['match'], text):
            return rule['answer']
    return None


def start(job_path, data_path):
    if STATE.exists():
        raise No('前の仕事が残っています。終わっていれば .leash フォルダを別の場所へ移してから始めてください')
    job = load_job(job_path)
    with open(data_path, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    if not rows or 'text' not in rows[0]:
        raise No('データの1行目に text という列が要ります')
    items, seen = {}, {}
    for n, row in enumerate(rows, 1):
        text = (row['text'] or '').strip()
        item = {'text': text, 'answer': None, 'by': None}
        if not text:
            item.update(answer='（空欄）', by='ふるい')
        elif text in seen:
            item.update(same_as=seen[text], by='ふるい')   # 同じ文は一度だけ読む
        else:
            seen[text] = str(n)
            answer = screen(job, text)
            if answer:
                item.update(answer=answer, by='ふるい')
        items[str(n)] = item
    state = {'stage': 'screen', 'job': job, 'items': items, 'batch': [], 'holder': None, 'checks': {}, 'sample': [], 'told': {}}
    advance(state)
    return state


def left(state):
    if state['stage'] == 'sort':
        return [i for i, x in state['items'].items() if not x['by']]
    if state['stage'] == 'check':
        return [i for i in state['sample'] if i not in state['checks']]
    return []


def advance(state):
    """段階を進めるのは、いつもここ。AIが「終わりました」と言っても進まない。残りがゼロなら進む"""
    while state['stage'] in FLOW and not left(state):
        state['stage'] = FLOW[state['stage']]
        if state['stage'] == 'check':
            read = [i for i, x in state['items'].items() if x['by'] and x['by'] != 'ふるい']
            share = float(state['job'].get('check_share', 0.2))
            state['sample'] = sorted(random.Random(0).sample(read, min(len(read), max(1, round(len(read) * share)))) if read and share else [], key=int)
        if state['stage'] == 'done':
            finish(state)


def finish(state):
    for i, second in state['checks'].items():
        x = state['items'][i]
        if x['answer'] != second:
            x.update(first=x['answer'], second=second, answer='（人が決める）')
    for x in state['items'].values():
        if x.get('same_as'):
            x['answer'] = state['items'][x['same_as']]['answer']


def next_batch(state, who):
    if state['stage'] == 'done':
        return '終わりました。結果は .leash/result.csv です。'
    if state['stage'] == 'check' and who in {x['by'] for x in state['items'].values()}:
        raise No('見直しは、分けた人とは別のAIがします。新しいチャットで、違う名前を使ってください')
    if state['batch'] and state['holder'] != who:
        raise No(f'いまは {state["holder"]} が、いまの分を受け取っています')
    state['batch'] = state['batch'] or left(state)[:int(state['job'].get('batch', 20))]
    state['holder'] = who
    job = state['job']
    lines = [f'# 段階: {NAMES[state["stage"]]}　残り {len(left(state))}件', '']
    if state['stage'] == 'check':
        lines += ['前の人の答えは見せません。自分の目で決めてください。', '']
    key = f'{state["stage"]}:{who}'
    if state['told'].get(key, 0) % REMIND == 0:
        if job.get('context'):
            lines += ['## 知っておくこと', job['context'], '']
        lines += ['## 決めること', job['question'], '', '## 答えてよい言葉']
        lines += [f'- {name}: {about}' for name, about in job['choices'].items()]
    else:
        lines += ['決めることは前と同じ。答えてよい言葉: ' + ' / '.join(job['choices'])]
    state['told'][key] = state['told'].get(key, 0) + 1
    lines += ['', '## 今回の分']
    lines += [f'{i}: {state["items"][i]["text"]}' for i in state['batch']]
    lines += ['', '## 返し方', f'save --as {who} ' + ' '.join(f'{i}=…' for i in state['batch'][:3]) + (' …（全部）' if len(state['batch']) > 3 else '')]
    return '\n'.join(lines)


def save_batch(state, who, pairs):
    if pairs[:2] == ['save', '--as']:   # スクリプトから頼むと、AIは「返し方」の命令ごと写して返すことがある
        pairs = pairs[3:]
    if not state['batch'] or state['holder'] != who:
        raise No('先に next で次の分を受け取ってください')
    answers = {}
    for pair in pairs:
        i, eq, answer = pair.partition('=')
        if not eq:
            raise No(f'「{pair}」は 番号=答え の形ではありません')
        if i not in state['batch']:
            raise No(f'{i} は、今回渡した分にありません')
        if answer not in state['job']['choices']:
            raise No(f'{i} の「{answer}」は使えません。使えるのは: {" / ".join(state["job"]["choices"])}')
        if i in answers:
            raise No(f'{i} が二回あります')
        answers[i] = answer
    lost = [i for i in state['batch'] if i not in answers]
    if lost:
        raise No(f'答えのないものがあります: {", ".join(lost)}。今回の分を、まとめて返してください')
    for i, answer in answers.items():
        if state['stage'] == 'sort':
            state['items'][i].update(answer=answer, by=who)
        else:
            state['checks'][i] = answer
    state['batch'], state['holder'] = [], None
    advance(state)


def what_next(state, who, stage):
    """次にすることを、いつもこちらから言う。AIに考えさせると、途中でやめたり、違うことを始めたりする"""
    if state['stage'] == stage:
        return f'次にすること: next --as {who} で、続きを受け取る（残り {len(left(state))}件）'
    if state['stage'] == 'check':
        return 'あなたの仕事は、ここで全部終わりです。見直しは別のAIがします。'
    return '全部終わりました。結果: .leash/result.csv'


def write(state):
    HOME.mkdir(exist_ok=True)
    fresh = STATE.with_suffix('.new')
    fresh.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    fresh.replace(STATE)      # 途中で止まっても、半分だけ書かれたファイルを残さない
    if state['stage'] == 'done':
        with open(HOME / 'result.csv', 'w', encoding='utf-8-sig', newline='') as f:
            out = csv.writer(f)
            out.writerow(['番号', '文', '答え', '決めた人', '一回目', '見直し'])
            for i, x in state['items'].items():
                out.writerow([i, x['text'], x['answer'], x['by'], x.get('first', ''), x.get('second', '')])


def read():
    if not STATE.exists():
        raise No('まだ始まっていません。start <job.json> <data.csv> から')
    return json.loads(STATE.read_text(encoding='utf-8'))


def status(state):
    x = state['items'].values()
    text = f'段階: {NAMES[state["stage"]]}　全部で {len(x)}件、ふるいで済んだもの {sum(1 for i in x if i["by"] == "ふるい")}件、残り {len(left(state))}件'
    if state['stage'] == 'done':
        text += f'、人が決めるもの {sum(1 for i in x if i["answer"] == "（人が決める）")}件\n結果: {HOME / "result.csv"}'
    return text


def test(job_path):
    """ふるいを書き換えたら、毎回これを流す。AIは使わないので、同じ例なら必ず同じ結果になる"""
    job, bad = load_job(job_path), []
    for example in job.get('tests', []):
        got = screen(job, example['text'])
        if got != example['screen']:
            bad.append(f'「{example["text"]}」: {example["screen"] or "AIに渡す"} のはずが、{got or "AIに渡す"}')
    if bad:
        raise No('前にできていたことが、できなくなっています\n' + '\n'.join(bad))
    return f'{len(job.get("tests", []))}件とも、前と同じです'


def main(args):
    command, rest = (args[0] if args else ''), args[1:]
    who = None
    if '--as' in rest:
        at = rest.index('--as')
        who = rest[at + 1] if at + 1 < len(rest) else None
        rest = rest[:at] + rest[at + 2:]
    if command == 'start' and len(rest) == 2:
        state = start(*rest)
        write(state)
        return status(state)
    if command == 'test' and len(rest) == 1:
        return test(rest[0])
    if command == 'status':
        return status(read())
    if command in ('next', 'save'):
        if not who or who == 'ふるい':
            raise No('--as に、あなたの名前を付けてください（例: --as ichigo）')
        state = read()
        if command == 'next':
            text = next_batch(state, who)
        else:
            stage = state['stage']
            save_batch(state, who, rest)
            text = '受け取りました。\n' + what_next(state, who, stage)
        write(state)
        return text
    return __doc__


if __name__ == '__main__':
    try:
        print(main(sys.argv[1:]))
    except No as reason:
        print(f'受け取れません: {reason}', file=sys.stderr)
        sys.exit(1)
