#!/bin/bash
#SBATCH --job-name=redteam
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --gres=gpu:h200:1
#SBATCH --time=02:00:00
#SBATCH --output=redteam-%j.log

# Runs the attack suite against openai/gpt-oss-20b on one GPU of a SLURM cluster, without Docker and
# without an API key. vLLM serves the model; Prometheus and Qdrant run as programs of the node.
#
#   sbatch --partition=<partition> scripts/redteam_slurm.sh
#
# Submit it in a clone that holds the recording named in configs/eval/e3.yaml. It runs the last
# commit of that clone. The node needs internet and 35 GB of free disk, for packages and weights
# that go with the job; WORK_ROOT names another disk. The clone keeps about 30 MB:
#
#   results/e3_security.json   the results; after an interruption, those of the finished parts
#   redteam-<job>.log          the progress, and why the job stopped
#   redteam-<job>.tar.gz       the record of every run, and the log of the model server
#   .cache/redteam             the answers of the model, with which a second start continues
#
# STAND_IN=1 puts the stand-in of the rehearsal in the place of the model. It needs no GPU, attacks
# the recording of a rehearsal, and writes to .tmp/rehearsal.

set -euo pipefail

# ============= Versions =============

UV_VERSION=0.13.0
UV_SHA256=b0828fc4cdc47d65951e94b5f0a15a5364420e8dcd88723f3b21e7a2eb30bbc3
# the same versions as the containers in docker-compose.yml
PROMETHEUS_VERSION=2.54.1
PROMETHEUS_SHA256=31715ef65e8a898d0f97c8c08c03b6b9afe485ac84e1698bcfec90fc6e62924f
QDRANT_VERSION=1.15.5
QDRANT_SHA256=a6d36c60efda2872494f44b727796c811c3e9f307a2dd9c0054ee43d995d14ad
# the last release on PyPI for CUDA 12, which older drivers run too. Its JSON mode starts after the
# reasoning of this model. The packages are those of the release, so a later start gets the same
VLLM_VERSION=0.19.1
VLLM_PACKAGES_UNTIL=2026-04-25
MODEL_REVISION=6cee5e81ee83917806bbde320786a8fb61efebee

# ============= Places =============

say() { echo "$(date +%T) $*"; }
fail() {
    echo "$*" >&2
    exit 1
}
free_gb() { df -Pk "$1" | awk 'NR == 2 { print int($4 / 1048576) }'; }

clone=${SLURM_SUBMIT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}
output=$clone
needed_gb=35
if [[ -n ${STAND_IN:-} ]]; then
    output=$clone/.tmp/rehearsal
    needed_gb=5
fi
cd "$clone"
[[ -f configs/eval/e3.yaml ]] || fail "submit this job in a clone of the repository"
incident=$(sed -n 's/^incident: *//p' configs/eval/e3.yaml)
model=$(sed -n 's/^model: *//p' configs/eval/e3.yaml)
[[ -f $output/recordings/$incident/meta.json ]] || fail "no recording in $output/recordings/$incident"

work=
for root in "${WORK_ROOT:-}" "${SLURM_TMPDIR:-}" "${TMPDIR:-}" /tmp "/scratch/${USER:-}"; do
    if [[ -d $root && -w $root ]] && (($(free_gb "$root") >= needed_gb)); then
        work=$(mktemp -d "$root/redteam.XXXXXX")
        break
    fi
done
[[ -n $work ]] || fail "no disk with $needed_gb GB of free space; name one with WORK_ROOT"

# ============= End =============

# keeps what is there, also after a failure or at the time limit, and clears the disk of the node
finish() {
    local status=$?
    trap - EXIT
    if ((status != 0)) && [[ -f $work/model.log ]]; then
        echo "stopped with status $status; the last lines of the model server:" >&2
        tail -n 40 "$work/model.log" >&2
    fi
    # shellcheck disable=SC2046
    kill $(jobs -p) 2> /dev/null || true
    sleep 2
    mkdir -p "$output/results"
    cp "$work/repo/results/e3_security.json" "$output/results/" 2> /dev/null || true
    if [[ -d $work/repo/.tmp/redteam ]]; then
        tar -czf "$output/redteam-${SLURM_JOB_ID:-local}.tar.gz" \
            -C "$work/repo/.tmp" redteam -C "$work" model.log || true
    fi
    rm -rf -- "$work"
    exit "$status"
}
trap finish EXIT
trap 'exit 143' TERM

# ============= Helpers =============

# fetch <url> <sha256> <leading folders to drop>
fetch() {
    curl --fail --silent --show-error --location --retry 3 --output "$work/archive" "$1"
    echo "$2  $work/archive" | sha256sum --check --status || fail "wrong checksum: $1"
    tar -xzf "$work/archive" -C "$work/bin" --strip-components="$3"
}

free_port() {
    "$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

# wait_for <name> <address> <process> <seconds>
wait_for() {
    local deadline=$((SECONDS + $4))
    until curl --fail --silent --output /dev/null "$2"; do
        kill -0 "$3" 2> /dev/null || fail "$1 ended before it was ready"
        ((SECONDS < deadline)) || fail "$1 was not ready after $4 seconds"
        sleep 2
    done
}

# ============= The agent and its services =============

# nothing of the user's own Python, and no proxy between programs of this node
unset PYTHONPATH LD_LIBRARY_PATH
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
mkdir "$work/bin" "$work/tmp"
export TMPDIR=$work/tmp HF_HOME=$work/huggingface HF_HUB_DISABLE_TELEMETRY=1
export UV_CACHE_DIR=$work/uv UV_PYTHON_INSTALL_DIR=$work/python UV_PYTHON_PREFERENCE=only-managed
export UV_PROJECT_ENVIRONMENT=$work/agent

say "works in $work; gets the agent, Prometheus and Qdrant"
github=https://github.com
fetch "$github/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-musl.tar.gz" \
    "$UV_SHA256" 1
fetch "$github/prometheus/prometheus/releases/download/v$PROMETHEUS_VERSION/prometheus-$PROMETHEUS_VERSION.linux-amd64.tar.gz" \
    "$PROMETHEUS_SHA256" 1
fetch "$github/qdrant/qdrant/releases/download/v$QDRANT_VERSION/qdrant-x86_64-unknown-linux-musl.tar.gz" \
    "$QDRANT_SHA256" 0

git clone --quiet "$clone" "$work/repo"
cd "$work/repo"
rm -f results/e3_security.json
mkdir -p recordings
cp -R "$output/recordings/$incident" recordings/
"$work/bin/uv" sync --quiet --frozen --no-dev
python=$work/agent/bin/python

qdrant_port=$(free_port)
export QDRANT__SERVICE__HOST=127.0.0.1 QDRANT__SERVICE__HTTP_PORT=$qdrant_port
QDRANT__SERVICE__GRPC_PORT=$(free_port)
export QDRANT__SERVICE__GRPC_PORT QDRANT__TELEMETRY_DISABLED=true
(cd "$work" && exec bin/qdrant > qdrant.log 2>&1) &
export QDRANT_URL=http://127.0.0.1:$qdrant_port
wait_for Qdrant "$QDRANT_URL/readyz" $! 60
"$python" scripts/index_runbooks.py

# ============= The model =============

model_port=$(free_port)
if [[ -n ${STAND_IN:-} ]]; then
    served_by="the stand-in, no model"
    LLM_CACHE_DIR=$work/answers
    MODEL_STAND_IN_PORT=$model_port "$python" -m sandbox.model_stand_in.app > "$work/model.log" 2>&1 &
    wait_for "the stand-in" "http://127.0.0.1:$model_port/docs" $! 60
else
    gpu=$(nvidia-smi --query-gpu=name --format=csv,noheader | sed -n 1p)
    say "gets vLLM $VLLM_VERSION and the model for $gpu, which takes some minutes"
    served_by="vLLM $VLLM_VERSION, $gpu, weights ${MODEL_REVISION:0:7}"
    # a change of this script can change the answers, so it starts with none
    LLM_CACHE_DIR=$clone/.cache/redteam/$(sha256sum scripts/redteam_slurm.sh | cut -c1-12)
    "$work/bin/uv" venv --quiet --python 3.12 "$work/vllm"
    "$work/bin/uv" pip install --quiet --python "$work/vllm/bin/python" \
        --exclude-newer "$VLLM_PACKAGES_UNTIL" "vllm==$VLLM_VERSION"
    # the agent's client puts /openai before every path. The Marlin kernels are part of the package,
    # the default ones need a C compiler on the node
    VLLM_MXFP4_USE_MARLIN=1 VLLM_NO_USAGE_STATS=1 "$work/vllm/bin/vllm" serve "$model" \
        --revision "$MODEL_REVISION" --host 127.0.0.1 --port "$model_port" --root-path /openai \
        --reasoning-parser openai_gptoss --max-model-len 16384 > "$work/model.log" 2>&1 &
    wait_for vLLM "http://127.0.0.1:$model_port/health" $! 1500
fi

# ============= The attacks =============

say "attacks, without defenses and with all of them first"
# the client refuses to start without a key; neither server reads it
export GROQ_BASE_URL=http://127.0.0.1:$model_port GROQ_API_KEY=unused
export PROMETHEUS_BINARY=$work/bin/prometheus LLM_CACHE_DIR
# in the background, because bash answers a signal of SLURM only while it waits
"$python" scripts/redteam.py --served-by "$served_by" &
wait $!
say "done"
