"""DocxWorkspace (step 4): WS-1/WS-2/WS-2a, §7.2 backup -> log -> registry with crash injection and restart
recovery, fail-closed on damaged logs and registries, DL-7 idempotency, CB-3/CB-6/CB-7 (synthetic, temp roots)."""

import importlib
import json

import pytest

import pipeline.docx_workspace as dw
from pipeline.docx_decisions import DocxLogError, read_docx_log
from pipeline.docx_registry import DocxRegistryError, census_sha256
from pipeline.docx_workspace import DocxWorkspace, DocxWorkspaceError, check_root
from tests.docx_v2_helpers import CENSUS, SRC, USER, group_spec, run_doc


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("TEPS_DATA_DIR", raising=False)
    monkeypatch.delenv("TEPS_DOCX_DATA_DIR", raising=False)
    monkeypatch.setattr(dw, "_git_config", lambda key: None)
    r = tmp_path / "docx_root"
    r.mkdir()
    return r


def ws(root, **kw):
    return DocxWorkspace(root, SRC, test_mode=True, **kw)


def ingest_first(root, specs=None, *, baseline=True):
    """First document: plan (all new) -> confirm -> accept -> census baseline."""
    doc = run_doc(specs or [group_spec("A"), group_spec("B", questions=2)])
    with ws(root) as w:
        plan = w.compute_plan(doc)
        assert {it["level"] for it in plan["items"]} == {"new"}
        w.confirm_plan(plan, actor=USER)
        w.accept_document(plan["doc_seq"], actor=USER)
        if baseline:
            w.set_census_baseline(plan["doc_seq"], CENSUS, actor=USER)
    return doc, plan


# --------------------------------------------------------------- WS-2 / WS-2a

def test_root_checks(root, tmp_path, monkeypatch):
    with pytest.raises(DocxWorkspaceError, match="no DOCX data root"):
        check_root(None, test_mode=True)
    with pytest.raises(DocxWorkspaceError, match="existing directory"):
        check_root(tmp_path / "absent", test_mode=True)
    with pytest.raises(DocxWorkspaceError, match="outside the repository"):
        check_root(dw.REPO_ROOT / "pipeline", test_mode=True)
    monkeypatch.setenv("TEPS_DATA_DIR", str(tmp_path))
    with pytest.raises(DocxWorkspaceError, match="TEPS_DATA_DIR"):
        check_root(root, test_mode=True)
    monkeypatch.delenv("TEPS_DATA_DIR")
    od = tmp_path / "OneDrive - Org" / "x"
    od.mkdir(parents=True)
    with pytest.raises(DocxWorkspaceError, match="OneDrive"):
        check_root(od, test_mode=True)
    assert check_root(root, test_mode=True) == root.resolve()


def test_real_data_is_refused_without_guard_protection(root, monkeypatch):
    with pytest.raises(DocxWorkspaceError, match="WS-2a"):
        check_root(root, test_mode=False)                              # guard not configured
    monkeypatch.setenv("TEPS_DOCX_DATA_DIR", str(root))
    guard = importlib.import_module("tools.guard.check_data_policy")
    monkeypatch.delattr(guard, "resolve_docx_fingerprints")            # a guard without the G-1 layer
    with pytest.raises(DocxWorkspaceError, match="G-1 not installed"):
        check_root(root, test_mode=False)                              # configured, but the guard has no layer
    assert not (root / "ingest").exists() and not (root / "locks").exists()


def test_real_root_check_passes_only_with_guard_layer_and_matching_configuration(root, tmp_path, monkeypatch):
    """G-1 installed: WS-2a now depends only on the guard naming the same root (synthetic temp root)."""
    guard = importlib.import_module("tools.guard.check_data_policy")
    assert hasattr(guard, "resolve_docx_fingerprints")
    other = tmp_path / "other_root"
    other.mkdir()
    monkeypatch.setenv("TEPS_DOCX_DATA_DIR", str(other))
    with pytest.raises(DocxWorkspaceError, match="WS-2a"):
        check_root(root, test_mode=False)                              # the guard protects another root
    monkeypatch.setenv("TEPS_DOCX_DATA_DIR", str(root))
    assert check_root(root, test_mode=False) == root.resolve()
    assert not (root / "ingest").exists() and not (root / "locks").exists()


def test_ocr_source_id_is_refused(root):
    with pytest.raises(DocxRegistryError, match="OCR source"):
        DocxWorkspace(root, "src_reading", test_mode=True, ocr_source_ids={"src_reading"}).__enter__()


# --------------------------------------------------------------- first ingestion, order, backups

def test_first_ingestion_writes_backup_then_log_then_registry(root):
    order = []
    orig_append, orig_write = dw.append_docx_log, dw._write_atomic
    orig_backup = DocxWorkspace._backup

    def backup(self, b):
        order.append("backup")
        return orig_backup(self, b)
    dw.DocxWorkspace._backup = backup
    dw.append_docx_log = lambda p, lines: (order.append("log"), orig_append(p, lines))[1]
    dw._write_atomic = lambda p, raw: (order.append("registry"), orig_write(p, raw))[1]
    try:
        doc = run_doc([group_spec("A")])
        with ws(root) as w:
            w.confirm_plan(w.compute_plan(doc), actor=USER)
    finally:
        dw.DocxWorkspace._backup, dw.append_docx_log, dw._write_atomic = orig_backup, orig_append, orig_write
    assert order == ["backup", "log", "registry"]
    snaps = list((root / "backups" / SRC).iterdir())
    assert len(snaps) == 1 and (snaps[0] / "manifest.json").exists()


def test_state_after_first_ingestion(root):
    doc, plan = ingest_first(root)
    with ws(root) as w:
        reg = w.registry
        assert reg.latest_accepted()["doc_seq"] == 1 and reg.data["census_baseline"]["baseline_sha256"] == \
            census_sha256(CENSUS)
        assert len(reg.data["entries"]) == 2 + 3 and len(reg.data["keys"]) == 5
        kinds = [e["decision"] for e in w.lines]
        assert kinds == ["reconciliation_confirmed", "document_accepted", "census_baseline_set"]


# --------------------------------------------------------------- crash at each step + restart (§7.2)

@pytest.mark.parametrize("point", ["after_backup", "after_log", "before_registry"])
def test_crash_at_each_step_and_restart(root, point, monkeypatch):
    doc = run_doc([group_spec("A")])

    def crash(p):
        if p == point:
            raise RuntimeError("simulated crash")
    monkeypatch.setattr(dw, "_FAULT_HOOK", crash)
    with ws(root) as w:
        plan = w.compute_plan(doc)
        with pytest.raises(RuntimeError, match="simulated"):
            w.confirm_plan(plan, actor=USER)
    monkeypatch.setattr(dw, "_FAULT_HOOK", None)
    logged = (root / "ingest" / "review" / SRC / "decisions.jsonl").exists()
    assert logged == (point != "after_backup")
    assert not (root / "ingest" / "s4" / SRC / "id_registry.json").exists()            # registry never ahead
    with ws(root) as w:
        if point == "after_backup":
            assert w.recovered == [] and w.registry.data["plans"] == []
            w.confirm_plan(w.compute_plan(doc), actor=USER)                            # normal retry
        else:
            assert w.recovered == [w.lines[0]["id"]]                                   # replayed from the log
            assert w.registry.data["plans"][0]["plan_id"] == plan["plan_id"]
            ids = sorted(w.registry.data["entries"])
            assert sorted(v["item_id"] for v in w.lines[0]["target"]["assigned_ids"].values()) == ids
    with ws(root) as w:                                                                # idempotent restart
        assert w.recovered == [] and len(w.registry.data["plans"]) == 1
        assert len([e for e in w.lines if e["decision"] == "reconciliation_confirmed"]) == 1


def test_crash_during_decision_with_registry_effect_is_recovered(root, monkeypatch):
    ingest_first(root, baseline=False)
    monkeypatch.setattr(dw, "_FAULT_HOOK", lambda p: (_ for _ in ()).throw(RuntimeError("x")) if p == "after_log"
                        else None)
    with ws(root) as w:
        with pytest.raises(RuntimeError):
            w.set_census_baseline(1, CENSUS, actor=USER)
    monkeypatch.setattr(dw, "_FAULT_HOOK", None)
    with ws(root) as w:
        assert w.registry.data["census_baseline"]["baseline_sha256"] == census_sha256(CENSUS)
        assert len(w.recovered) == 1


# --------------------------------------------------------------- damaged log / registry: fail-closed

def _log(root):
    return root / "ingest" / "review" / SRC / "decisions.jsonl"


def test_truncated_log_with_registry_effect_is_refused(root):
    ingest_first(root)
    p = _log(root)
    lines = p.read_bytes().split(b"\n")[:-1]
    p.write_bytes(b"\n".join(lines[:-1]) + b"\n")                  # last line (baseline) removed cleanly
    with pytest.raises(DocxWorkspaceError, match="E-28"):
        ws(root).__enter__()


@pytest.mark.parametrize("damage", [lambda b: b[:-5], lambda b: b.replace(b"user:tester", b"user:mallory", 1),
                                    lambda b: b.split(b"\n", 1)[1]])
def test_damaged_log_is_refused(root, damage):
    ingest_first(root)
    p = _log(root)
    p.write_bytes(damage(p.read_bytes()))
    with pytest.raises((DocxLogError, DocxWorkspaceError)):
        ws(root).__enter__()


def test_damaged_registry_is_refused(root):
    ingest_first(root)
    p = root / "ingest" / "s4" / SRC / "id_registry.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["keys"].clear()
    p.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(DocxRegistryError):
        ws(root).__enter__()


# --------------------------------------------------------------- census baseline (CB-3, CB-6, CB-7)

def test_census_baseline_absent_damaged_inconsistent(root):
    ingest_first(root, baseline=False)
    with ws(root) as w:
        plan = w.compute_plan(run_doc([group_spec("A"), group_spec("B", questions=2)], sha="file2"))
        assert plan["census_warnings"][0].startswith("no census baseline")              # absent: no L1/L2
        assert not {it["level"] for it in plan["items"]} & {"L1", "L2"}
        w.set_census_baseline(1, CENSUS, actor=USER)
        assert w.set_census_baseline(1, CENSUS, actor=USER) == []                      # DL-7
        with pytest.raises(DocxWorkspaceError, match="CB-6"):
            w.set_census_baseline(1, dict(CENSUS, anomalies=1), actor=USER)
    p = root / "ingest" / "s4" / SRC / "id_registry.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["census_baseline"]["census"]["anomalies"] = 7                                    # damaged
    p.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(DocxRegistryError, match="damaged"):
        ws(root).__enter__()
    d["census_baseline"]["baseline_sha256"] = census_sha256(d["census_baseline"]["census"])   # consistent but
    p.write_text(json.dumps(d), encoding="utf-8")                                      # not what the log says
    with pytest.raises(DocxWorkspaceError, match="CB-7"):
        ws(root).__enter__()


def test_census_baseline_replacement_needs_explicit_decision(root):
    ingest_first(root)
    with ws(root) as w:
        new = dict(CENSUS, anomalies=2)
        w.set_census_baseline(1, new, actor=USER, replace=True)
        assert w.registry.data["census_baseline"]["baseline_sha256"] == census_sha256(new)
        with pytest.raises(Exception, match="user"):
            w.set_census_baseline(1, CENSUS, actor="s4", replace=True)


# --------------------------------------------------------------- idempotency (DL-7)

def test_repeated_actions_write_nothing(root):
    doc, plan = ingest_first(root)
    with ws(root) as w:
        n = len(w.lines)
        assert w.confirm_plan(plan, actor=USER) == []
        assert w.accept_document(1, actor=USER) == []
        assert len(read_docx_log(_log(root))) == n


def test_superseded_plan_is_refused(root):
    """A stale plan (computed on an earlier registry state) is refused with E-14. Changed with the rev. 3.2 A6
    implementation (2026-11-22; not in the remediation §12.3 table): the original input, a copy of the confirmed plan
    with a forged `plan_id`, no longer reproduces its `plan_id` and is refused by A6 with E-38; a genuinely stale plan
    (intact, computed before the registry changed) is refused with E-14."""
    doc = run_doc([group_spec("A")])
    with ws(root) as w:
        p1 = w.compute_plan(doc)
        p1b = w.compute_plan(run_doc([group_spec("B")], sha="other", fp="other"))
        w.confirm_plan(p1, actor=USER)
        stale = dict(p1, plan_id="plan_" + "0" * 24)
        with pytest.raises(DocxWorkspaceError, match="E-38"):
            w.confirm_plan(stale, actor=USER)
        with pytest.raises(DocxWorkspaceError, match="E-14"):
            w.confirm_plan(p1b, actor=USER)


def test_acceptance_requires_a_confirmed_plan(root):
    with ws(root) as w:
        with pytest.raises(DocxWorkspaceError, match="no document"):
            w.accept_document(1, actor=USER)
