"""Step 8: two synthetic document versions end to end through DocxWorkspace — ingest, review decisions, a revised
document (deletion + edit), carry-over by item_id across the key shift, restart idempotency, rollback archive."""

import copy
import json

import pytest

import pipeline.docx_workspace as dw
from pipeline.docx_workspace import DocxWorkspace, DocxWorkspaceError, archive_docx_source_artifacts
from pipeline.s4_staging import approve_content
from tests.docx_v2_helpers import CENSUS, USER, bind_records, group_spec, run_doc
from tests.s4_helpers import DOC_FP, DOCX_SRC, docx_reading

V1 = [group_spec(f"G{i}") for i in range(1, 8)]
V2 = V1[1:4] + [group_spec("G5", options=[["oG51", "oG52-edited", "oG53", "oG54"]])] + V1[5:]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("TEPS_DATA_DIR", raising=False)
    monkeypatch.setattr(dw, "_git_config", lambda key: None)
    r = tmp_path / "docx_root"
    r.mkdir()
    return r


def W(root):
    return DocxWorkspace(root, DOCX_SRC, test_mode=True)


def rekey(rec, old, new):
    r = copy.deepcopy(rec)
    r["ingest"]["item_key"] = r["ingest"]["item_key"].replace(old, new)
    return r


def test_two_versions_end_to_end(root, tmp_path):
    # ---- version 1
    with W(root) as w:
        w.confirm_plan(w.compute_plan(run_doc(V1, fp=DOC_FP, src=DOCX_SRC)), actor=USER)
        w.accept_document(1, actor=USER)
        w.set_census_baseline(1, CENSUS, actor=USER)
        pr, qr, _ = docx_reading()
        pr, qr = bind_records(w.registry, pr, qr)
        w.write_staging_record(pr, 1)
        w.record_decision(approve_content, qr, actor=USER)
        q_id = qr["item"]["question_id"]
        g1 = w.registry.owner(f"k2|rp|{DOCX_SRC}|g001")
    # ---- version 2: group 1 deleted (every key shifts), group 5 option 2 edited
    with W(root) as w:
        plan = w.compute_plan(run_doc(V2, sha="v2", fp="f" * 64, src=DOCX_SRC))
        lv = {it["candidate"]["item_key"].split("|", 3)[3]: it["level"] for it in plan["items"]}
        why = {it["candidate"]["item_key"].split("|", 3)[3]: it["reason"] for it in plan["items"]}
        assert g1 in plan["missing"] and lv["g004"] == "L3" and why["g004|q01"] == "changed"
        # RV-03 cascade: the edited question keeps its old key while undecided, so the later shifted questions
        # cannot take their new keys and become key_held proposals too
        assert why["g005|q01"] == why["g006|q01"] == "key_held"
        w.confirm_plan(plan, actor=USER)
        assert w.registry.owner(f"k2|rq|{DOCX_SRC}|g007|q01") == q_id                 # held at its old key
        # the chain is decided as a whole (RISK_REMEDIATION §3): the changed root explicitly, the demoted members
        # by default to their original exact matches
        (ch,) = w.registry.data["chains"]
        rp = next(x for x in w.registry.data["proposals"] if x["candidate"]["item_key"].endswith("g004|q01"))
        w.decide_chain(ch["chain_id"], {rp["proposal_id"]: {"decision": "same_item",
                                                            "entry_id": rp["entry_candidates"][0]}}, actor=USER)
        assert not [x for x in w.registry.data["proposals"] if x["status"] == "open"]
        w.accept_document(2, actor=USER)
        assert w.registry.latest_accepted()["doc_seq"] == 2
        assert w.registry.owner(f"k2|rq|{DOCX_SRC}|g006|q01") == q_id                 # same ID, new key
        assert w.registry.entry(g1)["presence"] == "missing"
        # carry-over follows the item_id across the key shift
        moved_q = rekey(qr, "g007", "g006")
        out = w.carry_over(moved_q, pr["item"])
        assert out["ingest"]["approvals"]["content"]["status"] == "approved"
        with pytest.raises(DocxWorkspaceError, match="current key"):
            w.record_decision(approve_content, qr, actor=USER)                        # stale key refused
        n_lines = len(w.lines)
        reg_bytes = w.registry.to_bytes()
    # ---- restart: nothing replayed, nothing rewritten
    with W(root) as w:
        assert w.recovered == [] and len(w.lines) == n_lines and w.registry.to_bytes() == reg_bytes
        m = archive_docx_source_artifacts(w, tmp_path / "archive")
    man = json.loads(m.read_text(encoding="utf-8"))
    assert all(a["verified"] for a in man["artifacts"] if a["present"])
    kinds = [x["decision"] for x in json.loads("[" + ",".join(
        (root / "ingest" / "review" / DOCX_SRC / "decisions.jsonl").read_text(encoding="utf-8").splitlines()) + "]")]
    assert kinds.count("reconciliation_confirmed") == 2 and kinds.count("document_accepted") == 2
