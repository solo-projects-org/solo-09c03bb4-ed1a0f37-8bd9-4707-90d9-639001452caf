"""并发换报 / 撤段的回归测试。

对应故障：
- 两笔换报并发时，后提交者使用事务外读到的陈旧旧范围，导致先入库的新位置
  残留窗谱（段已移走，能量仍可查）；
- 按起点换报在事务外定位，可能把已被并发操作移走的段写回旧起点。

修复约定：所有写操作先 ``BEGIN IMMEDIATE``，在锁内按生效前的库内实际状态
定位 / 校验；本文件用“外部连接持写锁 + 工作线程等待”确定性地编排交错，
并对并发压力后的库做全量谱表一致性核对。
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from app import dsp, services
from app.db import connect


# --------------------------------------------------------------------------- #
# 全量一致性核对
# --------------------------------------------------------------------------- #

def assert_db_consistent(db_path: str) -> None:
    """段不重叠；window_spectrum 恰为当前采样能拼出的全部完整窗且数值一致。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")  # 单一读快照，避免核对本身读到中间态
        rows = conn.execute(
            "SELECT id, start_sample, n_samples FROM segment ORDER BY start_sample"
        ).fetchall()

        for prev, nxt in zip(rows, rows[1:]):
            assert prev["start_sample"] + prev["n_samples"] <= nxt["start_sample"], (
                f"段 #{prev['id']} 与 #{nxt['id']} 重叠"
            )

        expected: dict[int, np.ndarray] = {}
        if rows:
            max_end = max(r["start_sample"] + r["n_samples"] for r in rows)
            k_lo, k_hi = dsp.affected_window_range(0, max(max_end, dsp.WINDOW))
            for k in range(k_lo, k_hi + 1):
                samples, complete = services.assemble_window(conn, k)
                if complete:
                    expected[dsp.window_start(k)] = (
                        dsp.one_sided_mean_square_power(samples)
                    )

        actual = {
            r["window_start"]: r["power"]
            for r in conn.execute("SELECT window_start, power FROM window_spectrum")
        }

        assert set(actual) == set(expected), (
            f"孤儿谱={sorted(set(actual) - set(expected))} "
            f"缺谱={sorted(set(expected) - set(actual))}"
        )
        for w0, power_blob in actual.items():
            assert np.allclose(
                services.decode_power(power_blob), expected[w0], atol=1e-10
            ), f"窗 {w0} 的谱是陈旧值"
    finally:
        conn.rollback()
        conn.close()


def _other_conn(db_path):
    return connect(db_path)


def _commit_move_while_locked(ctrl, segment_id: int, new_start: int, n: int = 512):
    """调用方已 BEGIN IMMEDIATE：模拟“先入库的另一笔”按持锁状态换报。"""
    old = ctrl.execute(
        "SELECT * FROM segment WHERE id = ?", (segment_id,)
    ).fetchone()
    old_range = (old["start_sample"], old["start_sample"] + old["n_samples"])
    ctrl.execute(
        "UPDATE segment SET start_sample = ?, n_samples = ?, samples = ? WHERE id = ?",
        (new_start, n, services.encode_samples(np.ones(n)), segment_id),
    )
    services.reindex_ranges(ctrl, [old_range, (new_start, new_start + n)])


def _commit_delete_while_locked(ctrl, segment_id: int):
    old = ctrl.execute(
        "SELECT * FROM segment WHERE id = ?", (segment_id,)
    ).fetchone()
    old_range = (old["start_sample"], old["start_sample"] + old["n_samples"])
    ctrl.execute("DELETE FROM segment WHERE id = ?", (segment_id,))
    services.reindex_ranges(ctrl, [old_range])


# --------------------------------------------------------------------------- #
# 顺序语义：陈旧定位必须 404，不能搬回
# --------------------------------------------------------------------------- #

def test_stale_start_report_after_move_is_404(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(300))
    services.replace_segment(c, 1, np.ones(300), start_sample=512)
    c.close()

    c = connect(db_path)
    with pytest.raises(services.NotFoundError) as ei:
        services.replace_segment_by_start(c, 0, np.ones(100))
    assert ei.value.status_code == 404
    row = c.execute(
        "SELECT start_sample, n_samples FROM segment WHERE id = 1"
    ).fetchone()
    c.close()

    assert (row["start_sample"], row["n_samples"]) == (512, 300)
    assert_db_consistent(db_path)


def test_delete_then_replace_by_id_is_404(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(300))
    services.delete_segment(c, 1)
    with pytest.raises(services.NotFoundError):
        services.replace_segment(c, 1, np.ones(256))
    c.close()
    assert_db_consistent(db_path)


def test_move_far_then_delete_removes_new_position_spectra(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(1024))
    _, report = services.replace_segment(c, 1, np.ones(512), start_sample=4096)
    assert {4096, 4224, 4352} <= set(report.to_dict()["stored_starts"])
    services.delete_segment(c, 1)
    assert c.execute("SELECT COUNT(*) FROM window_spectrum").fetchone()[0] == 0
    c.close()
    assert_db_consistent(db_path)


# --------------------------------------------------------------------------- #
# 确定性交错：外部连接持 IMMEDIATE 写锁，工作线程在锁外等待
# --------------------------------------------------------------------------- #

def test_waiting_replace_uses_committed_actual_old_range(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(1024))
    c.close()

    ctrl = connect(db_path)
    ctrl.execute("BEGIN IMMEDIATE")  # 挡住工作线程的 BEGIN IMMEDIATE

    errors: list[Exception] = []

    def worker():
        cc = connect(db_path)
        try:
            services.replace_segment(
                cc, 1, np.ones(512), start_sample=8192
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            cc.close()

    t = threading.Thread(target=worker)
    t.start()
    time.sleep(0.2)  # 让工作线程进入等锁状态（未进入也不影响修复后的正确性）

    # 另一笔先入库：把段搬到 4096 并重算
    _commit_move_while_locked(ctrl, 1, 4096)
    ctrl.commit()
    ctrl.close()

    t.join(15)
    assert not t.is_alive()
    assert errors == []

    c = connect(db_path)
    assert c.execute(
        "SELECT start_sample FROM segment WHERE id = 1"
    ).fetchone()["start_sample"] == 8192
    c.close()
    # 关键回归断言：4096 处不得残留先入库那笔的窗谱
    assert_db_consistent(db_path)


def test_delete_waiting_behind_move_cleans_new_range(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(1024))
    c.close()

    ctrl = connect(db_path)
    ctrl.execute("BEGIN IMMEDIATE")
    errors: list[Exception] = []

    def worker():
        cc = connect(db_path)
        try:
            services.delete_segment(cc, 1)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            cc.close()

    t = threading.Thread(target=worker)
    t.start()
    time.sleep(0.2)

    _commit_move_while_locked(ctrl, 1, 4096)
    ctrl.commit()
    ctrl.close()
    t.join(15)

    assert errors == []
    c = connect(db_path)
    assert c.execute("SELECT COUNT(*) FROM segment").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM window_spectrum").fetchone()[0] == 0
    c.close()
    assert_db_consistent(db_path)


def test_replace_waiting_behind_delete_gets_404(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(1024))
    c.close()

    ctrl = connect(db_path)
    ctrl.execute("BEGIN IMMEDIATE")
    outcomes: dict[str, int] = {}

    def worker():
        cc = connect(db_path)
        try:
            services.replace_segment(cc, 1, np.ones(512), start_sample=8192)
            outcomes["ok"] = 1
        except services.NotFoundError as exc:
            outcomes["status"] = exc.status_code
        finally:
            cc.close()

    t = threading.Thread(target=worker)
    t.start()
    time.sleep(0.2)

    _commit_delete_while_locked(ctrl, 1)
    ctrl.commit()
    ctrl.close()
    t.join(15)

    assert outcomes.get("status") == 404
    assert "ok" not in outcomes
    c = connect(db_path)
    assert c.execute("SELECT COUNT(*) FROM segment").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM window_spectrum").fetchone()[0] == 0
    c.close()
    assert_db_consistent(db_path)


def test_bystart_waiting_behind_move_gets_404(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(512))
    c.close()

    ctrl = connect(db_path)
    ctrl.execute("BEGIN IMMEDIATE")
    outcomes: dict[str, int] = {}

    def worker():
        cc = connect(db_path)
        try:
            services.replace_segment_by_start(cc, 0, np.ones(256))
            outcomes["ok"] = 1
        except services.NotFoundError as exc:
            outcomes["status"] = exc.status_code
        finally:
            cc.close()

    t = threading.Thread(target=worker)
    t.start()
    time.sleep(0.2)

    _commit_move_while_locked(ctrl, 1, 4096)
    ctrl.commit()
    ctrl.close()
    t.join(15)

    assert outcomes.get("status") == 404
    c = connect(db_path)
    row = c.execute("SELECT start_sample, n_samples FROM segment").fetchone()
    at_zero = c.execute(
        "SELECT COUNT(*) AS n FROM segment WHERE start_sample = 0"
    ).fetchone()["n"]
    c.close()
    assert at_zero == 0
    assert (row["start_sample"], row["n_samples"]) == (4096, 512)
    assert_db_consistent(db_path)


# --------------------------------------------------------------------------- #
# 并发重叠校验
# --------------------------------------------------------------------------- #

def test_concurrent_overlapping_creates_exactly_one_conflict(app):
    db_path = app.config["DB_PATH"]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def creator(start: int):
        cc = connect(db_path)
        try:
            barrier.wait(5)
            services.create_segment(cc, start, np.ones(512))
            outcomes.append("ok")
        except services.ConflictError:
            outcomes.append("conflict")
        finally:
            cc.close()

    threads = [threading.Thread(target=creator, args=(s,)) for s in (100, 300)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)

    assert sorted(outcomes) == ["conflict", "ok"]
    c = connect(db_path)
    assert c.execute("SELECT COUNT(*) FROM segment").fetchone()[0] == 1
    c.close()
    assert_db_consistent(db_path)


def test_concurrent_overlapping_moves_one_gets_409(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(256))
    services.create_segment(c, 20000, np.ones(256))
    c.close()

    outcomes: dict[int, str] = {}

    def mover(seg_id: int):
        cc = connect(db_path)
        try:
            services.replace_segment(cc, seg_id, np.ones(512), start_sample=8192)
            outcomes[seg_id] = "ok"
        except services.ConflictError:
            outcomes[seg_id] = "conflict"
        finally:
            cc.close()

    t1 = threading.Thread(target=mover, args=(1,))
    t2 = threading.Thread(target=mover, args=(2,))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(15)
    t2.join(15)

    assert sorted(outcomes.values()) == ["conflict", "ok"]
    assert_db_consistent(db_path)


# --------------------------------------------------------------------------- #
# 压力：多线程反复换报同一段，结束后必须完全自洽
# --------------------------------------------------------------------------- #

def test_concurrent_replace_stress_leaves_consistent_db(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(512))
    c.close()

    slots = [0, 4096, 8192, 12288, 16384]
    stop = threading.Event()
    errors: list[Exception] = []

    def worker(i: int):
        cc = connect(db_path)
        j = i
        try:
            while not stop.is_set():
                j += 1
                services.replace_segment(
                    cc, 1, np.ones(512), start_sample=slots[j % len(slots)]
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            cc.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    time.sleep(1.0)
    stop.set()
    for t in threads:
        t.join(20)
        assert not t.is_alive()

    assert errors == []
    assert_db_consistent(db_path)


def test_concurrent_replace_delete_mix_leaves_consistent_db(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    services.create_segment(c, 0, np.ones(512))
    c.close()

    slots = [0, 4096, 8192, 12288]
    stop = threading.Event()
    errors: list[Exception] = []

    def worker(i: int):
        cc = connect(db_path)
        k = 0
        try:
            while not stop.is_set():
                k += 1
                action = (k + i) % 4
                try:
                    if action == 0:
                        row = cc.execute(
                            "SELECT id FROM segment ORDER BY id LIMIT 1"
                        ).fetchone()
                        if row:
                            services.replace_segment(
                                cc, row[0], np.ones(512),
                                start_sample=slots[(k + i) % len(slots)],
                            )
                    elif action == 1:
                        services.replace_segment_by_start(cc, 0, np.ones(256))
                    elif action == 2:
                        row = cc.execute(
                            "SELECT id FROM segment ORDER BY id LIMIT 1"
                        ).fetchone()
                        if row:
                            services.delete_segment(cc, row[0])
                    elif cc.execute(
                        "SELECT COUNT(*) AS n FROM segment"
                    ).fetchone()["n"] == 0:
                        services.create_segment(cc, 0, np.ones(512))
                except (services.NotFoundError, services.ConflictError):
                    pass
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            cc.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    time.sleep(1.0)
    stop.set()
    for t in threads:
        t.join(20)
        assert not t.is_alive()

    assert errors == []
    c = connect(db_path)
    if c.execute("SELECT COUNT(*) FROM segment").fetchone()[0] == 0:
        c.close()
        c = connect(db_path)
        services.create_segment(c, 0, np.ones(512))
    c.close()
    assert_db_consistent(db_path)


# --------------------------------------------------------------------------- #
# 读不阻塞：写事务未提交时，能量查询立即读到上一笔已提交谱
# --------------------------------------------------------------------------- #

def test_energy_query_reads_committed_spectra_without_waiting(app):
    db_path = app.config["DB_PATH"]
    c = connect(db_path)
    t = np.arange(512) / dsp.FS
    services.create_segment(c, 0, 2.0 * np.sin(2 * np.pi * 20 * t))
    c.close()

    ctrl = connect(db_path)
    ctrl.execute("BEGIN IMMEDIATE")
    ctrl.execute("UPDATE segment SET start_sample = 8192 WHERE id = 1")
    ctrl.execute("DELETE FROM window_spectrum")  # 重算中途的撤下，尚未提交

    reader = connect(db_path)
    t0 = time.perf_counter()
    result = services.query_band_energy(reader, 0, 511, 15, 25)
    elapsed = time.perf_counter() - t0
    reader.close()
    ctrl.rollback()
    ctrl.close()

    assert elapsed < 2.0
    assert result["status"] == "ok"
    assert result["window_count"] == 3  # 0/128/256 三窗完整落入 [0,511]
    assert result["avg_band_ms"] == pytest.approx(2.0, abs=1e-8)


# --------------------------------------------------------------------------- #
# HTTP 层：陈旧起点 / 已撤段的换报返回 404 JSON
# --------------------------------------------------------------------------- #

def test_api_by_start_after_move_returns_404(client):
    client.post("/api/demo/load", json={"reset": True})
    # 段 #1 [0,300) 移到不与其他示例段重叠的远端 2000
    r = client.post("/api/segments/1/replace", json={
        "start_sample": 2000,
        "csv_text": "\n".join(["0.1"] * 300),
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    # 再按旧起点 0 换报：办理时 0 处已没有段 -> 404
    stale = client.put(
        "/api/segments/by-start/0/replace",
        json={"csv_text": "\n".join(["0.2"] * 100)},
    )
    assert stale.status_code == 404
    assert "没有可换报的段" in stale.get_json()["error"]
    ov = client.get("/api/overview").get_json()
    seg1 = next(s for s in ov["segments"] if s["id"] == 1)
    assert seg1["start_sample"] == 2000


def test_api_replace_deleted_segment_returns_404(client):
    client.post("/api/demo/load", json={"reset": True})
    assert client.delete("/api/segments/2").status_code == 200
    resp = client.post("/api/segments/2/replace", json={"csv_text": "0.1\n0.2"})
    assert resp.status_code == 404
