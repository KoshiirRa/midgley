"""
Regression tests for mathematical consistency across the /math guide,
3-2-1 crack spread units, California tax/compliance arithmetic,
return/persistence blending identities, and training-only preprocessing.
"""

import os
import numpy as np
import pandas as pd
import pytest

from src.carb_compliance import CARBComplianceConnector
from src.dashboard_generator import MATH_PATH
from src.diesel_regional import compute_321_refining_crack_spread
from src.feature_engineering import (
    compute_physical_cash_crack_321,
    create_feature_matrix,
    prepare_chronological_splits,
)
from src.models import (
    apply_gated_persistence_blending,
    reconstruct_price_forecasts,
    train_and_compare_models,
)
from src.zip_geocoding import HUB_BASELINE_TAXES, resolve_zip_code


def test_crack_spread_321_units_exact():
    """Verify G=$2.50/gal, D=$3.00/gal, C=$84.00/bbl yields $28/bbl and ~$0.666667/gal."""
    g, d, c = 2.50, 3.00, 84.00
    expected_bbl = (42.0 * (2.0 * g + d) - 3.0 * c) / 3.0
    expected_gal = (2.0 * g + d - 3.0 * (c / 42.0)) / 3.0

    assert expected_bbl == pytest.approx(28.0, abs=1e-9)
    assert expected_gal == pytest.approx(28.0 / 42.0, abs=1e-9)
    assert expected_gal == pytest.approx(0.666667, abs=1e-6)

    assert compute_physical_cash_crack_321(g, d, c) == pytest.approx(28.0, abs=1e-2)
    assert compute_321_refining_crack_spread(g, d, c) == pytest.approx(0.6667, abs=1e-4)

    dates = pd.date_range("2026-01-01", periods=60, freq="B")
    df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": g,
        "heating_oil": d,
        "wti_crude": c,
    })
    feat = create_feature_matrix(df, forecast_horizon=5)
    assert float(feat["crack_spread_321"].iloc[0]) == pytest.approx(28.0, abs=1e-6)
    assert float(feat["crack_spread_321_gal"].iloc[0]) == pytest.approx(28.0 / 42.0, abs=1e-6)


def test_california_tax_and_compliance_arithmetic():
    """Verify CA tax component arithmetic and hub baseline consistency."""
    # Illustrative CEC all-in sum (statutory excise + federal + est sales/UST + est CARB compliance)
    all_in_components = [0.634, 0.250, 0.185, 0.150, 0.184]
    assert round(sum(all_in_components), 3) == 1.403

    # Historical FY 2024-25 state-only subtotal (excluding federal excise & sales tax)
    fy24_25_state_only = [0.596, 0.234, 0.088, 0.035]
    assert round(sum(fy24_25_state_only), 3) == 0.953

    # Dynamic CARB compliance formulas
    conn = CARBComplianceConnector()
    lcfs_fee = conn.calculate_lcfs_gasoline_fee(72.50, target_ci=88.25, baseline_ci=100.82)
    cap_fee = conn.calculate_cap_and_trade_gasoline_fee(38.20)
    assert lcfs_fee == pytest.approx(72.50 * ((100.82 - 88.25) / 1_000_000.0) * 121.78, abs=1e-4)
    assert cap_fee == pytest.approx(38.20 * 0.008887, abs=1e-4)

    # LA hub baseline excise rate matches Oakland/Bay Area (not mixed with CARB compliance bundle)
    assert HUB_BASELINE_TAXES["los_angeles"] == HUB_BASELINE_TAXES["oakland"] == 0.634
    la_zip = resolve_zip_code("90012")
    assert la_zip["locale_code"] == "los_angeles"
    assert abs(la_zip["tax_delta_per_gal"]) < 0.10


def test_return_and_persistence_blending_identities():
    """
    Verify:
    1. Zero predicted return yields today's price P_t.
    2. lambda = 0 yields exact persistence P_t.
    3. (1 - lambda) * P_t + lambda * P_t * (1 + r_hat) == P_t * (1 + lambda * r_hat).
    """
    p_t = 3.50

    # Zero return -> exact P_t
    assert p_t * (1.0 + 0.0) == pytest.approx(p_t, abs=1e-9)
    rec = reconstruct_price_forecasts(np.array([0.0]), np.array([p_t]), target_mode="return")
    assert float(rec[0]) == pytest.approx(p_t, abs=1e-9)

    # lambda = 0 -> exact persistence P_t regardless of predicted return
    for r_hat in (-0.12, -0.03, 0.0, 0.04, 0.15):
        raw_pred = p_t * (1.0 + r_hat)
        blended_zero = apply_gated_persistence_blending(
            raw_pred_price=raw_pred,
            current_base_price=p_t,
            lambda_vol=0.0,
            guardrail_active=False,
        )
        assert blended_zero == pytest.approx(p_t, abs=1e-4)

    # Coherent identity across (r_hat, lambda)
    for r_hat in (-0.08, 0.0, 0.06):
        raw_pred = p_t * (1.0 + r_hat)
        for lam in (0.0, 0.25, 0.5, 0.85, 1.0):
            lhs = apply_gated_persistence_blending(
                raw_pred_price=raw_pred,
                current_base_price=p_t,
                lambda_vol=lam,
                guardrail_active=False,
            )
            rhs = round(p_t * (1.0 + lam * r_hat), 4)
            assert lhs == pytest.approx(rhs, abs=1e-4)


def test_preprocessing_fitted_only_on_training_data():
    """Verify StandardScaler in train_and_compare_models is fitted strictly on X_train."""
    rng = np.random.default_rng(42)
    n = 120
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    rbob = 2.40 + np.cumsum(rng.normal(0.0, 0.02, size=n))
    df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": rbob * 30.0 + rng.normal(0.0, 1.0, size=n),
        "heating_oil": rbob + 0.25 + rng.normal(0.0, 0.02, size=n),
    })
    feat = create_feature_matrix(df, forecast_horizon=5)
    splits_clean = prepare_chronological_splits(feat, train_ratio=0.8, forecast_horizon=5, predict_returns=True)

    # Deep copy and inject massive outliers into X_test ONLY
    splits_perturbed = {k: (v.copy() if hasattr(v, "copy") else v) for k, v in splits_clean.items()}
    splits_perturbed["X_test_quant"] = splits_clean["X_test_quant"] * 1000.0 + 50000.0
    splits_perturbed["X_test_hybrid"] = splits_clean["X_test_hybrid"] * 1000.0 + 50000.0

    res_clean = train_and_compare_models(splits_clean, model_type="ridge")
    res_perturbed = train_and_compare_models(splits_perturbed, model_type="ridge")

    scaler_clean = res_clean["model_hybrid"].named_steps["standardscaler"]
    scaler_perturbed = res_perturbed["model_hybrid"].named_steps["standardscaler"]

    np.testing.assert_allclose(scaler_clean.mean_, scaler_perturbed.mean_, rtol=0.0, atol=0.0)
    np.testing.assert_allclose(scaler_clean.scale_, scaler_perturbed.scale_, rtol=0.0, atol=0.0)

    # Zero-intercept Ridge on return targets
    est = res_clean["model_hybrid"].named_steps.get("ridgecv", res_clean["model_hybrid"].named_steps.get("ridge"))
    assert est.fit_intercept is False


def test_math_guide_html_reconciles_all_three_issues():
    """Verify docs/math.html reconciles Sections 1, 10, 11, 12, 13, and 15."""
    assert os.path.exists(MATH_PATH)
    with open(MATH_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    # 1. 3-2-1 crack spread units corrected (no double division of $/gal by 42)
    assert r"\text{Crack}_{321,\$/\text{bbl}, t} = \frac{42\left(2 P_{\text{RBOB}, t} + P_{\text{ULSD}, t}\right) - 3 P_{\text{WTI}, t}}{3}" in html
    assert r"\text{Crack}_{321,\$/\text{gal}, t} = \frac{2 P_{\text{RBOB}, t} + P_{\text{ULSD}, t} - 3\left(\frac{P_{\text{WTI}, t}}{42}\right)}{3} = \frac{\text{Crack}_{321,\$/\text{bbl}, t}}{42}" in html
    assert r"\text{Crack}_{321, t}^{\text{gal}} = \frac{\text{Crack}_{321, t}}{42.0}" not in html

    # 2. California tax decomposition reconciled ($1.403 all-in vs $0.953 FY24-25 state-only)
    assert "$1.403" in html
    assert "$0.953" in html
    assert "already embed" in html.lower()

    # 3. Return model, DV-GPB blending, and two-stage master estimator reconciled
    assert r"\hat{P}_{t+h} = (1 - \lambda_{\text{vol}}) P_t + \lambda_{\text{vol}} P_t (1 + \hat{r}_{t+h}) = P_t (1 + \lambda_{\text{vol}} \hat{r}_{t+h})" in html
    assert r"\beta_0 + \sum_{k=1}^K \beta_k X_{k, t}" not in html
    assert "Stage 1 Wholesale RBOB Return Estimator" in html
    assert "Stage 2 Regional Retail Pass-Through" in html
