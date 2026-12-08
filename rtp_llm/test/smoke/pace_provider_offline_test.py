import concurrent.futures
import json
import os
import re
import shlex
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import requests

from rtp_llm.test.smoke.remote_kvcm_server import RemoteKVCMServer
from rtp_llm.test.utils.maga_server_manager import MagaServerManager


def wait_for(read, timeout, description):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        time.sleep(0.05)


def read_text(path):
    return path.read_text(errors="replace") if path.is_file() else ""


def writes_published(access_log, expected):
    completed = set()
    for line in read_text(access_log).splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        trace = event.get("trace_id")
        if trace and event.get("api_name") == "FinishWriteCache" and event.get("status_code") == 1:
            completed.add(trace)
    return len(completed) >= expected


def device_samples(text, metric):
    for match in re.finditer(rf"\b{metric}\s+(\d+)\s+(\S+)[ \t]+([^\r\n]+)\n", text):
        tags = dict(re.findall(r"\b(\w+)=([^\s,]+)", match[3]))
        if tags.get("tier") == "DEVICE" and tags.get("pool_name"):
            yield int(match[1]), match[2], tags


def recovered_pools(text, killed_us):
    killed_ms = killed_us // 1000
    released = {}
    for stamp, value, tags in device_samples(text, "rtp_llm_kv_cache_unfreeze_blocks_qps"):
        if stamp < killed_ms or tags.get("backend") != "kvcm" or float(value) <= 0:
            continue
        if tags.get("forced") != "false":
            raise AssertionError(f"Unexpected DEVICE release at {stamp}: {tags}")
        released[tags["pool_name"]] = max(stamp, released.get(tags["pool_name"], 0))
    latest = {}
    for stamp, value, tags in device_samples(text, "rtp_llm_kv_cache_frozen_ref_blocks"):
        pool = tags["pool_name"]
        if pool in released and stamp > released[pool]:
            _, _, maximum, _, count = map(float, value.split("_"))
            if count > 0:
                latest[pool] = max(latest.get(pool, (0, 0)), (stamp, maximum))
    return released if all(pool in latest and latest[pool][1] == 0 for pool in released) else {}


class PaceProviderOfflineTest(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ["TEST_SRCDIR"]) / "pace_provider_offline_manager_x86"
        self.assertTrue((root / "etc/default_startup_config.json").is_file(), "Use --config=pace_provider_offline")
        self.output = Path(os.environ["TEST_UNDECLARED_OUTPUTS_DIR"])
        self.manager = RemoteKVCMServer(str(root), {"PACE_REQUIRED": "true"}, "", str(self.output / "kvcm_logs"))
        self.addCleanup(self.manager.copy_logs)
        self.addCleanup(self.manager.close)
        fixture = self.manager.pace_fixture.config
        self.assertEqual(fixture["transport"], "aft")
        self.assertEqual(fixture["client_env"]["TAIR_MEMPOOL_ENABLE_TENT"], "0")
        self.assertEqual(len(fixture["provider_status_urls"]), 1)
        self.provider_ip = urlsplit(fixture["provider_status_urls"][0]).hostname
        self.assertTrue(self.provider_ip)
        self.control = Path(fixture["provider_offline_dir"])
        self.assertTrue(self.control.is_dir())
        self.assertFalse(any((self.control / name).exists() for name in ("pause.request", "paused", "kill.request", "killed")),
                         "Provider-offline smoke needs a fresh AFT fixture")
        self.metrics_url = fixture["consumer_metrics_url"]
        self.assertTrue(self.manager.start_server())
        self.start_model()

    def start_model(self):
        config = Path(os.environ["TEST_TMPDIR"]) / "engine-alog.conf"
        config.write_text(
            "alog.rootLogger=INFO, engine\n"
            "alog.max_msg_len=2048000\n"
            "alog.appender.engine=FileAppender\n"
            f"alog.appender.engine.fileName={self.output}/engine-%p.log\n"
            "alog.appender.engine.layout=PatternLayout\n"
            "alog.appender.engine.layout.LogPattern=[%%d] [%%l] %%m\n"
            "alog.appender.engine.async_flush=false\n"
            "alog.appender.engine.flush=true\n"
        )
        env = self.manager.client_env()
        args = shlex.split(os.environ["SMOKE_ARGS"]) + shlex.split(
            "--warm_up 0 --enable_cuda_graph 0 --act_type FP16 --max_seq_len 8192 --reuse_cache 1 "
            "--seq_size_per_block 64 --enable_device_cache 1 --enable_memory_cache 0 --enable_disk_cache 0 "
            "--test_block_num 2048 --block_tree_device_evict_low_watermark_ratio 0.0001 "
            "--block_tree_device_evict_high_watermark_ratio 0.0002 --enable_remote_cache 1 "
            "--kvcm_storage_thread_num 1 --kvcm_asyncwrapper_thread_num 1 "
            "--kvcm_get_timeout_ms 30000 --kvcm_put_timeout_ms 30000 --kvcm_task_timeout_ms 30000 "
            "--block_tree_frozen_force_release_timeout_ms 0"
        ) + [
            "--kvcm_model_sdk_config", env["RECO_MODEL_SDK_CONFIG"], "--kvcm_client_config", "",
            "--kvcm_instance_group", env["RECO_INSTANCE_GROUP"], "--kvcm_server_address", self.manager.address(),
            "--kvcm_instance_id_salt", f"offline{self.manager.rpc_port}", "--ft_alog_conf_path", str(config),
        ]
        env.update(FRONTEND_SERVER_COUNT="1", FT_SERVER_TEST="0", LOG_LEVEL="INFO", kmonitorEnableLogFileSink="true",
                   TAIR_MEMPOOL_PIPELINE_WRITE="0", RTP_LLM_REMOTE_CACHE_ENABLE_DECODE_PUBLISH="0")
        compat = Path(os.environ.get("CUDA_HOME", "/usr/local/cuda")) / "compat"
        if (compat / "libcuda.so.1").is_file():
            env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, (str(compat), os.environ.get("LD_LIBRARY_PATH"))))
        self.server = MagaServerManager(env_args=env, role_name="pace_offline", smoke_args_str=shlex.join(args))
        self.addCleanup(self.server.stop_server)
        model = os.environ.get("CHECKPOINT_PATH", "/mnt/nas1/hf/Qwen2.5-0.5B-Instruct")
        self.assertTrue(self.server.start_server(model_path=model, model_type="qwen_tool", timeout=600))
        with requests.Session() as session:
            session.trust_env = False
            session.post(f"http://127.0.0.1:{self.server.port}/set_log_level",
                         json={"log_level": "INFO"}, timeout=10).raise_for_status()

    def request(self, index, reuse=True, timeout=180):
        prompt = f"Document {index:04d}.\n" + "".join(
            f"Archive row {row}: books, maps and letters are stored in box {row % 17}.\n" for row in range(16)
        ) + "Return only the word READY.\nAnswer:"
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(f"http://127.0.0.1:{self.server.port}/", timeout=timeout, json={
                "prompt": prompt, "generate_config": {"max_new_tokens": 1, "top_k": 1, "random_seed": 42,
                                                      "reuse_cache": reuse, "return_output_ids": True, "aux_info": True},
            })
            response.raise_for_status()
            result = response.json()
        self.assertIs(result.get("finished"), True, result)
        self.assertEqual(len(result["output_ids"]), 1, result)
        self.assertEqual(len(result["output_ids"][0]), 1, result)
        return result["output_ids"], result["aux_info"]["remote_reuse_len"]

    def gdr_read_bytes(self):
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(self.metrics_url, timeout=2)
            response.raise_for_status()
        match = re.search(r"^tairmempool_mp_server_gdr_read_success_bytes (\S+)", response.text, re.M)
        self.assertIsNotNone(match, "Missing Consumer GDR byte counter")
        return float(match[1])

    def seed_and_verify_gdr(self):
        seeds = [self.request(i) for i in range(3)]
        self.assertTrue(all(reused == 0 for _, reused in seeds), seeds)
        wait_for(lambda: writes_published(self.manager.access_log_path, len(seeds)), 180, "KVCM publication")
        before = self.gdr_read_bytes()
        tokens, reused = self.request(0)
        self.assertEqual(tokens, seeds[0][0])
        self.assertGreater(reused, 0)
        wait_for(lambda: self.gdr_read_bytes() > before, 5, "a successful GDR read")
        return [tokens for tokens, _ in seeds]

    def signal_provider(self, command, acknowledgement):
        (self.control / command).touch(exist_ok=False)
        return int(wait_for(lambda: read_text(self.control / acknowledgement), 5, acknowledgement))

    def engine_logs(self):
        return "\n".join(read_text(path).rpartition("\n")[0] for path in self.output.glob("engine-*.log")) + "\n"

    def assert_peer_quiesced(self):
        meta = read_text(self.control.parent / "meta.log")
        eviction = re.search(rf"Deleting unhealthy node (\d+) with ip {re.escape(self.provider_ip)}\b", meta)
        self.assertIsNotNone(eviction, "Meta did not evict the test Provider")
        provider = eviction[1]
        consumer = read_text(self.control.parent / "consumer.log")
        self.assertRegex(consumer, rf'UnRegisterNode \{{"ids":\[{provider}\][^\n]*"types":\["provider"\]')
        self.assertRegex(consumer, rf"PeerIoQuiesced request:[^\n]*provider_node_id={provider}\b[^\n]*"
                         r"is_read=1 previously_timed_out=1[^\n]*buffer_safe=1 completion_published=0")

    def test_provider_loss_releases_frozen_device_blocks(self):
        seeds = self.seed_and_verify_gdr()
        engines = set(self.output.glob("engine-*.log"))
        self.assertTrue(engines)
        baseline = self.engine_logs()
        self.assertNotIn("kvcm client loadKvCaches fail", baseline)
        self.assertFalse(any(float(value) > 0 for _, value, _ in device_samples(baseline, "rtp_llm_kv_cache_unfreeze_blocks_qps")))
        paused = self.signal_provider("pause.request", "paused")
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.request, 1, timeout=20)
            time.sleep(0.25)
            killed = self.signal_provider("kill.request", "killed")
            self.assertEqual(pending.result(), (seeds[1], 0))
        self.assertGreaterEqual(killed, paused)
        wait_for(lambda: recovered_pools(self.engine_logs(), killed), 35, "KVCM natural release and a subsequent zero DEVICE gauge")
        self.assertIn("kvcm client loadKvCaches fail, ec [100]", self.engine_logs())
        self.assert_peer_quiesced()
        self.assertEqual(self.request(2, reuse=False)[0], seeds[2])
        self.assertEqual(set(self.output.glob("engine-*.log")), engines)


if __name__ == "__main__":
    unittest.main()
