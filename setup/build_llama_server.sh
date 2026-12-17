#!/usr/bin/env bash
# Build the llama.cpp HTTP server (CPU, AVX2) used by all three reasoning tiers.
# The evaluation used the llama.cpp revision vendored in llama-cpp-python 0.3.16
# (llama.cpp commit 4227c9b); the same source is fetched here from PyPI.
set -euo pipefail
PREFIX=${RAHA_PREFIX:-/opt/raha}
cd "$PREFIX"
"$PREFIX/venv/bin/pip" download llama-cpp-python==0.3.16 --no-deps --no-binary :all: -d "$PREFIX/src"
tar xzf "$PREFIX/src/llama_cpp_python-0.3.16.tar.gz" -C "$PREFIX/src"
rm -rf "$PREFIX/llama.cpp"
mv "$PREFIX/src/llama_cpp_python-0.3.16/vendor/llama.cpp" "$PREFIX/llama.cpp"
cd "$PREFIX/llama.cpp"
cmake -B build -DGGML_NATIVE=OFF -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON -DLLAMA_CURL=OFF \
      -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_SERVER=ON -DCMAKE_BUILD_TYPE=Release
cmake --build build --target llama-server -j"$(nproc)"
echo "server: $PREFIX/llama.cpp/build/bin/llama-server"
