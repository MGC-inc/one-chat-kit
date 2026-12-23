"""recall と toolbox が共通で読む設定。個人の名前や場所はコードに書かず、全部ここから読む。

  設定     ~/.config/one-chat-kit/registry.json   （ONE_CHAT_KIT_CONFIG で変えられる。registry.yaml も可）
  データ   ~/.local/share/one-chat-kit/           （ONE_CHAT_KIT_DATA で変えられる）

設定ファイルは無くても動く。書いた項目だけが、下の初期値より優先される。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
from pathlib import Path
from typing import Any

HOME = Path.home()
HERE = Path(__file__).resolve().parent
KIT = HERE.parent
CONFIG_DIR = Path(os.environ.get("ONE_CHAT_KIT_CONFIG") or HOME / ".config" / "one-chat-kit").expanduser()
DATA_DIR = Path(os.environ.get("ONE_CHAT_KIT_DATA") or HOME / ".local" / "share" / "one-chat-kit").expanduser()
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser()
REGISTRY_PATH = next((CONFIG_DIR / name for name in ("registry.json", "registry.yaml", "registry.yml") if (CONFIG_DIR / name).exists()),
                     CONFIG_DIR / "registry.json")

DEFAULTS: dict[str, Any] = {
    "conversation_index": {
        "db_path": str(DATA_DIR / "agent-memory.db"),
        "embedding_model": "bge-m3",
        "ollama_url": "http://localhost:11434/api/embeddings",
        "ollama_keep_alive": "5m",
        "embedding_batch_size": 32,
        "embedding_concurrency": 1,
        "max_content_chars": 1600,
        "chunk_overlap_chars": 240,
        "vector_weight": 0.65,
        "text_weight": 0.35,
        "default_limit": 10,
        # 言葉が一つも合わないとき、意味がどれだけ近ければ出すか。関係ないものが混ざるなら上げる（0〜1）
        "min_vector_only_score": 0.55,
        # true にすると、コマンドの出力や読んだファイルの中身も索引に入れる（大きくなり、雑音も増える）
        "include_tool_output": False,
    },
    "conversation_sources": {
        "claude": {
            "history_path": str(CLAUDE_HOME / "history.jsonl"),
            "projects_root": str(CLAUDE_HOME / "projects"),
            # アカウントを分けている人は、ほかの置き場所をここに足す（* が使える）
            "extra_projects_roots": [],
            "extra_history_paths": [],
        },
        "codex": {
            "index_path": str(CODEX_HOME / "session_index.jsonl"),
            "sessions_root": str(CODEX_HOME / "sessions"),
            "extra_sessions_roots": [str(CODEX_HOME / "archived_sessions")],
            "extra_index_paths": [],
        },
    },
    "knowledge_index": {"db_path": str(DATA_DIR / "agent-knowledge.db"), "max_content_chars": 1800, "chunk_overlap_chars": 260},
    "context_index": {
        "db_path": str(DATA_DIR / "agent-context.db"),
        "timezone": "Asia/Tokyo",
        "default_sources": ["chat"],
        "default_limit": 40,
        # auto: 自分のログイン済みの claude か codex のうち、ある方を使う。もう一方は予備
        "synthesis": {"provider": "auto", "model": "default", "timeout_seconds": 180},
    },
    # 資料の置き場。例: {"notes": {"time_model": "timeless"}}。timeless は「いつ書いたか」で絞らない資料
    "knowledge_sources": {},
}


def yaml_module() -> Any:
    try:
        import yaml
        return yaml
    except ImportError:
        pass
    try:    # 担当AIの側にある、PyYAML がなくても読める小さな読み取り役
        import sys

        sys.path.insert(0, str(KIT / "experts"))
        from expertlib import yamlite
        return yamlite
    except ImportError:
        raise SystemExit("YAML を読むには PyYAML が要ります（python3 -m pip install pyyaml）。JSON で書けば要りません。")


def read_data(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if path.suffix in {".yaml", ".yml"}:
        try:
            data = yaml_module().safe_load(text)
        except ValueError as exc:
            raise SystemExit(f"{path} が読めません: {exc}")
    else:
        try:
            data = json.loads(text or "{}")
        except ValueError as exc:
            raise SystemExit(f"{path} が JSON として読めません: {exc}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SystemExit(f"Invalid registry format: {path}")
    return data


def write_data(path: Path, data: dict[str, Any]) -> None:
    private_dir(path.parent)
    if path.suffix in {".yaml", ".yml"}:
        text = yaml_module().safe_dump(data, sort_keys=False, allow_unicode=True)
    else:
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value
    return base


def load_registry() -> dict[str, Any]:
    """初期値に、本人の設定を重ねたもの。"""
    return merge(copy.deepcopy(DEFAULTS), read_data(REGISTRY_PATH))


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def ollama_path() -> str | None:
    return shutil.which("ollama")


def ollama_ready(url: str) -> bool:
    """意味で探すための Ollama が、このパソコンで動いているか。"""
    from urllib import request

    try:
        with request.urlopen(url.split("/api/")[0] + "/api/version", timeout=2):
            return True
    except Exception:
        return False
