#!/usr/bin/env bash
# Download the three quantized models (Qwen2.5 Instruct, Q4_K_M GGUF) and check their SHA-256.
set -euo pipefail
DIR=${RAHA_MODELS:-/opt/raha/models}
mkdir -p "$DIR"
cd "$DIR"
while read -r repo file sha; do
  if [ ! -f "$file" ]; then
    curl -L --fail -o "$file.part" "https://huggingface.co/$repo/resolve/main/$file"
    mv "$file.part" "$file"
  fi
  echo "$sha  $file" | sha256sum -c -
done <<'LIST'
Qwen/Qwen2.5-0.5B-Instruct-GGUF qwen2.5-0.5b-instruct-q4_k_m.gguf 74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db
Qwen/Qwen2.5-1.5B-Instruct-GGUF qwen2.5-1.5b-instruct-q4_k_m.gguf 6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e
Qwen/Qwen2.5-3B-Instruct-GGUF qwen2.5-3b-instruct-q4_k_m.gguf 626b4a6678b86442240e33df819e00132d3ba7dddfe1cdc4fbb18e0a9615c62d
LIST
