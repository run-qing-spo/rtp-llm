#!/usr/bin/env bash
set -euo pipefail

if [[ ${1:-} != --inside ]]; then
    if [[ $EUID == 0 || $# == 0 ]]; then
        printf 'Run the PACE namespace wrapper as a non-root Bazel test user.\n' >&2
        exit 2
    fi
    runfiles=${TEST_SRCDIR:?run this wrapper through bazel test}/${TEST_WORKSPACE:?}
    if [[ -n ${KVCM_PACE_FIXTURE:-} || ( -n ${TEST_TARGET:-} && $TEST_TARGET != //rtp_llm/test/smoke:remote_cache_pace_provider_offline ) ]]; then
        exec "$runfiles/tools/nvidia_wheel_env" "$@"
    fi
    if [[ $1 != --locked ]]; then
        exec "$runfiles/tools/nvidia_wheel_env" "$0" --locked "$@"
    fi
    shift
    output_dir=$(realpath -m -- "${TEST_UNDECLARED_OUTPUTS_DIR:?}/pace")
    mkdir -p -- "$output_dir"
    work_dir=$(mktemp -d /tmp/rtp-pace.XXXXXX)
    trap 'rm -rf -- "$work_dir"' EXIT
    bin_dir="$runfiles/3rdparty/pace_test_runtime"
    python_path=$(command -v python3)
    [[ $python_path == /* && -x $python_path ]]
    rdma_device=${PACE_SMOKE_RDMA_DEVICE:-auto}
    CHECKPOINT_PATH=${CHECKPOINT_PATH:-/mnt/nas1/hf/Qwen2.5-0.5B-Instruct}
    if [[ ! -r $CHECKPOINT_PATH/config.json ]]; then
        printf 'Cannot read model config under %s\n' "$CHECKPOINT_PATH" >&2
        exit 1
    fi
    test_groups=$(id -G)
    run_env=()
    for name in PATH HOME USER LOGNAME LANG LC_ALL TMPDIR LD_LIBRARY_PATH LD_PRELOAD \
        PYTHONPATH PYTHONNOUSERSITE PYTHON_RUNFILES TEST_SRCDIR TEST_WORKSPACE TEST_TMPDIR \
        TEST_UNDECLARED_OUTPUTS_DIR TEST_TARGET TEST_TIMEOUT RUNFILES_DIR RUNFILES_MANIFEST_FILE XML_OUTPUT_FILE \
        GPU_COUNT WORLD_SIZE SMOKE_ARGS CUDA_HOME CUDA_VISIBLE_DEVICES CUDA_DEVICE_ORDER CHECKPOINT_PATH \
        CC CXX NVCC_PREPEND_FLAGS DG_JIT_CPP_STANDARD DG_JIT_CACHE_DIR TRITON_PTXAS_PATH TRITON_CACHE_DIR \
        FLASHINFER_WORKSPACE_BASE RAYON_NUM_THREADS REMOTE_JIT_DIR _JIT_CACHE_PATHS; do
        if [[ ${!name+x} ]]; then run_env+=("$name=${!name}"); fi
    done
    if unshare --user --map-root-user --net true 2>/dev/null; then
        setup=(unshare --user --map-root-user)
    else
        setup=(sudo -n -- unshare)
    fi
    "${setup[@]}" --net --mount --ipc --pid --fork --kill-child --mount-proc --propagation private \
        -- "$BASH" "$(realpath -e -- "$0")" --inside \
        "$EUID" "$(id -g)" "$(pwd -P)" "$work_dir" "$output_dir" "$runfiles" "$bin_dir" "$python_path" \
        "$(readlink /proc/self/ns/net)" "$(readlink /proc/self/ns/mnt)" \
        "$rdma_device" "${test_groups// /,}" \
        "${#run_env[@]}" "${run_env[@]}" "$@"
    exit
fi

shift
test_uid=$1 test_gid=$2 test_cwd=$3 work_dir=$4 output_dir=$5 runfiles=$6 bin_dir=$7 python_path=$8
parent_net=$9 parent_mount=${10} rdma_device=${11} test_groups=${12} env_count=${13}
shift 13
if [[ $EUID != 0 || $$ != 1 || $test_uid == 0 || -z $parent_net || -z $parent_mount ||
    $(readlink /proc/self/ns/net) == "$parent_net" || $(readlink /proc/self/ns/mnt) == "$parent_mount" ]]; then
    printf 'PACE setup requires a fresh private network, mount and PID namespace.\n' >&2
    exit 2
fi
if [[ $(awk 'NR == 1 {print $1, $2, $3}' /proc/self/uid_map) == "0 $test_uid 1" ]]; then
    as_user=(setpriv --bounding-set=-all --inh-caps=-all --ambient-caps=-all --no-new-privs)
else
    as_user=(setpriv --reuid "$test_uid" --regid "$test_gid" --groups "$test_groups" --no-new-privs)
fi
as_user+=(-- env -i "${@:1:env_count}")
shift "$env_count"
umask 022
trap 'exit 129' HUP
trap 'exit 143' TERM
trap 'exit 130' INT
cd -- "$test_cwd"

launcher="$runfiles/rtp_llm/test/smoke/scripts/start_pace_smoke.py"
consumer_bin_dir="$bin_dir/consumer"
if [[ ! -x $bin_dir/tair_mempool_meta_service || ! -x $bin_dir/tair_mempool_server ||
    ! -x $consumer_bin_dir/tair_mempool_server ]]; then
    printf 'Incomplete PACE binaries in %s\n' "$bin_dir" >&2
    exit 2
fi
ulimit -l unlimited
rdma_device=$("${as_user[@]}" "$python_path" "$launcher" check-rdma --rdma-device "$rdma_device")
verbs_device=
for node in /sys/class/infiniband_verbs/uverbs*; do
    if [[ -r $node/ibdev && $(< "$node/ibdev") == "$rdma_device" &&
        -c /dev/infiniband/${node##*/} ]]; then
        verbs_device=${node##*/}
        break
    fi
done
if [[ -z $verbs_device ]]; then printf 'No uverbs device for %s.\n' "$rdma_device" >&2; exit 2; fi
"${as_user[@]}" mkdir -- "$work_dir/verbs"
"${as_user[@]}" touch -- "$work_dir/verbs/$verbs_device"
mount --bind "/dev/infiniband/$verbs_device" "$work_dir/verbs/$verbs_device"
mount --rbind "$work_dir/verbs" /dev/infiniband
for role in consumer provider; do
    shm="$work_dir/$role-shm"
    "${as_user[@]}" mkdir -- "$shm"
    size=4g
    if [[ $role == consumer ]]; then size=6g; fi
    mount -t tmpfs -o "size=$size,mode=1777,nosuid,nodev" tmpfs "$shm"
    for path in "$runfiles" "$bin_dir/tair_mempool_server" "$test_cwd" "$output_dir"; do
        resolved=$(realpath -e -- "$path")
        [[ $resolved == /dev/shm/*/* ]] || continue
        top=${resolved#/dev/shm/}
        top=${top%%/*}
        if [[ ! -d $shm/$top ]]; then
            mkdir -- "$shm/$top"
            mount --bind "/dev/shm/$top" "$shm/$top"
        fi
    done
done
mount --rbind "$work_dir/consumer-shm" /dev/shm
"${as_user[@]}" mkdir -- "$work_dir/meta-state"
mount --bind "$work_dir/meta-state" /var/log
unshare --net --mount --ipc --propagation private -- "$BASH" -ec '
    mount --rbind "$2" /dev/shm
    touch "$1"
    exec sleep infinity
' bash "$work_dir/provider.ready" "$work_dir/provider-shm" > "$output_dir/provider-namespace.log" 2>&1 &
provider_namespace_pid=$!
for attempt in {1..60}; do
    [[ ! -f $work_dir/provider.ready ]] || break
    kill -0 "$provider_namespace_pid" || break
    sleep 0.1
done
if [[ ! -f $work_dir/provider.ready ]]; then
    printf 'Provider namespace did not start. See %s/provider-namespace.log.\n' "$output_dir" >&2
    exit 1
fi

consumer_ip=172.31.250.1
provider_ip=172.31.250.2
provider_net=(nsenter --target "$provider_namespace_pid" --net)
provider_scope=("${provider_net[@]}" --mount --ipc --)
ip link add pace-consumer type veth peer name pace-provider
ip link set pace-provider netns "$provider_namespace_pid"
ip addr add "$consumer_ip/30" dev pace-consumer
ip link set lo up
ip link set pace-consumer up
"${provider_net[@]}" ip addr add "$provider_ip/30" dev pace-provider
"${provider_net[@]}" ip link set lo up
"${provider_net[@]}" ip link set pace-provider up
printf '127.0.0.1 localhost\n::1 localhost ip6-localhost ip6-loopback\n%s %s\n' \
    "$consumer_ip" "$(uname -n)" > "$work_dir/hosts"
mount --bind "$work_dir/hosts" /etc/hosts
printf 'PACE AFT namespace: Consumer/RTP %s, Provider %s. Logs: %s\n' "$consumer_ip" "$provider_ip" "$output_dir"

curl_cmd=(env -u LD_LIBRARY_PATH -u LD_PRELOAD curl --noproxy '*')

wait_http() {
    local pid=$1 url=$2 output=$3 service_log=$4 attempt
    for attempt in {1..60}; do
        kill -0 "$pid" 2>/dev/null || break
        if "${as_user[@]}" "${curl_cmd[@]}" -fsS --max-time 1 "$url" > "$output" 2>/dev/null; then return 0; fi
        sleep 0.5
    done
    printf 'PACE endpoint did not become ready: %s. See %s.\n' "$url" "$service_log" >&2
    tail -n 20 -- "$service_log" >&2
    return 1
}

meta_port=24910
data_port=24914
meta_url="http://$consumer_ip:$meta_port"
provider_status_url="http://$provider_ip:$((data_port + 2))/api/status"
metrics_url="http://127.0.0.1:$((data_port + 3))/pace/metrics"
"${as_user[@]}" "$python_path" "$launcher" meta --bin-dir "$bin_dir" --work-dir "$work_dir/meta" \
    --port-base "$meta_port" > "$output_dir/meta.log" 2>&1 &
wait_http "$!" "$meta_url/v1/api/healthy" "$output_dir/meta-health.json" "$output_dir/meta.log"
if ! "${provider_scope[@]}" "${as_user[@]}" "${curl_cmd[@]}" -fsS --max-time 5 "$meta_url/v1/api/healthy" \
    > "$output_dir/provider-meta-health.json"; then
    printf 'Provider cannot reach Meta over the test veth pair (%s -> %s).\n' "$provider_ip" "$consumer_ip" >&2
    ip -s link show dev pace-consumer >&2 || true
    "${provider_net[@]}" ip -s link show dev pace-provider >&2 || true
    exit 1
fi
"${provider_scope[@]}" "${as_user[@]}" "$python_path" "$launcher" provider \
    --bin-dir "$bin_dir" --work-dir "$work_dir/provider" --port-base "$data_port" --meta-url "$meta_url" \
    --interface pace-provider > "$output_dir/provider.log" 2>&1 &
provider_pid=$!
wait_http "$provider_pid" "$provider_status_url" "$output_dir/provider-status.json" "$output_dir/provider.log"

offline_dir="$output_dir/offline"
"${as_user[@]}" mkdir -- "$offline_dir"
"${as_user[@]}" "$python_path" "$launcher" consumer --bin-dir "$consumer_bin_dir" \
    --work-dir "$work_dir/consumer" --port-base "$data_port" --meta-url "$meta_url" \
    --provider-status-url "$provider_status_url" --interface pace-consumer \
    --provider-offline-dir "$offline_dir" > "$output_dir/consumer.log" 2>&1 &
wait_http "$!" "$metrics_url" "$output_dir/metrics-before.txt" "$output_dir/consumer.log"

"${as_user[@]}" "$BASH" -ec '
    provider_pid=$1 offline_dir=$2
    until [[ -f $offline_dir/pause.request ]]; do sleep 0.025; done
    [[ $(readlink "/proc/$provider_pid/exe") == "$(realpath -e -- "$3")" ]]
    offline_us=$(date +%s%6N)
    kill -STOP "$provider_pid"
    printf "%s\n" "$offline_us" > "$offline_dir/paused.next"
    mv -- "$offline_dir/paused.next" "$offline_dir/paused"
    deadline=$((SECONDS + 2))
    until [[ -f $offline_dir/kill.request ]] || (( SECONDS >= deadline )); do sleep 0.025; done
    kill -KILL "$provider_pid"
    date +%s%6N > "$offline_dir/killed.next"
    mv -- "$offline_dir/killed.next" "$offline_dir/killed"
' bash "$provider_pid" "$offline_dir" "$bin_dir/tair_mempool_server" > "$output_dir/faults.log" 2>&1 &

fixture="$work_dir/consumer/fixture.json"
cp -- "$fixture" "$output_dir/fixture.json"
result=0
"${as_user[@]}" "KVCM_PACE_FIXTURE=$fixture" "TMPDIR=$work_dir" \
    "NO_PROXY=127.0.0.1,$consumer_ip,$provider_ip" "no_proxy=127.0.0.1,$consumer_ip,$provider_ip" \
    "$@" || result=$?
"${as_user[@]}" "${curl_cmd[@]}" -fsS --max-time 5 "$metrics_url" > "$output_dir/metrics-after.txt" || true
exit "$result"
