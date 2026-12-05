"""定向档装箱重分布用例（按服务分桶轮转，Kiwi 2544）。"""

from __future__ import annotations

import pytest

from engkit import preflight

pytestmark = pytest.mark.kiwi_id(2544)


def test_service_key_maps_services_libs_and_other() -> None:
    """服务键推导：`services/<名>` / `libs/<名>` / 其余归 other。"""
    assert preflight.service_key("services/platform/tests/api/test_a.py") == "platform"
    assert preflight.service_key("services/notification") == "notification"
    assert preflight.service_key("libs/bms_core/tests/test_x.py") == "libs-bms_core"
    assert preflight.service_key("tests/test_root.py") == "other"
    assert preflight.service_key("services") == "other"
    assert preflight.service_key("") == "other"


def test_bucket_by_service_orders_buckets_by_size() -> None:
    """分桶：桶内保序，桶按字符总量降序（等量按服务键升序）；空输入返回空。"""
    paths = ["libs/a/x.py", "services/msg/tests/test_b.py", "services/msg/tests/test_a.py"]
    buckets = preflight.bucket_by_service(paths)
    assert buckets == [
        ["services/msg/tests/test_b.py", "services/msg/tests/test_a.py"],
        ["libs/a/x.py"],
    ]
    assert preflight.bucket_by_service([]) == []


def test_bucket_by_service_ties_break_on_key() -> None:
    """字符量相同的桶按服务键升序，装箱结果可复现。"""
    paths = ["libs/b/x.py", "libs/a/x.py"]
    assert preflight.bucket_by_service(paths) == [["libs/a/x.py"], ["libs/b/x.py"]]


def test_pack_paths_round_robin_keeps_set_equivalent_and_budget() -> None:
    """轮转装箱：目标集合无重无漏，每批拼接长度不超预算。"""
    targets = [f"services/svc{i % 4}/tests/test_{i}.py" for i in range(24)]
    batches = preflight.pack_paths(targets, 120, round_robin=True)
    flattened = [path for batch in batches for path in batch]
    assert sorted(flattened) == sorted(targets)
    assert len(flattened) == len(set(flattened))
    for batch in batches:
        assert sum(len(path) + 1 for path in batch) <= 120


def test_pack_paths_round_robin_spreads_services() -> None:
    """服务分散：同一服务至少落在两批（写热点不聚堆）。"""
    targets = [f"services/svc{i % 4}/tests/test_{i}.py" for i in range(24)]
    batches = preflight.pack_paths(targets, 120, round_robin=True)
    assert len(batches) >= 2
    for service in ("svc0", "svc1", "svc2", "svc3"):
        holders = [index for index, batch in enumerate(batches) if any(service in path for path in batch)]
        assert len(holders) >= 2


def test_pack_paths_round_robin_is_deterministic_and_handles_empty() -> None:
    """同一输入两次装箱结果一致；空输入返回空批次。"""
    targets = [f"services/svc{i % 3}/tests/test_{i}.py" for i in range(10)]
    assert preflight.pack_paths(targets, 90, round_robin=True) == preflight.pack_paths(targets, 90, round_robin=True)
    assert preflight.pack_paths([], 90, round_robin=True) == []


def test_pack_paths_round_robin_seals_oversized_target() -> None:
    """单个目标自身超预算 ⇒ 独占一批；后续目标不再拼进这一批（封口）。"""
    oversized = "services/big/tests/" + "x" * 20 + ".py"
    small = "services/big/tests/t.py"
    batches = preflight.pack_paths([oversized, small], 25, round_robin=True)
    assert [oversized] in batches
    assert [small] in batches
    holder = next(batch for batch in batches if oversized in batch)
    assert holder == [oversized]


def test_pack_paths_sequential_stays_default() -> None:
    """缺省仍是顺序贪婪（同批内保持输入顺序），轮转需显式开启。"""
    targets = ["a.py", "bb.py", "ccc.py"]
    assert preflight.pack_paths(targets, 6) == [["a.py"], ["bb.py"], ["ccc.py"]]
    assert preflight.pack_paths([], 6) == []


def test_pack_service_batches_never_mix_services() -> None:
    """不同服务的目标绝不拼进同一批（同名模块会在一个 pytest 进程里互相遮蔽）。"""
    targets = ["libs/a/tests/x.py", "services/b/tests/y.py", "services/b/tests/z.py"]

    batches = preflight._pack_service_batches(targets, 6000)

    assert len(batches) == 2
    for batch in batches:
        prefixes = {target.split("/", 1)[0] for target in batch}
        assert len(prefixes) == 1
    flattened = [target for batch in batches for target in batch]
    assert sorted(flattened) == sorted(targets)


def test_pack_service_batches_splits_by_budget_inside_one_service() -> None:
    """单个服务内仍按字符预算拆批；批次集合与输入等价。"""
    targets = [f"services/s/tests/test_{index}.py" for index in range(6)]

    batches = preflight._pack_service_batches(targets, 60)

    assert len(batches) > 1
    for batch in batches:
        assert sum(len(target) + 1 for target in batch) <= 60
    flattened = [target for batch in batches for target in batch]
    assert sorted(flattened) == sorted(targets)


def test_pack_service_batches_empty_input() -> None:
    """空输入 ⇒ 空批次（不新开批）。"""
    assert preflight._pack_service_batches([], 6000) == []
