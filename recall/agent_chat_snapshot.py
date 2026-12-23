#!/usr/bin/env python3
"""Portable, read-only chat snapshot search and explicitly scoped local exports.
Never bootstraps Mac transcript discovery, enrolls a network, or uploads data.
"""
from __future__ import annotations
import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

from agent_convo_index import init_db
from search_agent_convos import search_database

def connect(path):
    path=Path(path).resolve()
    if not path.is_file():raise ValueError('Snapshot/source database missing; no automatic indexing is performed')
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db

def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as file:
        for block in iter(lambda:file.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def validate(path):
    with connect(path) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('Snapshot integrity check failed')
        columns={row['name'] for row in db.execute('PRAGMA table_info(convo_entries)')}
        if not {'id','provider','session_id','title','content','kind','role','embedding'}<=columns:raise ValueError('Unsupported chat snapshot schema')
        db.execute("SELECT rowid FROM convo_entries_fts WHERE convo_entries_fts MATCH 'snapshotvalidation' LIMIT 1").fetchall()
        count=db.execute('SELECT count(*) FROM convo_entries').fetchone()[0]
    return {'rows':count,'bytes':Path(path).stat().st_size,'sha256':digest(path)}

def search(path,query,limit=10,assistant=False,provider='all'):
    with connect(path) as db:
        matches=search_database(db,query,provider=provider,include_assistant=assistant,limit=limit,semantic=False,text_only=True,index_config={'text_weight':1.0,'vector_weight':0.0},exclude_sessions=[])
    return [asdict(item) for item in matches]

SECRET=re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|AKIA[0-9A-Z]{16}|sk-(?:proj-)?[A-Za-z0-9_-]{40,}|(?i:bearer)\s+[A-Za-z0-9_.-]{24,}')

def export(source,output,sessions):
    output=Path(output).resolve()
    if output.exists():raise ValueError('Output already exists; create a new versioned snapshot')
    if not sessions:raise ValueError('Explicit reviewed session IDs are required; full-history export is unavailable')
    output.parent.mkdir(parents=True,exist_ok=True)
    with connect(source) as db, tempfile.TemporaryDirectory(prefix='chat-snapshot-',dir=output.parent) as tmp:
        db.execute('BEGIN') # consistent SQLite read snapshot, including committed WAL data
        holes=','.join('?' for _ in sessions)
        rows=db.execute(f'SELECT * FROM convo_entries WHERE session_id IN ({holes}) AND kind IN (\'user\',\'assistant\') ORDER BY id',sessions).fetchall()
        if not rows:raise ValueError('Selected sessions contain no searchable user/assistant messages')
        present={row['session_id'] for row in rows}
        if present!=set(sessions):raise ValueError('One or more selected sessions are missing')
        for row in rows:
            if SECRET.search((row['title'] or '')+'\n'+row['content']):raise ValueError('Possible credential in selected session; review/redact locally before export. No values printed.')
        destination=Path(tmp)/'snapshot.sqlite'
        with sqlite3.connect(destination) as out:
            init_db(out)
            # Do not export embeddings, original file paths/cwd, indexed_files state,
            # tool output records, configuration, or source transcript files.
            fields=['provider','session_id','title','timestamp','timestamp_epoch','date_local','week_local','kind','role','content']
            sql='INSERT INTO convo_entries ('+','.join(fields)+',file_path,cwd,embedding) VALUES ('+','.join('?' for _ in fields)+",'','',NULL)"
            for row in rows:out.execute(sql,[row[field] for field in fields])
            out.commit()
            out.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            out.execute('PRAGMA journal_mode=DELETE')
        metadata=validate(destination)
        destination.replace(output)
    metadata['session_count']=len(set(sessions));metadata['contains']='reviewed user/assistant text only; no embeddings or transcript files'
    Path(str(output)+'.manifest.json').write_text(json.dumps(metadata,indent=2)+'\n')
    return metadata

def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='action',required=True)
    s=sub.add_parser('search');s.add_argument('--db',required=True);s.add_argument('query');s.add_argument('--limit',type=int,default=10);s.add_argument('--assistant',action='store_true');s.add_argument('--provider',choices=['all','claude','codex'],default='all')
    v=sub.add_parser('validate');v.add_argument('--db',required=True)
    e=sub.add_parser('export');e.add_argument('--source-db',required=True);e.add_argument('--output',required=True);e.add_argument('--session-id',action='append',required=True)
    args=parser.parse_args()
    try:
        if args.action=='search': result=search(args.db,args.query,args.limit,args.assistant,args.provider)
        elif args.action=='validate':result=validate(args.db)
        else:result=export(args.source_db,args.output,args.session_id)
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    except (ValueError,OSError,sqlite3.Error) as exc:print('STOP:',exc,file=sys.stderr);return 1
if __name__=='__main__':sys.exit(main())
