"""
tests/test_docs_parity.py
Automated test suite asserting 100% byte-for-byte parity between root
documentation files and their docs/ mirrors (Issue #337).
"""
import os
import pandas as pd
import pytest
from scripts.verify_docs_parity import DOC_PAIRS, check_docs_parity, REPO_ROOT
from src.readme_updater import END_TAG, START_TAG, update_readme_forecasts


def test_core_docs_parity():
    """Assert all 6 core documentation pairs in root and docs/ are in 100% parity."""
    matched, errors = check_docs_parity(repo_root=REPO_ROOT, verbose=False)
    assert matched, (
        "Documentation content drift detected between root and docs/ mirrors:\n"
        + "\n".join(errors)
        + "\nRun 'python scripts/verify_docs_parity.py --sync' to synchronize."
    )


@pytest.mark.parametrize("root_rel, docs_rel", DOC_PAIRS)
def test_individual_doc_pair_parity(root_rel, docs_rel):
    """Test individual file pair parity with precise error reporting."""
    root_path = os.path.join(REPO_ROOT, root_rel)
    docs_path = os.path.join(REPO_ROOT, docs_rel)

    assert os.path.exists(root_path), f"Canonical root doc missing: {root_rel}"
    assert os.path.exists(docs_path), f"Mirrored doc missing: {docs_rel}"

    with open(root_path, "r", encoding="utf-8") as f1, open(docs_path, "r", encoding="utf-8") as f2:
        c1 = f1.read()
        c2 = f2.read()

    assert c1 == c2, f"Content drift detected between {root_rel} and {docs_rel}"


def test_update_readme_forecasts_keeps_docs_mirror_byte_identical(tmp_path):
    """Regression test for Issue #899: updating README.md forecasts keeps docs/README.md byte-identical."""
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()

    for root_rel, docs_rel in DOC_PAIRS:
        if root_rel == "README.md":
            continue
        content = f"# Placeholder for {root_rel}\n"
        (tmp_path / root_rel).write_text(content, encoding="utf-8", newline="\n")
        (tmp_path / docs_rel).write_text(content, encoding="utf-8", newline="\n")

    readme_path = tmp_path / "README.md"
    docs_readme_path = docs_dir / "README.md"
    readme_path.write_text(
        f"# Midgley\n\n{START_TAG}\nOld root table\n{END_TAG}\n\n## Footer\n",
        encoding="utf-8",
        newline="\n",
    )
    docs_readme_path.write_text(
        f"# Midgley\n\n{START_TAG}\nStale docs mirror table\n{END_TAG}\n\n## Footer\n",
        encoding="utf-8",
        newline="\n",
    )

    history_csv = tmp_path / "prediction_history.csv"
    pd.DataFrame([
        {
            "region": "National",
            "predicted_5d_price": 3.145,
            "current_base_price": 3.180,
            "forecast_target_date": "2026-12-26",
            "forecast_horizon_days": 5,
            "run_type": "DAILY_SCHEDULED_LIVE",
        },
        {
            "region": "Tulsa_OK",
            "predicted_5d_price": 3.760,
            "current_base_price": 3.810,
            "forecast_target_date": "2026-12-26",
            "forecast_horizon_days": 5,
            "run_type": "DAILY_SCHEDULED_LIVE",
        },
    ]).to_csv(history_csv, index=False)

    update_readme_forecasts(readme_path=str(readme_path), history_csv_path=str(history_csv))

    root_bytes = readme_path.read_bytes()
    mirror_bytes = docs_readme_path.read_bytes()
    assert root_bytes == mirror_bytes
    assert b"\r\n" not in root_bytes
    assert b"$3.145" in mirror_bytes
    assert b"$3.760" in mirror_bytes

    matched, errors = check_docs_parity(repo_root=str(tmp_path), verbose=False)
    assert matched, f"Simulated README update broke docs parity: {errors}"


def test_update_readme_forecasts_non_readme_path_does_not_create_stray_mirror(tmp_path):
    """Updating an arbitrary temporary Markdown file must not create a stray docs/README.md."""
    custom_md = tmp_path / "temp_readme_copy.md"
    custom_md.write_text(
        f"# Scratch\n\n{START_TAG}\nOld\n{END_TAG}\n",
        encoding="utf-8",
        newline="\n",
    )
    history_csv = tmp_path / "prediction_history.csv"
    pd.DataFrame([
        {
            "region": "National",
            "predicted_5d_price": 3.120,
            "current_base_price": 3.150,
            "forecast_target_date": "2026-12-26",
        },
    ]).to_csv(history_csv, index=False)

    update_readme_forecasts(readme_path=str(custom_md), history_csv_path=str(history_csv))

    assert "$3.120" in custom_md.read_text(encoding="utf-8")
    assert not (tmp_path / "docs" / "README.md").exists()


def test_weekly_model_review_workflow_syncs_docs_parity():
    """Weekly workflow must sync docs mirrors after --dashboard-only and before commit."""
    workflow_path = os.path.join(REPO_ROOT, ".github", "workflows", "weekly_model_review.yml")
    with open(workflow_path, "r", encoding="utf-8") as f:
        content = f.read()

    dashboard_idx = content.index("python run_all.py --dashboard-only")
    sync_idx = content.index("python scripts/verify_docs_parity.py --sync")
    commit_idx = content.index("git add README.md MODEL_LEARNING.md docs data")

    assert dashboard_idx < sync_idx < commit_idx
    assert 'group: "production-data-deployment"' in content
