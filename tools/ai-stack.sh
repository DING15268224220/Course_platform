#!/usr/bin/env bash
# Run from the project folder in Ubuntu. Only the gateway binds a host port.
set -euo pipefail
cd "$(dirname "$0")/.."
export MODEL_DIR=/var/lib/course-platform-ai
dc() { docker compose -f compose.yaml -f compose.ai.yaml "$@"; }
case "$1" in
    hold) exec flock -n /run/course-platform-ai.lock docker wait "$(dc ps -q gateway)" ;;
    stop) dc down; exit ;;
    status) dc ps -a; exit ;;
    start|build) ;;
    *) echo 'Expected start, build, status, hold or stop'; exit 2 ;;
esac
systemctl start docker
if [ ! -f .env ]; then
    COURSE_PORT=18080 python3 tools/cluster_env.py
fi
mkdir -p "$MODEL_DIR"
model="$MODEL_DIR/deepseek.gguf"
if [ ! -s "$model" ]; then
    url=https://huggingface.co/unsloth/DeepSeek-R1-0528-Qwen3-8B-GGUF/resolve/eb48357c179d34dbf515983f798dfb8752a0f261/DeepSeek-R1-0528-Qwen3-8B-Q4_K_M.gguf
    curl -fL --retry 3 -C - "$url" -o "$model.part"
    echo "a86349a4180c4e6bb43f874c29c404fa2be3f90b15509bd6d86f697dba724ec1  $model.part" | sha256sum -c -
    mv "$model.part" "$model"
fi
if [ "$1" = build ] || ! docker image inspect course-platform-ai-app:local >/dev/null 2>&1; then
    dc build init
fi
dc up -d --no-build
port=$(sed -n 's/^COURSE_PORT=//p' .env | tr -d '\r')
for i in $(seq 1 60); do
    if curl --noproxy '*' -fsS "http://127.0.0.1:$port/api/health" >/dev/null &&
        [ "$(docker inspect -f '{{.State.Health.Status}}' "$(dc ps -q llm)")" = healthy ]; then
        echo "Course platform and local AI ready on http://127.0.0.1:$port"
        exit 0
    fi
    sleep 2
done
dc logs --tail=12 llm web1 gateway
exit 1
