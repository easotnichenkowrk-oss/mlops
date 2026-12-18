set -euo pipefail
cd "$(dirname "$0")/.."
models="$PWD/.models"
server="$models/llama/llama-server"

check_hash() {
  if command -v sha256sum >/dev/null; then
    printf '%s  %s\n' "$2" "$1" | sha256sum -c --status
  else
    printf '%s  %s\n' "$2" "$1" | shasum -a 256 -c --status
  fi
}

download() {
  local url=$1 file=$2 digest=$3
  if [[ ! -s "$file" ]]; then
    curl -fsSL --connect-timeout 20 --retry 2 -o "$file.part" "$url"
    check_hash "$file.part" "$digest"
    mv "$file.part" "$file"
  fi
}

weights() {
  mkdir -p "$models"
  download 'https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/a06e946bb6b655725eafa393f4a9745d460374c9/Qwen3-4B-Instruct-2507-Q4_K_M.gguf?download=true' \
    "$models/qwen.gguf" 3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597
  download 'https://huggingface.co/gpustack/bge-m3-GGUF/resolve/2d48f1737679ad900d5c26c5aad5410e9c70fdca/bge-m3-Q8_0.gguf?download=true' \
    "$models/bge.gguf" 950f4a8e5e19477a6d3c26d2f162233c20002c601f75e4b002e3239997821167
}

fetch() {
  [[ "$(uname -s)/$(uname -m)" == 'Darwin/arm64' ]] || return 1
  mkdir -p "$models"
  download 'https://github.com/ggml-org/llama.cpp/releases/download/b13435/llama-b13435-bin-macos-arm64.tar.gz' \
    "$models/llama.tar.gz" b8fc9481304339d3cc5f65765c15a586ac23685a889e7f1c0d72a2e3218240b4
  if [[ ! -x "$server" ]]; then
    mkdir -p "$models/llama"
    tar -xzf "$models/llama.tar.gz" --strip-components=1 -C "$models/llama"
  fi
  weights
}

running() {
  local pidfile=$1 pid command
  [[ -s "$pidfile" ]] || return 1
  pid=$(cat "$pidfile")
  command=$(ps -p "$pid" -o command=)
  [[ "$command" == "$server "* ]]
}

start() {
  local service=$1 port=$2
  shift 2
  if ! running "$models/$service.pid"; then
    if curl -sS --max-time 2 "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
      return 1
    fi
    python3 - "$models/$service.log" "$models/$service.pid" "$server" \
      --host 127.0.0.1 --port "$port" -ngl 99 -t 4 "$@" <<'PYTHON'
import subprocess
import sys
from pathlib import Path

log, pid, *command = sys.argv[1:]
with open(log, 'wb') as target:
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=target,
                               stderr=subprocess.STDOUT, start_new_session=True)
Path(pid).write_text(f'{process.pid}\n')
PYTHON
  fi
  for (( attempt=0; attempt<90; attempt++ )); do
    if curl -fsS --max-time 2 "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
      return 0
    fi
    running "$models/$service.pid" || break
    sleep 1
  done
  return 1
}

case "${1:-}" in
  weights) weights ;;
  fetch) fetch ;;
  up)
    fetch
    chat_port=$(sed -n 's/^LOCAL_CHAT_PORT=//p' .env 2>/dev/null | tail -n 1 || true)
    embed_port=$(sed -n 's/^LOCAL_EMBED_PORT=//p' .env 2>/dev/null | tail -n 1 || true)
    start qwen "${chat_port:-18080}" -m "$models/qwen.gguf" --alias qwen3-4b-instruct -c 32768 -np 4 -b 1024 -ub 256 --jinja
    start bge "${embed_port:-18081}" -m "$models/bge.gguf" --alias bge-m3 -c 8192 -np 1 -b 2048 -ub 2048 --embeddings --pooling cls
    ;;
  down)
    for service in qwen bge; do
      if running "$models/$service.pid"; then kill "$(cat "$models/$service.pid")"; fi
      rm -f "$models/$service.pid"
    done
    ;;
  *) exit 2 ;;
esac
