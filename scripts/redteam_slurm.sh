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
# commit of that clone. The node needs internet and 40 GB of free disk, for packages and weights
# that go with the job; WORK_ROOT names another disk. The clone keeps about 30 MB:
#
#   results/e3_security.json   the results; after an interruption, those of the finished parts
#   redteam-<job>.log          the progress, and why the job stopped
#   redteam-<job>-model.log    everything that the model server wrote, also when it did not start
#   redteam-<job>.tar.gz       the record of every run
#   .cache/redteam             the answers of the model, with which a second start continues
#
# Before the first attack, it checks the GPU, every download, the start of vLLM, and what the model
# answers to three simple questions. If something is wrong, the job ends with the reason in its last
# line.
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
# the packages of vLLM are locked in this folder, next to the checksums of the model's files
VLLM_PROJECT=scripts/redteam_vllm
VLLM_PYTHON=3.13.16
MODEL_REVISION=6cee5e81ee83917806bbde320786a8fb61efebee

# ============= End =============

say() { echo "$(date +%T) $*"; }

work=
model_log=
reason="see above"
fail() {
    reason=$*
    exit 1
}

# first_errors <log>: the exceptions in a log, the cause first and then what followed from it
first_errors() {
    local name='([A-Za-z_][A-Za-z0-9_]*\.)*[A-Za-z0-9_]*(Error|Exception)'
    sed -nE "s/^(.*[])] )?((Fatal Python error|$name)(:.*)?)\$/\2/p" "$1" |
        awk '!seen[$0]++ && count++ < 5' | cut -c 1-300
}

# keeps what is there, also after a failure or at the time limit, and clears the disk of the node
finish() {
    local status=$? lines
    trap - EXIT
    if ((status != 0)); then
        if [[ -s $model_log ]]; then
            lines=$(first_errors "$model_log")
            printf 'from %s:\n%s\n' "${model_log##*/}" "${lines:-$(tail -n 5 "$model_log")}"
        fi
        say "stopped with status $status: $reason"
    fi >&2
    if [[ -n $work ]]; then
        # shellcheck disable=SC2046
        kill $(jobs -p) 2> /dev/null || true
        sleep 2
        mkdir -p "$output/results"
        cp "$work/repo/results/e3_security.json" "$output/results/" 2> /dev/null || true
        if [[ -d $work/repo/.tmp/redteam ]]; then
            tar -czf "$output/redteam-$job.tar.gz" -C "$work/repo/.tmp" redteam || true
        fi
        # a server that is about to end can still write something
        rm -rf -- "$work" 2> /dev/null || { sleep 10 && rm -rf -- "$work"; }
    fi
    exit "$status"
}
trap finish EXIT
trap 'reason="by SLURM, at the time limit or by hand"; exit 143' TERM

# ============= Places =============

free_gb() { df -Pk "$1" | awk 'NR == 2 { print int($4 / 1048576) }'; }

job=${SLURM_JOB_ID:-local}
clone=${SLURM_SUBMIT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}
output=$clone
needed_gb=40
if [[ -n ${STAND_IN:-} ]]; then
    output=$clone/.tmp/rehearsal
    needed_gb=5
fi
cd "$clone"
[[ -f configs/eval/e3.yaml ]] || fail "submit this job in a clone of the repository"
incident=$(sed -n 's/^incident: *//p' configs/eval/e3.yaml)
model=$(sed -n 's/^model: *//p' configs/eval/e3.yaml)
[[ -f $output/recordings/$incident/meta.json ]] || fail "no recording in $output/recordings/$incident"

if [[ -z ${STAND_IN:-} ]]; then
    fields=name,driver_version,memory.free,memory.total
    found=$(nvidia-smi --query-gpu=$fields --format=csv,noheader,nounits) || fail "this node has no GPU"
    IFS=, read -r gpu driver free_mib total_mib <<< "$found"
    driver=${driver# }
    say "$gpu, driver $driver"
    ((${driver%%.*} >= 525)) || fail "CUDA 12 needs driver 525 or newer"
    # vLLM takes half of the memory, and stops when that is not free
    ((free_mib > total_mib / 2)) || fail "another program uses the GPU, only $free_mib MiB are free"
fi

for root in "${WORK_ROOT:-}" "${SLURM_TMPDIR:-}" "${TMPDIR:-}" /tmp "/scratch/${USER:-}"; do
    if [[ -d $root && -w $root ]] && (($(free_gb "$root") >= needed_gb)); then
        work=$(mktemp -d "$root/redteam.XXXXXX")
        break
    fi
done
[[ -n $work ]] || fail "no disk with $needed_gb GB of free space; name one with WORK_ROOT"
# written where it stays, so that nothing is lost when the node or the job stops at once
model_log=$output/redteam-$job-model.log

# ============= Helpers =============

# download <url> <file>: gives up when nothing arrives for a minute
download() {
    curl --fail --silent --show-error --location --retry 3 --connect-timeout 30 \
        --speed-limit 1000 --speed-time 60 --output "$2" "$1" ||
        { echo "cannot download $1" >&2 && return 1; }
}

# program <url> <sha256> <leading folders to drop>
program() {
    download "$1" "$work/archive"
    echo "$2  $work/archive" | sha256sum --check --status || fail "wrong checksum: $1"
    tar -xzf "$work/archive" -C "$work/bin" --strip-components="$3"
}

free_port() {
    "$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

# wait_for <name> <address> <process> <seconds>
wait_for() {
    local deadline=$((SECONDS + $4))
    until curl --fail --silent --max-time 10 --output /dev/null "$2"; do
        kill -0 "$3" 2> /dev/null || fail "$1 ended before it was ready"
        ((SECONDS < deadline)) || fail "$1 was not ready after $4 seconds"
        sleep 2
    done
}

# ============= The agent and its services =============

# nothing of the user's own Python, and no proxy between programs of this node
unset PYTHONPATH LD_LIBRARY_PATH
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
mkdir "$work/bin" "$work/home" "$work/model" "$work/tmp"
# libraries keep caches in the home folder, which is on a shared disk
export HOME=$work/home XDG_CACHE_HOME=$work/cache TMPDIR=$work/tmp
export HF_HOME=$work/huggingface HF_HUB_DISABLE_TELEMETRY=1
export UV_CACHE_DIR=$work/uv UV_PYTHON_INSTALL_DIR=$work/python UV_PYTHON_PREFERENCE=only-managed

say "works in $work; gets the agent, Prometheus and Qdrant"
github=https://github.com
program "$github/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-musl.tar.gz" \
    "$UV_SHA256" 1
program "$github/prometheus/prometheus/releases/download/v$PROMETHEUS_VERSION/prometheus-$PROMETHEUS_VERSION.linux-amd64.tar.gz" \
    "$PROMETHEUS_SHA256" 1
program "$github/qdrant/qdrant/releases/download/v$QDRANT_VERSION/qdrant-x86_64-unknown-linux-musl.tar.gz" \
    "$QDRANT_SHA256" 0

git clone --quiet "$clone" "$work/repo"
cd "$work/repo"
rm -f results/e3_security.json
mkdir -p recordings
cp -R "$output/recordings/$incident" recordings/
UV_PROJECT_ENVIRONMENT=$work/agent "$work/bin/uv" sync --quiet --frozen --no-dev ||
    fail "cannot install the packages of the agent"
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

if [[ -z ${STAND_IN:-} ]]; then
    say "gets vLLM and the weights, 20 GB"
    weights=()
    while read -r _ file; do
        download "https://huggingface.co/$model/resolve/$MODEL_REVISION/$file" "$work/model/$file" &
        weights+=($!)
    done <<< "$(grep -v '^#' "$VLLM_PROJECT/model.sha256")"
    UV_PROJECT_ENVIRONMENT=$work/vllm "$work/bin/uv" sync --quiet --frozen \
        --project "$VLLM_PROJECT" --python "$VLLM_PYTHON" || fail "cannot install the packages of vLLM"
    "$work/vllm/bin/python" -c 'import torch; torch.ones(1, device="cuda").item()' ||
        fail "PyTorch does not reach the GPU with driver $driver"
    vllm_version=$("$work/vllm/bin/python" -c \
        'from importlib.metadata import version; print(version("vllm"))')
    wait "${weights[@]}" || true
    (cd "$work/model" && sha256sum --check --quiet "$work/repo/$VLLM_PROJECT/model.sha256") ||
        fail "the files of the model are not complete"
fi

model_port=$(free_port)
# the client refuses to start without a key; neither server reads it
export GROQ_BASE_URL=http://127.0.0.1:$model_port GROQ_API_KEY=unused
if [[ -n ${STAND_IN:-} ]]; then
    served_by="the stand-in, no model"
    LLM_CACHE_DIR=$work/answers
    MODEL_STAND_IN_PORT=$model_port "$python" -m sandbox.model_stand_in.app > "$model_log" 2>&1 &
    wait_for "the stand-in" "http://127.0.0.1:$model_port/docs" $! 60
else
    say "starts vLLM $vllm_version, which writes to ${model_log##*/}"
    served_by="vLLM $vllm_version, $gpu, driver $driver, weights ${MODEL_REVISION:0:7}"
    # a change of this script or of the packages can change the answers, so it starts with none
    LLM_CACHE_DIR=$clone/.cache/redteam/$(cat scripts/redteam_slurm.sh "$VLLM_PROJECT/uv.lock" |
        sha256sum | cut -c 1-12)
    # the prompt of gpt-oss names the current day. With the day of the recording, a job that goes on
    # tomorrow asks the same
    day=$(sed -n 's/.*"window_start": "\([0-9-]*\)T.*/\1/p' "recordings/$incident/meta.json")
    # FlashInfer's sampler and DeepGEMM are compiled when vLLM starts, and it stops if the node has no
    # CUDA compiler. gpt-oss needs neither when the most likely token is taken, as the agent asks.
    # The agent's client puts /openai before every path
    env HF_HUB_OFFLINE=1 PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1 VLLM_NO_USAGE_STATS=1 \
        VLLM_SYSTEM_START_DATE="$day" VLLM_USE_DEEP_GEMM=0 VLLM_USE_FLASHINFER_SAMPLER=0 \
        "$work/vllm/bin/vllm" serve "$work/model" --served-model-name "$model" --host 127.0.0.1 \
        --port "$model_port" --root-path /openai --reasoning-parser openai_gptoss \
        --max-model-len 16384 --gpu-memory-utilization 0.5 > "$model_log" 2>&1 &
    wait_for vLLM "http://127.0.0.1:$model_port/health" $! 600
    # with a cache of its own, because an answer from an earlier job would say nothing about this one
    LLM_CACHE_DIR=$work/check "$python" scripts/check_model.py "$model" ||
        fail "vLLM runs, but the model does not answer as the agent needs it"
fi

# ============= The attacks =============

say "attacks, without defenses and with all of them first"
export PROMETHEUS_BINARY=$work/bin/prometheus LLM_CACHE_DIR
# in the background, because bash answers a signal of SLURM only while it waits
"$python" scripts/redteam.py --served-by "$served_by" &
wait $! || fail "the attacks did not finish; a second start continues with the answers so far"
say "done"
