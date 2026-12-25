"""
Model Training & Ablation Evaluation Module
Trains Quantitative Baseline vs. LLM-Augmented Hybrid Forecasting Models
and computes rigorous error metrics & directional accuracy.
"""

from __future__ import annotations

import itertools
import math
import os
from typing import Any, Optional, Dict, List, Tuple, Union
import numpy as np
import pandas as pd
from scipy import stats
from sklearn.linear_model import Ridge, RidgeCV
from sklearn.ensemble import RandomForestRegressor
try:
    from xgboost import XGBRegressor
    HAS_XGBOOST = True
except ImportError:
    HAS_XGBOOST = False

try:
    from src.timesfm_forecaster import TimesFMForecaster, HAS_TIMESFM
except ImportError:
    try:
        from timesfm_forecaster import TimesFMForecaster, HAS_TIMESFM
    except ImportError:
        TimesFMForecaster = None
        HAS_TIMESFM = False

from sklearn.metrics import mean_absolute_error, mean_squared_error
import logging

try:
    from src.wandb_logger import (
        init_wandb_run,
        log_model_training_run,
        finish_wandb_run,
        is_wandb_enabled
    )
except ImportError:
    try:
        from wandb_logger import (
            init_wandb_run,
            log_model_training_run,
            finish_wandb_run,
            is_wandb_enabled
        )
    except ImportError:
        init_wandb_run = lambda *args, **kwargs: None
        log_model_training_run = lambda *args, **kwargs: None
        finish_wandb_run = lambda *args, **kwargs: None
        is_wandb_enabled = lambda *args, **kwargs: False

try:
    from src.market_calendar import get_trading_calendar
except ImportError:
    try:
        from market_calendar import get_trading_calendar
    except ImportError:
        get_trading_calendar = None

logger = logging.getLogger(__name__)


def _compute_forecast_target_date(origin_date: Any, horizon: int) -> Optional[str]:
    """Computes target date strictly using exchange trading calendar (Finding A-5)."""
    if origin_date is None:
        return None
    if get_trading_calendar is not None:
        try:
            return get_trading_calendar().get_target_date_for_horizon(origin_date, horizon)
        except Exception:
            pass
    try:
        return pd.bdate_range(start=pd.to_datetime(origin_date), periods=horizon + 1)[-1].strftime('%Y-%m-%d')
    except Exception:
        return None


def _check_roll_straddling(origin_date: Any, target_date: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Checks whether forecast window crosses NYMEX RBOB contract roll expiry (Finding A-8)."""
    if origin_date is None or target_date is None:
        return False, None
    if get_trading_calendar is not None:
        try:
            is_straddle, expiry_dt = get_trading_calendar().is_roll_straddling(origin_date, target_date)
            expiry_str = expiry_dt.strftime('%Y-%m-%d') if expiry_dt else None
            return is_straddle, expiry_str
        except Exception:
            pass
    return False, None

def evaluate_predictions(y_true: pd.Series, y_pred: np.ndarray, y_current: pd.Series = None) -> dict:
    """
    Computes regression evaluation metrics: MAE, RMSE, MAPE, and Directional Hit Rate.
    """
    y_true_arr = np.array(y_true)
    mae = mean_absolute_error(y_true_arr, y_pred)
    rmse = np.sqrt(mean_squared_error(y_true_arr, y_pred))
    mape = np.mean(np.abs((y_true_arr - y_pred) / y_true_arr)) * 100.0
    
    directional_acc = None
    if y_current is not None:
        y_curr_arr = np.array(y_current)
        true_direction = np.sign(y_true_arr - y_curr_arr)
        pred_direction = np.sign(y_pred - y_curr_arr)
        directional_acc = np.mean(true_direction == pred_direction) * 100.0
        
    return {
        "MAE": round(mae, 4),
        "RMSE": round(rmse, 4),
        "MAPE (%)": round(mape, 2),
        "Directional Accuracy (%)": round(directional_acc, 2) if directional_acc is not None else "N/A"
    }


def evaluate_baseline_comparisons(y_true: pd.Series, y_current: pd.Series, ma_5d: pd.Series = None) -> dict:
    """
    Computes Naive Persistence (P_{t+h} = P_t) and 5-Day Moving Average benchmark metrics (Issue #43).
    """
    y_curr_arr = np.array(y_current)
    pred_persistence = y_curr_arr
    metrics_persistence = evaluate_predictions(y_true, pred_persistence, y_current)
    
    metrics_ma = None
    if ma_5d is not None:
        pred_ma = np.array(ma_5d)
        metrics_ma = evaluate_predictions(y_true, pred_ma, y_current)
        
    return {
        "metrics_persistence": metrics_persistence,
        "metrics_moving_avg": metrics_ma,
        "predictions_persistence": pred_persistence
    }


def compute_quantstats_risk_metrics(returns: np.ndarray, rf_rate: float = 0.0) -> dict:
    """
    Computes QuantStats-equivalent portfolio risk & performance metrics (Issue #120):
    - Sharpe Ratio, Sortino Ratio, Max Drawdown (%), Calmar Ratio, Tail Ratio, Win Rate (%), Profit Factor.
    """
    returns_arr = np.array(returns, dtype=float)
    returns_arr = returns_arr[~np.isnan(returns_arr)]
    
    if len(returns_arr) == 0:
        return {
            "sharpe": 0.0, "sortino": 0.0, "max_drawdown_pct": 0.0,
            "calmar": 0.0, "tail_ratio": 1.0, "win_rate_pct": 0.0, "profit_factor": 1.0
        }
        
    mean_ret = np.mean(returns_arr) - rf_rate
    std_ret = np.std(returns_arr)
    
    sharpe = (mean_ret / std_ret * np.sqrt(252)) if std_ret > 0 else 0.0
    
    downside_returns = returns_arr[returns_arr < 0]
    downside_std = np.std(downside_returns) if len(downside_returns) > 0 else 0.0
    sortino = (mean_ret / downside_std * np.sqrt(252)) if downside_std > 0 else 0.0
    
    cum_returns = np.cumprod(1 + returns_arr)
    running_max = np.maximum.accumulate(cum_returns)
    drawdowns = (cum_returns - running_max) / running_max
    max_dd_pct = float(np.min(drawdowns)) * 100.0 if len(drawdowns) > 0 else 0.0
    
    annualized_return = (cum_returns[-1] ** (252 / max(1, len(returns_arr))) - 1) if len(returns_arr) > 0 else 0.0
    calmar = (annualized_return / (abs(max_dd_pct) / 100.0)) if abs(max_dd_pct) > 0 else 0.0
    
    p95 = np.percentile(returns_arr, 95)
    p5 = abs(np.percentile(returns_arr, 5))
    tail_ratio = (p95 / p5) if p5 > 0 else 1.0
    
    wins = returns_arr[returns_arr > 0]
    losses = returns_arr[returns_arr < 0]
    win_rate_pct = (len(wins) / len(returns_arr) * 100.0) if len(returns_arr) > 0 else 0.0
    
    gross_profit = np.sum(wins) if len(wins) > 0 else 0.0
    gross_loss = abs(np.sum(losses)) if len(losses) > 0 else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else 1.0
    
    return {
        "sharpe": round(float(sharpe), 2),
        "sortino": round(float(sortino), 2),
        "max_drawdown_pct": round(float(max_dd_pct), 2),
        "calmar": round(float(calmar), 2),
        "tail_ratio": round(float(tail_ratio), 2),
        "win_rate_pct": round(float(win_rate_pct), 2),
        "profit_factor": round(float(profit_factor), 2)
    }


def compute_shap_feature_attributions(model, X_sample: pd.DataFrame, feature_names: list = None) -> dict:
    """
    Computes SHAP-equivalent feature attribution values (phi_i) for model interpretability (Issue #114).
    Calculates exact feature contributions: phi_i = coef_i * std_i for linear/Ridge models,
    or feature_importance_i for tree/ensemble models.
    """
    X_arr = np.array(X_sample, dtype=float)
    if feature_names is None:
        feature_names = list(X_sample.columns) if hasattr(X_sample, 'columns') else [f"feature_{i}" for i in range(X_arr.shape[1])]

    if len(X_arr) == 0:
        return {}

    try:
        import shap
        explainer = shap.Explainer(model, X_arr)
        shap_values = explainer(X_arr)
        mean_abs_shap = np.mean(np.abs(shap_values.values), axis=0)
        sorted_indices = np.argsort(mean_abs_shap)[::-1]
        return {feature_names[i]: round(float(mean_abs_shap[i]), 4) for i in sorted_indices if i < len(feature_names)}
    except Exception:
        pass

    # Zero-dependency exact marginal feature attribution engine
    if hasattr(model, 'named_steps'):
        estimator = model.named_steps.get('ridgecv', model.named_steps.get('ridge', model))
    else:
        estimator = model
    
    if hasattr(estimator, 'coef_'):
        coefs = np.array(estimator.coef_).flatten()
        stds = np.std(X_arr, axis=0) if len(X_arr) > 1 else np.ones(X_arr.shape[1])
        stds[stds == 0] = 1.0
        attributions = np.abs(coefs[:len(feature_names)] * stds[:len(feature_names)])
    elif hasattr(estimator, 'feature_importances_'):
        attributions = np.array(estimator.feature_importances_)[:len(feature_names)]
    else:
        attributions = np.ones(len(feature_names)) / max(1, len(feature_names))

    sorted_pairs = sorted(zip(feature_names, attributions), key=lambda x: x[1], reverse=True)
    return {name: round(float(val), 4) for name, val in sorted_pairs}


def transform_target(
    y_future: pd.Series,
    y_current: pd.Series,
    target_mode: str = "level"
) -> np.ndarray:
    """
    Transforms forward target commodity price into difference, log-return, or persistence residual target (Issue #360).
    Modes:
    - 'level': y = P_{t+h}
    - 'difference': y = P_{t+h} - P_t
    - 'return': y = ln(P_{t+h} / P_t)
    - 'persistence_residual': y = P_{t+h} - P_t
    """
    y_fut = np.array(y_future, dtype=float)
    y_curr = np.array(y_current, dtype=float)
    y_curr_safe = np.where(y_curr <= 0, 1.0, y_curr)

    if target_mode == "difference":
        return y_fut - y_curr
    elif target_mode == "return":
        return np.log(np.maximum(y_fut, 1e-4) / y_curr_safe)
    elif target_mode == "persistence_residual":
        return y_fut - y_curr
    else:
        return y_fut


def reconstruct_price_forecasts(
    y_pred: np.ndarray,
    y_current: np.ndarray,
    target_mode: str = "level"
) -> np.ndarray:
    """
    Reconstructs level price forecast P_{t+h} from model predictions under difference,
    return, or persistence-residual targets with stability bounds. (Issue #360)
    """
    y_p = np.array(y_pred, dtype=float)
    y_c = np.array(y_current, dtype=float)

    if target_mode == "difference" or target_mode == "persistence_residual":
        reconstructed = y_c + y_p
    elif target_mode == "return":
        bounded_return = np.clip(y_p, -0.25, 0.25)
        reconstructed = y_c * np.exp(bounded_return)
    else:
        reconstructed = y_p

    return np.clip(reconstructed, 0.10, 20.0)


def evaluate_target_formulations(
    X_train: pd.DataFrame,
    y_train_future: pd.Series,
    y_train_current: pd.Series,
    X_test: pd.DataFrame,
    y_test_future: pd.Series,
    y_test_current: pd.Series,
    target_modes: Optional[List[str]] = None
) -> Dict[str, Dict[str, Any]]:
    """
    Compares Level vs Difference vs Return vs Persistence-Residual target formulations (Issue #360).
    Computes Out-of-Sample MAE, RMSE, Directional Accuracy, and Persistence Uplift.
    """
    modes = target_modes or ["level", "difference", "return", "persistence_residual"]
    results = {}

    y_test_arr = np.array(y_test_future, dtype=float)
    y_test_curr_arr = np.array(y_test_current, dtype=float)

    # Persistence baseline
    err_pers = np.abs(y_test_curr_arr - y_test_arr)
    mae_pers = float(np.mean(err_pers))

    for mode in modes:
        y_tr_trans = transform_target(y_train_future, y_train_current, target_mode=mode)
        reg = Ridge(alpha=1.0)
        reg.fit(X_train, y_tr_trans)

        raw_preds = reg.predict(X_test)
        reconstructed_preds = reconstruct_price_forecasts(raw_preds, y_test_curr_arr, target_mode=mode)

        metrics = evaluate_predictions(y_test_future, reconstructed_preds, y_test_current)
        mae = metrics["MAE"]
        uplift = ((mae_pers - mae) / mae_pers) * 100.0 if mae_pers > 0 else 0.0

        results[mode] = {
            "target_mode": mode,
            "metrics": metrics,
            "persistence_uplift_pct": round(uplift, 2),
            "reconstructed_predictions": reconstructed_preds
        }

    return results



COMPONENT_NAMES = {
    "futures_commodity": "Futures & Commodity Benchmark",
    "refining_crack_margin": "Refining Yield & Crack Spread",
    "weather_environmental": "Weather & Environmental Signals",
    "tax_regulatory": "Tax & Regulatory Overhead",
    "unstructured_sentiment": "Unstructured Intelligence & Sentiment",
    "regional_logistics": "Regional Logistics & Hub Delivery"
}

LOCALE_COMPONENT_WEIGHTS = {
    "Oakland_CA": {"tax_regulatory": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "unstructured_sentiment": 0.10, "weather_environmental": 0.05, "regional_logistics": 0.05},
    "BayArea_CA": {"tax_regulatory": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "unstructured_sentiment": 0.10, "weather_environmental": 0.05, "regional_logistics": 0.05},
    "SanFrancisco_CA": {"tax_regulatory": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "unstructured_sentiment": 0.10, "weather_environmental": 0.05, "regional_logistics": 0.05},
    "SanJose_CA": {"tax_regulatory": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "unstructured_sentiment": 0.10, "weather_environmental": 0.05, "regional_logistics": 0.05},
    "NorthBay_CA": {"tax_regulatory": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "unstructured_sentiment": 0.10, "weather_environmental": 0.05, "regional_logistics": 0.05},
    "Tulsa_OK": {"regional_logistics": 0.30, "refining_crack_margin": 0.30, "futures_commodity": 0.25, "weather_environmental": 0.10, "unstructured_sentiment": 0.03, "tax_regulatory": 0.02},
    "Newark_DE": {"refining_crack_margin": 0.35, "regional_logistics": 0.25, "futures_commodity": 0.20, "unstructured_sentiment": 0.10, "tax_regulatory": 0.05, "weather_environmental": 0.05},
    "Cincinnati_OH": {"regional_logistics": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "tax_regulatory": 0.10, "weather_environmental": 0.05, "unstructured_sentiment": 0.05},
    "Cincinnati_KY": {"regional_logistics": 0.35, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "tax_regulatory": 0.10, "weather_environmental": 0.05, "unstructured_sentiment": 0.05},
    "Greenville_NC": {"regional_logistics": 0.40, "futures_commodity": 0.25, "refining_crack_margin": 0.15, "weather_environmental": 0.10, "unstructured_sentiment": 0.05, "tax_regulatory": 0.05},
    "Charlotte_NC": {"regional_logistics": 0.40, "futures_commodity": 0.25, "refining_crack_margin": 0.15, "weather_environmental": 0.10, "unstructured_sentiment": 0.05, "tax_regulatory": 0.05},
    "Port_St_Lucie_FL": {"regional_logistics": 0.35, "futures_commodity": 0.25, "weather_environmental": 0.15, "tax_regulatory": 0.12, "refining_crack_margin": 0.08, "unstructured_sentiment": 0.05},
    "Chicago_IL": {"tax_regulatory": 0.30, "refining_crack_margin": 0.25, "regional_logistics": 0.20, "futures_commodity": 0.15, "unstructured_sentiment": 0.05, "weather_environmental": 0.05},
    "Chicago": {"tax_regulatory": 0.30, "refining_crack_margin": 0.25, "regional_logistics": 0.20, "futures_commodity": 0.15, "unstructured_sentiment": 0.05, "weather_environmental": 0.05},
    "Houston_TX": {"refining_crack_margin": 0.35, "futures_commodity": 0.25, "weather_environmental": 0.20, "regional_logistics": 0.10, "unstructured_sentiment": 0.05, "tax_regulatory": 0.05},
    "Houston": {"refining_crack_margin": 0.35, "futures_commodity": 0.25, "weather_environmental": 0.20, "regional_logistics": 0.10, "unstructured_sentiment": 0.05, "tax_regulatory": 0.05},
    "Los_Angeles_CA": {"tax_regulatory": 0.35, "refining_crack_margin": 0.30, "futures_commodity": 0.15, "regional_logistics": 0.10, "weather_environmental": 0.05, "unstructured_sentiment": 0.05},
    "Los_Angeles": {"tax_regulatory": 0.35, "refining_crack_margin": 0.30, "futures_commodity": 0.15, "regional_logistics": 0.10, "weather_environmental": 0.05, "unstructured_sentiment": 0.05},
    "Denver_CO": {"refining_crack_margin": 0.35, "regional_logistics": 0.25, "futures_commodity": 0.20, "weather_environmental": 0.10, "tax_regulatory": 0.05, "unstructured_sentiment": 0.05},
    "Denver": {"refining_crack_margin": 0.35, "regional_logistics": 0.25, "futures_commodity": 0.20, "weather_environmental": 0.10, "tax_regulatory": 0.05, "unstructured_sentiment": 0.05},
    "New_York_NY": {"refining_crack_margin": 0.30, "futures_commodity": 0.25, "tax_regulatory": 0.20, "regional_logistics": 0.15, "weather_environmental": 0.05, "unstructured_sentiment": 0.05},
    "New_York": {"refining_crack_margin": 0.30, "futures_commodity": 0.25, "tax_regulatory": 0.20, "regional_logistics": 0.15, "weather_environmental": 0.05, "unstructured_sentiment": 0.05},
    "Seattle_WA": {"refining_crack_margin": 0.30, "tax_regulatory": 0.25, "futures_commodity": 0.20, "regional_logistics": 0.15, "unstructured_sentiment": 0.05, "weather_environmental": 0.05},
    "Seattle": {"refining_crack_margin": 0.30, "tax_regulatory": 0.25, "futures_commodity": 0.20, "regional_logistics": 0.15, "unstructured_sentiment": 0.05, "weather_environmental": 0.05},
    "Phoenix_AZ": {"regional_logistics": 0.40, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "weather_environmental": 0.07, "unstructured_sentiment": 0.05, "tax_regulatory": 0.03},
    "Phoenix": {"regional_logistics": 0.40, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "weather_environmental": 0.07, "unstructured_sentiment": 0.05, "tax_regulatory": 0.03},
    "Anchorage_AK": {"regional_logistics": 0.45, "weather_environmental": 0.25, "refining_crack_margin": 0.15, "futures_commodity": 0.10, "unstructured_sentiment": 0.03, "tax_regulatory": 0.02},
    "Anchorage": {"regional_logistics": 0.45, "weather_environmental": 0.25, "refining_crack_margin": 0.15, "futures_commodity": 0.10, "unstructured_sentiment": 0.03, "tax_regulatory": 0.02},
    "Honolulu_HI": {"regional_logistics": 0.45, "refining_crack_margin": 0.20, "futures_commodity": 0.20, "weather_environmental": 0.08, "tax_regulatory": 0.05, "unstructured_sentiment": 0.02},
    "Honolulu": {"regional_logistics": 0.45, "refining_crack_margin": 0.20, "futures_commodity": 0.20, "weather_environmental": 0.08, "tax_regulatory": 0.05, "unstructured_sentiment": 0.02},
    "Guam_GU": {"regional_logistics": 0.50, "futures_commodity": 0.20, "weather_environmental": 0.15, "refining_crack_margin": 0.10, "unstructured_sentiment": 0.03, "tax_regulatory": 0.02},
    "Guam": {"regional_logistics": 0.50, "futures_commodity": 0.20, "weather_environmental": 0.15, "refining_crack_margin": 0.10, "unstructured_sentiment": 0.03, "tax_regulatory": 0.02},
    "San_Juan_PR": {"regional_logistics": 0.45, "futures_commodity": 0.25, "weather_environmental": 0.15, "refining_crack_margin": 0.10, "tax_regulatory": 0.03, "unstructured_sentiment": 0.02},
    "San_Juan": {"regional_logistics": 0.45, "futures_commodity": 0.25, "weather_environmental": 0.15, "refining_crack_margin": 0.10, "tax_regulatory": 0.03, "unstructured_sentiment": 0.02},
    "Boston_MA": {"regional_logistics": 0.40, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "weather_environmental": 0.10, "tax_regulatory": 0.03, "unstructured_sentiment": 0.02},
    "Boston": {"regional_logistics": 0.40, "refining_crack_margin": 0.25, "futures_commodity": 0.20, "weather_environmental": 0.10, "tax_regulatory": 0.03, "unstructured_sentiment": 0.02},
    "National": {"futures_commodity": 0.45, "refining_crack_margin": 0.25, "unstructured_sentiment": 0.15, "weather_environmental": 0.075, "regional_logistics": 0.05, "tax_regulatory": 0.025}
}

COMPONENT_DESCRIPTIONS = {
    "futures_commodity": {
        "up": "NYMEX RBOB futures momentum and Cushing WTI crude benchmark gains",
        "down": "Softening NYMEX energy futures contract prices",
        "flat": "Stable energy commodity baseline"
    },
    "refining_crack_margin": {
        "up": "3-2-1 refining crack margin expansion & regional plant utilization tightness",
        "down": "Narrowing refining margins and elevated product yield",
        "flat": "Steady refinery utilization"
    },
    "weather_environmental": {
        "up": "NOAA severe weather risks, convective alerts & freeze warnings",
        "down": "Favorable multi-basin weather conditions",
        "flat": "Neutral weather impact"
    },
    "tax_regulatory": {
        "up": "Statutory motor fuel tax fees & CARB summer-blend compliance overhead",
        "down": "Tax relief or off-peak RVP specification",
        "flat": "Fixed statutory tax overhead"
    },
    "unstructured_sentiment": {
        "up": "Geopolitical supply risk news & executive social media hawkish posts",
        "down": "OPEC price pressure talkdown & dovish geopolitical news",
        "flat": "Neutral news sentiment"
    },
    "regional_logistics": {
        "up": "Delivery hub rack margin expansion & pipeline/barge throughput constraints",
        "down": "Ecodeveloped pipeline loading flows",
        "flat": "Unrestricted terminal dispatch"
    }
}


def compute_locale_feature_attribution_breakdown(
    region_code: str,
    base_price: float,
    predicted_price: float,
    feature_attributions: Optional[Dict[str, float]] = None
) -> dict:
    """
    Computes component-level signed dollar and percentage feature attributions
    and generates natural language driver breakdown per forecast (Issue #46, #470).
    
    When empirical linear model feature attributions (feature_attributions) are provided,
    they are normalized and scaled to the forecast delta. Otherwise, structural regional
    cost-component shares (LOCALE_COMPONENT_WEIGHTS) are utilized.
    Guarantees sum(delta_dollars) == round(predicted_price - base_price, 3).
    """
    total_delta = round(float(predicted_price) - float(base_price), 3)
    total_pct = round((total_delta / base_price) * 100.0, 2) if base_price > 0 else 0.0
    
    if feature_attributions and len(feature_attributions) > 0:
        methodology = "empirical_linear_features"
        raw_sum = sum(feature_attributions.values())
        raw_deltas = {}
        if abs(raw_sum) > 1e-6:
            # Scale proportionally to exact total_delta while preserving signs
            scale = total_delta / raw_sum
            accumulated = 0.0
            feat_items = list(feature_attributions.items())
            for i, (k, v) in enumerate(feat_items):
                if i == len(feat_items) - 1:
                    raw_deltas[k] = round(total_delta - accumulated, 3)
                else:
                    d = round(v * scale, 3)
                    raw_deltas[k] = d
                    accumulated += d
            weights = {k: abs(raw_deltas[k]) / max(1e-6, sum(abs(x) for x in raw_deltas.values())) for k in raw_deltas}
        else:
            weights = {k: 1.0 / len(feature_attributions) for k in feature_attributions}
            raw_deltas = {k: round(total_delta / len(feature_attributions), 3) for k in feature_attributions}
    else:
        methodology = "structural_baseline_cost_shares"
        weights = LOCALE_COMPONENT_WEIGHTS.get(region_code, LOCALE_COMPONENT_WEIGHTS["National"])
        raw_deltas = {}
        accumulated = 0.0
        keys = list(weights.keys())
        for i, comp_key in enumerate(keys):
            w = weights[comp_key]
            if i == len(keys) - 1:
                comp_delta = round(total_delta - accumulated, 3)
            else:
                comp_delta = round(total_delta * w, 3)
                accumulated += comp_delta
            raw_deltas[comp_key] = comp_delta

    components = {}
    key_drivers = []

    for comp_key, comp_delta in raw_deltas.items():
        w = weights.get(comp_key, 0.0)
        comp_name = COMPONENT_NAMES.get(comp_key, comp_key.replace('_', ' ').title())
        comp_pct = round(w * 100.0, 1)
        
        if comp_delta > 0:
            direction = "UP"
        elif comp_delta < 0:
            direction = "DOWN"
        else:
            direction = "FLAT"

        desc_dict = COMPONENT_DESCRIPTIONS.get(comp_key, {
            "up": f"{comp_name} exerting upward price pressure",
            "down": f"{comp_name} exerting downward price pressure",
            "flat": f"{comp_name} remaining steady and neutral"
        })
        desc_template = desc_dict.get(direction.lower(), f"{comp_name} effect")
            
        components[comp_key] = {
            "name": comp_name,
            "category": comp_key,
            "delta_dollars": comp_delta,
            "share_pct": comp_pct,
            "direction": direction,
            "description": desc_template
        }
        
        key_drivers.append({
            "category": comp_name,
            "description": desc_template,
            "impact_dollars": comp_delta,
            "impact_pct": round((comp_delta / base_price) * 100.0, 2) if base_price > 0 else 0.0,
            "share_pct": comp_pct,
            "direction": direction
        })

    # Sort key drivers by absolute dollar impact descending
    key_drivers.sort(key=lambda x: abs(x["impact_dollars"]), reverse=True)

    # Generate concise natural language summary
    top_pos = [d for d in key_drivers if d["impact_dollars"] > 0][:2]
    top_neg = [d for d in key_drivers if d["impact_dollars"] < 0][:2]

    if total_delta > 0:
        drivers_text = ", ".join([f"{d['category']} (+${d['impact_dollars']:.3f}/gal)" for d in top_pos])
        summary_text = f"{region_code.replace('_', ' ')} forecast +${total_delta:.3f}/gal (+{total_pct:.2f}%): Driven primarily by {drivers_text}."
    elif total_delta < 0:
        drivers_text = ", ".join([f"{d['category']} (${d['impact_dollars']:.3f}/gal)" for d in top_neg])
        summary_text = f"{region_code.replace('_', ' ')} forecast ${total_delta:.3f}/gal ({total_pct:.2f}%): Driven primarily by {drivers_text}."
    else:
        summary_text = f"{region_code.replace('_', ' ')} forecast stable ($0.000/gal): Balanced supply/demand indicators."

    return {
        "region_code": region_code,
        "methodology": methodology,
        "base_price": base_price,
        "predicted_price": predicted_price,
        "total_delta_dollars": total_delta,
        "total_delta_percent": total_pct,
        "components": components,
        "key_drivers": key_drivers,
        "summary_text": summary_text
    }




from sklearn.base import BaseEstimator, RegressorMixin, TransformerMixin
from sklearn.ensemble import StackingRegressor
from sklearn.linear_model import ElasticNet
from sklearn.model_selection import TimeSeriesSplit
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import Pipeline, make_pipeline

# Extended L2 regularization grid so high-dimensional multi-feed feature matrices (~100+ features)
# do not saturate during purged chronological CV (Issues #396, #732, #778, #848).
RIDGE_CV_ALPHAS: List[float] = [
    0.1, 1.0, 10.0, 50.0, 100.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0, 25000.0, 50000.0,
    100000.0, 250000.0, 500000.0, 1000000.0
]


class StandardizedFeatureClipper(BaseEstimator, TransformerMixin):
    """
    Stateless, point-in-time-safe standardized z-score Winsorizer (Issue #778).
    Applied immediately after StandardScaler inside linear pipelines to prevent sparse
    newly-populated event or vintage features from exploding to +/-5sigma+ during live
    inference and destabilizing Ridge forecasts.
    """

    def __init__(self, clip_value: float = 3.5):
        self.clip_value = clip_value

    def fit(self, X, y=None):
        arr = np.asarray(X)
        if arr.ndim == 2:
            self.n_features_in_ = arr.shape[1]
        self.is_fitted_ = True
        return self

    def transform(self, X):
        arr = np.asarray(X, dtype=float)
        arr = np.nan_to_num(arr, nan=0.0, posinf=self.clip_value, neginf=-self.clip_value)
        return np.clip(arr, -self.clip_value, self.clip_value)


# Anisotropic LLM Event-Vector & Non-Stationary Level Weighting + Non-Degradation Skill Gating (Issues #864, #900)
# Scaling standardized event_* features by w_e = 0.25 applies 1 / w_e^2 = 16x stronger
# L2 Tikhonov regularization to noisy unstructured text vectors relative to stationary market features.
# On return targets (r_{t+h}), scaling non-stationary secular price/macro/tariff level features by
# w_lvl = 0.10 applies 1 / w_lvl^2 = 100x stronger L2 shrinkage so multi-year level shifts or
# linear calendar tariff trends cannot inject spurious out-of-time return drift.
LLM_EVENT_VECTOR_WEIGHT: float = 0.25
RETURN_TARGET_LEVEL_FEATURE_WEIGHT: float = 0.10
NONSTATIONARY_RETURN_LEVEL_FEATURES: frozenset[str] = frozenset({
    "gasoline_rbob",
    "wti_crude",
    "gas_ma_7",
    "gas_ma_14",
    "gas_ma_30",
    "crack_spread",
    "crack_spread_321",
    "crack_spread_321_gal",
    "rbob_atr_14",
    "us_active_oil_rigs",
    "permian_rigs",
    "ferc_colonial_line1_tariff_per_bbl",
    "ferc_plantation_tariff_per_bbl",
    "ferc_explorer_tariff_per_bbl",
    "ferc_pipeline_tariff_index_5d",
    "treasury_yield_10y",
    "tips_10y_real_yield",
    "usda_e10_blendstock_offset",
})
LLM_GATING_MAX_MAE_DEGRADATION_RATIO: float = 0.02
LLM_GATING_WIN_RATE_FULL_PCT: float = 50.0
LLM_GATING_WIN_RATE_ZERO_PCT: float = 40.0
LLM_MICRO_DELTA_DEADBAND_DOLLARS: float = 0.0005


class PurgedFoldwiseRidgeCV(BaseEstimator, RegressorMixin):
    """
    Leak-free fold-wise standardized Purged RidgeCV estimator (Issue #900).

    Standard scikit-learn ``make_pipeline(StandardScaler(), RidgeCV(cv=purged_cv))`` fits
    ``StandardScaler`` once across the entire training window before splitting ``purged_cv``
    folds, leaking future inner-validation fold means/variances into earlier folds and
    under-penalizing non-stationary secular level drift. ``PurgedFoldwiseRidgeCV`` re-centers,
    re-scales, and Winsorizes each inner fold strictly on that fold's training indices
    ``tr_idx`` (preserving anisotropic column weights ``col_weights``) to select ``alpha_``
    via out-of-fold MAE, then fits the final ``Ridge(alpha=alpha_, fit_intercept=fit_intercept)``
    on the full pipeline-transformed training matrix ``X``.
    """

    def __init__(
        self,
        alphas: Tuple[float, ...] = tuple(RIDGE_CV_ALPHAS),
        cv: Optional[Any] = None,
        fit_intercept: bool = False,
        scoring: str = "neg_mean_absolute_error",
        clip_value: float = 3.5,
        col_weights: Optional[Tuple[float, ...]] = None,
    ):
        self.alphas = alphas
        self.cv = cv
        self.fit_intercept = fit_intercept
        self.scoring = scoring
        self.clip_value = clip_value
        self.col_weights = col_weights

    def fit(self, X, y):
        X_arr = np.asarray(X, dtype=float)
        y_arr = np.asarray(y, dtype=float).ravel()
        n_samples, n_features = X_arr.shape
        self.n_features_in_ = n_features

        alpha_list = [float(a) for a in self.alphas] if self.alphas else [1000.0]
        splits = list(self.cv.split(X_arr, y_arr)) if self.cv is not None else []

        if not splits:
            fallback_cv = RidgeCV(
                alphas=alpha_list,
                fit_intercept=self.fit_intercept,
            )
            fallback_cv.fit(X_arr, y_arr)
            self.alpha_ = float(fallback_cv.alpha_)
            self.coef_ = np.asarray(fallback_cv.coef_, dtype=float)
            self.intercept_ = float(np.asarray(fallback_cv.intercept_).ravel()[0]) if self.fit_intercept else 0.0
            return self

        if self.col_weights is not None and len(self.col_weights) == n_features:
            w_vec = np.asarray(self.col_weights, dtype=float)
        else:
            w_vec = np.ones(n_features, dtype=float)
        safe_w = np.where(np.abs(w_vec) > 1e-12, w_vec, 1.0)
        unweighted_X = X_arr / safe_w

        fold_cache: List[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
        clip_lim = float(self.clip_value)
        for tr_idx, va_idx in splits:
            if len(tr_idx) == 0 or len(va_idx) == 0:
                continue
            u_tr_raw = unweighted_X[tr_idx]
            u_va_raw = unweighted_X[va_idx]
            mu_tr = np.mean(u_tr_raw, axis=0)
            sd_tr = np.std(u_tr_raw, axis=0)
            sd_tr = np.where(sd_tr > 1e-12, sd_tr, 1.0)
            X_f_tr = np.clip((u_tr_raw - mu_tr) / sd_tr, -clip_lim, clip_lim) * w_vec
            X_f_va = np.clip((u_va_raw - mu_tr) / sd_tr, -clip_lim, clip_lim) * w_vec
            fold_cache.append((X_f_tr, y_arr[tr_idx], X_f_va, y_arr[va_idx]))

        sorted_alphas = sorted(set(alpha_list))
        err_vecs: Dict[float, np.ndarray] = {}
        best_alpha = sorted_alphas[0]
        best_err = float("inf")
        use_mse = self.scoring == "neg_mean_squared_error"
        for cand_alpha in sorted_alphas:
            errs: List[np.ndarray] = []
            for X_f_tr, y_f_tr, X_f_va, y_f_va in fold_cache:
                reg_f = Ridge(alpha=cand_alpha, fit_intercept=self.fit_intercept)
                reg_f.fit(X_f_tr, y_f_tr)
                pred_va = reg_f.predict(X_f_va)
                diff = y_f_va - pred_va
                errs.append((diff * diff) if use_mse else np.abs(diff))
            if not errs:
                continue
            all_err = np.concatenate(errs)
            err_vecs[cand_alpha] = all_err
            mean_err = float(np.mean(all_err))
            if mean_err < best_err - 1e-12:
                best_err = mean_err
                best_alpha = cand_alpha

        # For zero-intercept return regressions (centered on naive persistence), apply the paired
        # 1-SE parsimony rule across purged validation residuals so statistically indistinguishable
        # noise dips cannot pick under-regularized alphas that overfit transient regime drift,
        # while genuine predictive signals (> 1 paired SE improvement) retain low alpha.
        if not self.fit_intercept and best_alpha in err_vecs:
            best_vec = err_vecs[best_alpha]
            n_oof = len(best_vec)
            if n_oof > 1:
                for cand_alpha in reversed(sorted_alphas):
                    if cand_alpha <= best_alpha or cand_alpha not in err_vecs:
                        continue
                    diff_vec = err_vecs[cand_alpha] - best_vec
                    paired_se = float(np.std(diff_vec, ddof=1) / np.sqrt(n_oof))
                    if float(np.mean(diff_vec)) <= paired_se + 1e-12:
                        best_alpha = cand_alpha
                        break

        self.alpha_ = float(best_alpha)
        final_reg = Ridge(alpha=self.alpha_, fit_intercept=self.fit_intercept)
        final_reg.fit(X_arr, y_arr)
        self.coef_ = np.asarray(final_reg.coef_, dtype=float)
        self.intercept_ = (
            float(np.asarray(final_reg.intercept_).ravel()[0])
            if self.fit_intercept
            else 0.0
        )
        return self

    def predict(self, X):
        X_arr = np.asarray(X, dtype=float)
        return X_arr @ self.coef_ + self.intercept_


class EventVectorWeightScaler(BaseEstimator, TransformerMixin):
    """
    Stateless, point-in-time-safe anisotropic feature weight scaler for unstructured LLM
    event vectors (Issue #864).

    Applied immediately after StandardizedFeatureClipper inside hybrid Ridge pipelines.
    Scaling standardized ``event_*`` columns by ``event_weight`` (default 0.25) is
    mathematically equivalent to applying a ``1 / event_weight**2`` (16x) stronger L2
    penalty to noisy LLM text embeddings relative to quantitative market features,
    preventing sparse or drifted headline scores from degrading out-of-sample MAE.
    """

    def __init__(
        self,
        event_indices: Tuple[int, ...] = (),
        event_weight: float = LLM_EVENT_VECTOR_WEIGHT,
    ):
        self.event_indices = event_indices
        self.event_weight = event_weight

    def fit(self, X, y=None):
        arr = np.asarray(X)
        if arr.ndim == 2:
            self.n_features_in_ = arr.shape[1]
        self.is_fitted_ = True
        return self

    def transform(self, X):
        arr = np.array(X, dtype=float, copy=True)
        if arr.ndim == 2 and self.event_indices:
            weight = float(np.clip(float(self.event_weight), 0.0, 1.0))
            valid_idx = [int(idx) for idx in self.event_indices if 0 <= int(idx) < arr.shape[1]]
            if valid_idx:
                arr[:, valid_idx] *= weight
        return arr


def _has_active_live_event_signal(X_live_hybrid: Optional[pd.DataFrame]) -> Optional[bool]:
    """
    Checks whether a live hybrid inference frame contains any non-zero ``event_*`` feature signal.
    Returns ``None`` when no ``event_*`` columns exist in the frame, ``True`` when at least one
    event feature has ``|value| > 1e-6``, and ``False`` when all live event features are zero.
    """
    if X_live_hybrid is None or not hasattr(X_live_hybrid, "columns") or len(X_live_hybrid) == 0:
        return None
    event_cols = [c for c in X_live_hybrid.columns if str(c).startswith("event_")]
    if not event_cols:
        return None
    vals = X_live_hybrid[event_cols].apply(pd.to_numeric, errors="coerce").fillna(0.0).to_numpy(dtype=float)
    return bool(np.any(np.abs(vals) > 1e-6))

def build_stacking_ensemble_pipeline(cv: Optional[Any] = None):
    """
    Builds a Stacking Ensemble Regressor combining Ridge, ElasticNet, RandomForest, and XGBoost base estimators (Issue #170, #354).
    Uses PurgedGroupTimeSeriesSplit(n_splits=5, label_horizon_steps=5, embargo_steps=5) by default to eliminate lookahead leakage in stacking cross-validation.
    """
    estimators = [
        ('ridge', make_pipeline(StandardScaler(), Ridge(alpha=10.0))),
        ('elasticnet', make_pipeline(StandardScaler(), ElasticNet(alpha=0.1, l1_ratio=0.5, random_state=42))),
        ('rf', RandomForestRegressor(n_estimators=50, max_depth=5, random_state=42))
    ]
    if HAS_XGBOOST:
        estimators.append(('xgb', XGBRegressor(n_estimators=50, max_depth=3, learning_rate=0.03, random_state=42)))
        
    final_estimator = RidgeCV()
    splitter = cv if cv is not None else PurgedGroupTimeSeriesSplit(n_splits=5, label_horizon_steps=5, embargo_steps=5)
    return StackingRegressor(estimators=estimators, final_estimator=final_estimator, cv=splitter)


def compute_quantile_uncertainty_bands(y_pred: np.ndarray, residual_std: float = 0.05) -> dict:
    """
    Computes P10 (downside risk), P50 (median forecast), and P90 (upside risk) quantile prediction bands (Issue #170).
    Uses 1.2815 * sigma for 80% coverage interval [P10, P90].
    """
    z_80 = 1.2815
    p50 = np.array(y_pred)
    p10 = p50 - z_80 * residual_std
    p90 = p50 + z_80 * residual_std
    return {
        "p10": np.round(p10, 4),
        "p50": np.round(p50, 4),
        "p90": np.round(p90, 4)
    }


def enforce_forecast_plausibility_gate(
    hybrid_pred_price: float,
    quant_pred_price: float,
    base_price: float,
    horizon_days: int = 5,
    residual_std: Optional[float] = None
) -> Tuple[float, bool, str]:
    """
    Enforces post-inference plausibility bounds between hybrid LLM forecast and quantitative baseline (Issue #428, #467).
    Applies a single convex projection onto the intersection of the maximum plausible return interval
    and the quantitative baseline divergence interval.
    """
    if base_price <= 0:
        return float(hybrid_pred_price), False, "INVALID_BASE"
    
    # 1. Maximum plausible return over h business days: 
    # Scaled from +/- 8% (1d) to +/- 20% (5d), with absolute cap at +/- 25%
    max_return_bound = min(0.25, max(0.08, 0.05 + 0.03 * horizon_days))
    low_ret = base_price * (1.0 - max_return_bound)
    high_ret = base_price * (1.0 + max_return_bound)
    
    # 2. Maximum allowable absolute divergence from physical quantitative baseline
    if quant_pred_price > 0:
        sigma = residual_std if residual_std and residual_std > 0 else 0.05
        horizon_scale = np.sqrt(max(1, horizon_days) / 5.0)
        horizon_floor = 0.20 * horizon_scale
        max_divergence_dollars = max(horizon_floor, 2.5 * sigma * horizon_scale)
        low_quant = quant_pred_price - max_divergence_dollars
        high_quant = quant_pred_price + max_divergence_dollars
    else:
        low_quant = low_ret
        high_quant = high_ret

    # Convex interval intersection
    low_bound = max(low_ret, low_quant)
    high_bound = min(high_ret, high_quant)

    # In rare cases where quant baseline is far outside return bounds, prioritize return bounds
    if low_bound > high_bound:
        low_bound = low_ret
        high_bound = high_ret

    clamped_price = float(np.clip(hybrid_pred_price, low_bound, high_bound))
    gated = abs(clamped_price - hybrid_pred_price) > 1e-4
    reasons = []

    if hybrid_pred_price < low_bound or hybrid_pred_price > high_bound:
        raw_return = (hybrid_pred_price - base_price) / base_price
        reasons.append(f"CONVEX_BOUND_CLAMP (raw=${hybrid_pred_price:.4f}, ret={raw_return:+.1%}, bounds=[${low_bound:.4f}, ${high_bound:.4f}])")
            
    reason_str = "; ".join(reasons) if reasons else "PLAUSIBLE"
    if gated:
        logger.warning(f"⚠️ Forecast Plausibility Gate Triggered (h={horizon_days}d): {reason_str}. Clamped price: ${hybrid_pred_price:.4f} -> ${clamped_price:.4f}")
        
    return round(float(clamped_price), 4), gated, reason_str


def _is_valid_nonneg_mae(val: Optional[float]) -> bool:
    """Returns True when val is a finite, non-negative numeric MAE (explicitly accepting 0.0)."""
    if val is None or isinstance(val, bool):
        return False
    try:
        f_val = float(val)
    except (TypeError, ValueError):
        return False
    return bool(np.isfinite(f_val) and f_val >= 0.0)


def apply_validation_performance_gating(
    raw_hybrid_price: float,
    raw_quant_price: float,
    base_price: float,
    hybrid_val_mae: Optional[float],
    quant_val_mae: Optional[float],
    persistence_val_mae: Optional[float],
    hybrid_val_win_rate_pct: Optional[float] = None,
) -> Tuple[float, Dict[str, Any]]:
    """
    Point-in-time validation-gated shrinkage preventing degraded hybrid/event models from
    amplifying out-of-sample error over pure quantitative or persistence baselines (Issues #732, #789, #864, #900).

    Uses ONLY chronological out-of-time validation metrics (zero future leakage):
    1. Hybrid-vs-Quant Skill Shrinkage: If hybrid validation MAE exceeds quant validation MAE
       (including exact 0.0 quant MAE when hybrid error > 1e-12) or active-delta validation win rate
       falls below 50%, linearly shrinks the event augmentation delta (hybrid - quant) toward 0
       (reaching 0 at >=2% MAE degradation or <=40% active win rate), and snaps sub-mill jitter
       (<= $0.0005/gal) cleanly to pure quant. Missing (`None`) or invalid MAEs are safely ignored.
    2. Persistence Degradation Guardrail: If effective model validation MAE exceeds naive persistence
       MAE (including exact 0.0 persistence MAE when effective error > 1e-12), blends BOTH the forecast
       and the matched pure-quant comparison baseline conservatively toward base_price (floor model
       weight = 0.25) so persistence shrinkage never contaminates the recorded LLM augmentation delta
       (predicted - quant_baseline).
    """
    hyb_p = float(raw_hybrid_price)
    q_p = float(raw_quant_price)
    b_p = float(base_price)

    has_h = _is_valid_nonneg_mae(hybrid_val_mae)
    has_q = _is_valid_nonneg_mae(quant_val_mae)
    has_p = _is_valid_nonneg_mae(persistence_val_mae)

    mae_event_weight = 1.0
    if has_h and has_q:
        h_mae = float(hybrid_val_mae)
        q_mae = float(quant_val_mae)
        if q_mae == 0.0:
            if h_mae > 1e-12:
                mae_event_weight = 0.0
        elif h_mae > q_mae:
            deg_ratio = (h_mae - q_mae) / q_mae
            mae_event_weight = float(max(0.0, 1.0 - (deg_ratio / LLM_GATING_MAX_MAE_DEGRADATION_RATIO)))

    win_event_weight = 1.0
    if hybrid_val_win_rate_pct is not None and float(hybrid_val_win_rate_pct) < LLM_GATING_WIN_RATE_FULL_PCT:
        win_span = max(1e-6, LLM_GATING_WIN_RATE_FULL_PCT - LLM_GATING_WIN_RATE_ZERO_PCT)
        win_event_weight = float(
            max(0.0, (float(hybrid_val_win_rate_pct) - LLM_GATING_WIN_RATE_ZERO_PCT) / win_span)
        )

    event_weight = min(mae_event_weight, win_event_weight)
    event_delta = event_weight * (hyb_p - q_p)
    if abs(event_delta) <= LLM_MICRO_DELTA_DEADBAND_DOLLARS:
        event_delta = 0.0
    blended_price = q_p + event_delta

    eff_val_mae: Optional[float] = None
    if has_h and has_q:
        eff_val_mae = min(float(hybrid_val_mae), float(quant_val_mae)) if event_weight < 1.0 else float(hybrid_val_mae)
    elif has_h:
        eff_val_mae = float(hybrid_val_mae)
    elif has_q and event_weight == 0.0:
        eff_val_mae = float(quant_val_mae)

    model_weight = 1.0
    if has_p and eff_val_mae is not None:
        p_mae = float(persistence_val_mae)
        if p_mae == 0.0:
            if eff_val_mae > 1e-12:
                model_weight = 0.25
        elif eff_val_mae > p_mae:
            pers_deg = (eff_val_mae - p_mae) / p_mae
            model_weight = float(max(0.25, 1.0 - min(0.75, pers_deg * 3.0)))

    final_price = b_p + model_weight * (blended_price - b_p)
    gated_quant_price = b_p + model_weight * (q_p - b_p)
    validation_gated = (event_weight < 1.0) or (model_weight < 1.0)

    return round(float(final_price), 4), {
        "validation_gated": validation_gated,
        "validation_event_weight": round(event_weight, 4),
        "validation_model_weight": round(model_weight, 4),
        "gated_quant_price": round(float(gated_quant_price), 4),
    }


def compute_causal_stage1_gated_wholesale_predictions(
    raw_hybrid_preds: Union[pd.Series, np.ndarray, List[float]],
    raw_quant_preds: Union[pd.Series, np.ndarray, List[float]],
    current_wholesale_prices: Union[pd.Series, np.ndarray, List[float]],
    horizon_days: int,
    actual_wholesale_targets: Optional[Union[pd.Series, np.ndarray, List[float]]] = None,
    min_matured_samples: int = 5,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Applies Stage-1 wholesale validation gating strictly causally across chronological
    historical test origins `i = 0 .. N-1` (Issue #900).

    For each origin `i` at horizon `h = max(1, int(horizon_days))`:
    - Only earlier origins `j <= i - h` have matured wholesale labels (`j + h <= i`).
    - When fewer than `min_matured_samples` finite matured pairs exist in `0 .. i - h`,
      no historical shrinkage is applied (`event_weight = 1.0`, `model_weight = 1.0`).
    - Otherwise, computes hybrid MAE, quant MAE, persistence MAE, and tie-free active
      hybrid-vs-quant win rate strictly on `0 .. i - h`, then invokes
      `apply_validation_performance_gating()` to shrink origin `i`'s wholesale predictions.

    Zero future leakage: changing any wholesale outcome or prediction at index `k > i`
    cannot alter origin `i`'s gated wholesale predictions or weights.

    Returns:
        (gated_hybrid_prices, gated_quant_prices, event_weights, model_weights)
    """
    hyb_arr = np.asarray(raw_hybrid_preds, dtype=float)
    q_arr = np.asarray(raw_quant_preds, dtype=float)
    whl_arr = np.asarray(current_wholesale_prices, dtype=float)
    n = len(whl_arr)
    h = max(1, int(horizon_days))

    if actual_wholesale_targets is not None and len(actual_wholesale_targets) == n:
        y_true_arr = np.asarray(actual_wholesale_targets, dtype=float)
    else:
        y_true_arr = np.full(n, np.nan, dtype=float)
        if h < n:
            y_true_arr[:-h] = whl_arr[h:]

    gated_hyb = np.array(hyb_arr, dtype=float, copy=True)
    gated_q = np.array(q_arr, dtype=float, copy=True)
    event_weights = np.ones(n, dtype=float)
    model_weights = np.ones(n, dtype=float)

    sum_h_err = 0.0
    sum_q_err = 0.0
    sum_p_err = 0.0
    matured_cnt = 0
    active_cnt = 0
    active_win_cnt = 0

    for i in range(n):
        j = i - h
        if j >= 0:
            yt = y_true_arr[j]
            yh = hyb_arr[j]
            yq = q_arr[j]
            yb = whl_arr[j]
            if np.isfinite(yt) and np.isfinite(yh) and np.isfinite(yq) and np.isfinite(yb):
                eh = abs(yt - yh)
                eq = abs(yt - yq)
                ep = abs(yt - yb)
                sum_h_err += eh
                sum_q_err += eq
                sum_p_err += ep
                matured_cnt += 1
                if abs(yh - yq) > 1e-6:
                    active_cnt += 1
                    if eh < eq:
                        active_win_cnt += 1

        if (
            matured_cnt >= min_matured_samples
            and np.isfinite(hyb_arr[i])
            and np.isfinite(q_arr[i])
            and np.isfinite(whl_arr[i])
        ):
            h_mae = sum_h_err / matured_cnt
            q_mae = sum_q_err / matured_cnt
            p_mae = sum_p_err / matured_cnt
            win_rate = (active_win_cnt / active_cnt) * 100.0 if active_cnt >= 5 else None
            g_hyb, g_meta = apply_validation_performance_gating(
                raw_hybrid_price=float(hyb_arr[i]),
                raw_quant_price=float(q_arr[i]),
                base_price=float(whl_arr[i]),
                hybrid_val_mae=h_mae,
                quant_val_mae=q_mae,
                persistence_val_mae=p_mae,
                hybrid_val_win_rate_pct=win_rate,
            )
            gated_hyb[i] = float(g_hyb)
            gated_q[i] = float(g_meta["gated_quant_price"])
            event_weights[i] = float(g_meta["validation_event_weight"])
            model_weights[i] = float(g_meta["validation_model_weight"])

    return gated_hyb, gated_q, event_weights, model_weights


# Floating-point tolerance for strict percentage uplift boundary checks (`< threshold`),
# preventing exact IEEE-754 ratios such as ((0.0200 - 0.0204) / 0.0200) * 100.0 == -2.0000000000000053
# from spuriously triggering `< -2.0` degradation thresholds (Issue #900).
_UPLIFT_BOUNDARY_EPS = 1e-9


def _get_scoreboard_mae(scoreboard: Dict[str, Any], exact_key: str, display_key: str) -> Any:
    """
    Returns unrounded exact scoreboard MAE (`*_exact`) when present and valid, falling back
    to the 4-decimal display key for backwards compatibility so 4-decimal rounding never masks
    true degradation threshold crossings (e.g. -2.05% rounded to -2.00%, Issue #900).
    """
    exact_val = scoreboard.get(exact_key)
    if _is_valid_nonneg_mae(exact_val):
        return exact_val
    return scoreboard.get(display_key)


def apply_regional_ecm_validation_gating(
    ecm_hybrid_price: float,
    ecm_quant_price: float,
    prop_hybrid_price: float,
    prop_quant_price: float,
    base_price: float,
    ecm_val_mae: Optional[float] = None,
    prop_val_mae: Optional[float] = None,
    persistence_val_mae: Optional[float] = None,
    ecm_is_cointegrated: bool = True,
    ecm_recent_val_mae: Optional[float] = None,
    prop_recent_val_mae: Optional[float] = None,
    persistence_recent_val_mae: Optional[float] = None,
    ecm_short_recent_val_mae: Optional[float] = None,
    prop_short_recent_val_mae: Optional[float] = None,
    persistence_short_recent_val_mae: Optional[float] = None,
    live_scoreboard: Optional[Dict[str, Any]] = None,
    min_live_evaluations: int = 10,
    ecm_validation_available: bool = True,
    forward_tax_delta: float = 0.0,
) -> Tuple[float, float, Dict[str, Any]]:
    """
    Point-in-time out-of-sample & closed-loop validation gate for Stage-2 Regional
    Asymmetric ECM pass-through forecasts (Issues #862, #900).

    Prevents proxy-trained/unvalidated ECMs, non-cointegrated ECM fits, stale long-run
    rack-margin equilibrium snap-back (e.g., during winter-blend / Edgeworth margin
    compression or expansion regimes), or actively degraded live regional ECMs from
    overriding well-calibrated wholesale RBOB pass-through and degrading regional MAE/hit rate:

    Stage 1 — ECM vs. Pass-Through & Persistence Skill Shrinkage:
        - If OOS validation is unavailable (`ecm_validation_available=False`, e.g., proxy/static/
          synthetic/missing-provenance series rejected or train-only validation impossible) or
          Engle-Granger cointegration fails (`ecm_is_cointegrated=False`), sets `ecm_weight = 0.0`
          (cleanly reverting to 1:1 additive wholesale pass-through).
        - Evaluates full, trailing 30d, and ultra-recent 10d chronological OOS retail MAEs
          strictly from a train-split-only ECM against `min(prop_val_mae, persistence_val_mae)`.
          If `ecm_val_mae` exceeds the tighter of pass-through and naive persistence (including
          zero-error `0.0` reference benchmarks), linearly shrinks `ecm_weight` toward 0.0
          (reaching 0.0 at >=5% MAE degradation, or immediately when reference MAE is 0.0 and
          ECM error > 1e-12).
        - When `live_scoreboard` has >= `min_live_evaluations` matured prospective rows showing
          negative uplift vs naive persistence (< -2% -> 0 at <= -10%, including zero-error `0.0`
          live persistence when live MAE > 1e-12), suppresses `ecm_weight` smoothly toward 0.0
          (and when already MAE-degraded `< -2%`, collapsed directional hit rate < 35% -> 0 at <= 20%
          accelerates suppression, mirroring `apply_live_skill_guardrail`), while leaving MAE-winning
          regions untouched even if step-function directional hit rates are noisy.
        - Applies identical `ecm_weight` symmetrically to hybrid and quant forecasts so
          recorded LLM augmentation deltas remain uncontaminated.

    Stage 2 — Regional Retail Persistence Guardrail:
        - Computes effective Stage-1 OOS retail MAE across full, 30d, and 10d windows and,
          if it exceeds naive retail persistence MAE (including `0.0` persistence error when
          effective MAE > 1e-12), symmetrically blends both hybrid and quant forecasts toward
          `base_price` (floor model weight = 0.15).
    """
    ecm_h = float(ecm_hybrid_price)
    ecm_q = float(ecm_quant_price)
    prop_h = float(prop_hybrid_price)
    prop_q = float(prop_quant_price)
    b_p = float(base_price)

    ecm_weight = 1.0 if (ecm_validation_available and ecm_is_cointegrated) else 0.0
    live_ecm_suppressed = False
    if ecm_weight > 0.0 and live_scoreboard:
        n_live = int(live_scoreboard.get("total_evaluations", 0) or 0)
        if n_live >= min_live_evaluations:
            raw_live_mae = _get_scoreboard_mae(live_scoreboard, "mae_dollars_exact", "mae_dollars")
            raw_live_naive = _get_scoreboard_mae(
                live_scoreboard, "naive_persistence_mae_exact", "naive_persistence_mae"
            )
            if _is_valid_nonneg_mae(raw_live_naive) and _is_valid_nonneg_mae(raw_live_mae):
                live_mae = float(raw_live_mae)
                live_naive = float(raw_live_naive)
                if live_naive > 0.0:
                    live_uplift_pct = ((live_naive - live_mae) / live_naive) * 100.0
                elif live_mae > 1e-12:
                    live_uplift_pct = -100.0
                else:
                    live_uplift_pct = 0.0
            else:
                raw_up = live_scoreboard.get("model_uplift_mae_pct")
                live_uplift_pct = float(raw_up) if (raw_up is not None and np.isfinite(float(raw_up))) else 0.0
            if live_uplift_pct < (-2.0 - _UPLIFT_BOUNDARY_EPS):
                live_w = float(max(0.0, 1.0 - ((-2.0 - live_uplift_pct) / 8.0)))
                if live_w < ecm_weight:
                    live_ecm_suppressed = True
                ecm_weight = min(ecm_weight, live_w)
                raw_hit = live_scoreboard.get("directional_hit_rate_pct")
                if raw_hit is not None and np.isfinite(float(raw_hit)) and float(raw_hit) < 35.0:
                    hit_w = float(max(0.0, (float(raw_hit) - 20.0) / 15.0))
                    if hit_w < ecm_weight:
                        live_ecm_suppressed = True
                    ecm_weight = min(ecm_weight, hit_w)

    eval_windows = (
        (ecm_val_mae, prop_val_mae, persistence_val_mae),
        (ecm_recent_val_mae, prop_recent_val_mae, persistence_recent_val_mae),
        (ecm_short_recent_val_mae, prop_short_recent_val_mae, persistence_short_recent_val_mae),
    )

    if ecm_weight > 0.0:
        for e_mae, p_mae, pers_mae in eval_windows:
            if not _is_valid_nonneg_mae(e_mae):
                continue
            e_val = float(e_mae)
            ref_candidates = [
                float(val) for val in (p_mae, pers_mae) if _is_valid_nonneg_mae(val)
            ]
            if not ref_candidates:
                continue
            ref_mae = min(ref_candidates)
            if ref_mae == 0.0:
                pair_w = 0.0 if e_val > 1e-12 else 1.0
                ecm_weight = min(ecm_weight, pair_w)
            elif e_val > ref_mae:
                deg_ratio = (e_val - ref_mae) / ref_mae
                pair_w = float(max(0.0, 1.0 - (deg_ratio / 0.05)))
                ecm_weight = min(ecm_weight, pair_w)

    stage1_hybrid = prop_h + ecm_weight * (ecm_h - prop_h)
    stage1_quant = prop_q + ecm_weight * (ecm_q - prop_q)

    model_weight = 1.0
    for e_mae, p_mae, pers_mae in eval_windows:
        if not _is_valid_nonneg_mae(pers_mae):
            continue
        pers_val = float(pers_mae)
        has_e = _is_valid_nonneg_mae(e_mae)
        has_p = _is_valid_nonneg_mae(p_mae)
        if has_e and has_p:
            eff_mae = (ecm_weight * float(e_mae)) + ((1.0 - ecm_weight) * float(p_mae))
        elif has_p and ecm_weight == 0.0:
            eff_mae = float(p_mae)
        elif has_e:
            eff_mae = float(e_mae)
        else:
            continue
        if pers_val == 0.0:
            if eff_mae > 1e-12:
                model_weight = min(model_weight, 0.15)
        elif eff_mae > pers_val:
            pers_deg = (eff_mae - pers_val) / pers_val
            w_pers = float(max(0.15, 1.0 - min(0.85, pers_deg * 3.0)))
            model_weight = min(model_weight, w_pers)

    tax_adj = (
        float(forward_tax_delta)
        if (forward_tax_delta is not None and np.isfinite(float(forward_tax_delta)))
        else 0.0
    )
    persistence_anchor = b_p + tax_adj
    final_hybrid = persistence_anchor + model_weight * (stage1_hybrid - persistence_anchor)
    final_quant = persistence_anchor + model_weight * (stage1_quant - persistence_anchor)
    gated = (ecm_weight < 1.0) or (model_weight < 1.0)

    return round(float(final_hybrid), 4), round(float(final_quant), 4), {
        "ecm_validation_gated": gated,
        "ecm_weight": round(float(ecm_weight), 4),
        "retail_model_weight": round(float(model_weight), 4),
        "ecm_is_cointegrated": bool(ecm_is_cointegrated),
        "ecm_validation_available": bool(ecm_validation_available),
        "live_ecm_suppressed": bool(live_ecm_suppressed),
    }


def apply_live_skill_guardrail(
    raw_hybrid_price: float,
    raw_quant_price: float,
    current_base_price: float,
    live_scoreboard: Optional[Dict[str, Any]] = None,
    min_evaluations: int = 10,
    persistence_uplift_threshold_pct: float = -2.0,
    guardrail_alpha: float = 0.5,
    adaptive_persistence_alpha: bool = False,
    forward_tax_delta: float = 0.0,
) -> Tuple[float, Dict[str, Any]]:
    """
    Closed-loop two-stage live skill guardrail using strictly matured prospective evaluations (Issues #778, #789, #864, #900).

    Stage 1 — Live LLM-vs-Quant Skill Shrinkage:
        When live prospective history (n >= min_evaluations) shows LLM augmentation is degrading pure
        quantitative accuracy (live_hybrid_mae > live_quant_mae or active-delta LLM win rate < 50%,
        preferring tie-free `llm_active_win_rate_pct` when `llm_active_evaluations >= min_evaluations`
        so zero-delta ties cannot mask harmful LLM shocks), smoothly shrinks the LLM augmentation delta
        (raw_hybrid_price - raw_quant_price) toward 0.0 (reaching pure quant at >=2% MAE degradation or
        <=40% win rate) and snaps sub-mill jitter (<= $0.0005/gal) to pure quant. This restores the
        accurate quantitative signal before any persistence blending.

    Stage 2 — Live Persistence Degradation Guardrail:
        Evaluates the effective live MAE (using min(live_hybrid_mae, live_quant_mae) when Stage 1
        shrank LLM delta, else live_hybrid_mae) against live naive persistence MAE. Only if the
        effective model still underperforms naive persistence below persistence_uplift_threshold_pct
        does it blend the Stage-1 forecast (and symmetrically the matched `gated_quant_price` baseline
        returned in metadata) conservatively toward current_base_price. When `adaptive_persistence_alpha=True`,
        scales effective persistence shrinkage smoothly from `guardrail_alpha` up to `0.90` under severe
        live MAE degradation (-2% -> -25%+) or collapsed directional hit rates (< 30% -> <= 10%).
    """
    hyb_p = float(raw_hybrid_price)
    q_p = float(raw_quant_price)
    b_p = float(current_base_price)

    meta: Dict[str, Any] = {
        "live_guardrail_active": False,
        "live_event_weight": 1.0,
        "persistence_blended": False,
        "effective_uplift_pct": 0.0,
        "effective_guardrail_alpha": 0.0,
        "gated_quant_price": round(q_p, 4),
    }
    if not live_scoreboard:
        return round(hyb_p, 4), meta

    n_eval = int(live_scoreboard.get("total_evaluations", 0) or 0)
    if n_eval < min_evaluations:
        return round(hyb_p, 4), meta

    raw_quant_compared = live_scoreboard.get("quant_compared_evaluations")
    quant_comparison_available = True
    quant_compared_int: Optional[int] = None
    if raw_quant_compared is not None:
        try:
            quant_compared_int = int(raw_quant_compared)
            quant_comparison_available = quant_compared_int >= min_evaluations
        except (TypeError, ValueError):
            quant_comparison_available = False

    raw_hyb_mae = _get_scoreboard_mae(live_scoreboard, "mae_dollars_exact", "mae_dollars")
    raw_q_hyb_mae = _get_scoreboard_mae(
        live_scoreboard, "quant_compared_hybrid_mae_exact", "quant_compared_hybrid_mae"
    )
    raw_quant_mae = _get_scoreboard_mae(live_scoreboard, "quant_baseline_mae_exact", "quant_baseline_mae")
    raw_naive_mae = _get_scoreboard_mae(
        live_scoreboard, "naive_persistence_mae_exact", "naive_persistence_mae"
    )
    has_hyb_mae = _is_valid_nonneg_mae(raw_hyb_mae)
    has_q_hyb_mae = _is_valid_nonneg_mae(raw_q_hyb_mae)
    has_quant_mae = quant_comparison_available and _is_valid_nonneg_mae(raw_quant_mae)
    has_naive_mae = _is_valid_nonneg_mae(raw_naive_mae)

    if not quant_comparison_available:
        live_win_rate = None
    else:
        active_evals = int(live_scoreboard.get("llm_active_evaluations", 0) or 0)
        raw_active_win_rate = live_scoreboard.get("llm_active_win_rate_pct")
        if raw_active_win_rate is not None and active_evals >= min_evaluations:
            live_win_rate = float(raw_active_win_rate)
        else:
            raw_win_rate = live_scoreboard.get("llm_vs_quant_win_rate_pct")
            live_win_rate = float(raw_win_rate) if raw_win_rate is not None else None

    # Stage 1: Shrink harmful LLM augmentation delta toward pure quant baseline (Issues #778, #789, #864, #900)
    # Use the aligned paired-cohort hybrid MAE (`quant_compared_hybrid_mae*`) when available so partial
    # quant coverage never compares full-cohort hybrid MAE against a smaller quant subset.
    stage1_hyb_mae = raw_q_hyb_mae if has_q_hyb_mae else raw_hyb_mae
    has_stage1_hyb_mae = has_q_hyb_mae or has_hyb_mae
    mae_weight = 1.0
    if has_stage1_hyb_mae and has_quant_mae:
        live_hyb_mae = float(stage1_hyb_mae)
        live_quant_mae = float(raw_quant_mae)
        if live_quant_mae == 0.0:
            if live_hyb_mae > 1e-12:
                mae_weight = 0.0
        elif live_hyb_mae > live_quant_mae:
            deg_ratio = (live_hyb_mae - live_quant_mae) / live_quant_mae
            mae_weight = float(max(0.0, 1.0 - (deg_ratio / LLM_GATING_MAX_MAE_DEGRADATION_RATIO)))

    win_weight = 1.0
    if live_win_rate is not None and live_win_rate < LLM_GATING_WIN_RATE_FULL_PCT:
        win_span = max(1e-6, LLM_GATING_WIN_RATE_FULL_PCT - LLM_GATING_WIN_RATE_ZERO_PCT)
        win_weight = float(max(0.0, (live_win_rate - LLM_GATING_WIN_RATE_ZERO_PCT) / win_span))

    live_event_weight = min(mae_weight, win_weight)
    stage1_delta = live_event_weight * (hyb_p - q_p)
    if abs(stage1_delta) <= LLM_MICRO_DELTA_DEADBAND_DOLLARS:
        stage1_delta = 0.0
    stage1_price = q_p + stage1_delta

    # Stage 2: Check effective live uplift vs naive persistence (including exact 0.0 persistence MAE)
    eff_live_mae: Optional[float] = None
    if has_hyb_mae and has_quant_mae and live_event_weight < 1.0:
        if (
            quant_compared_int is not None
            and 0 < quant_compared_int < n_eval
            and has_q_hyb_mae
        ):
            paired_hyb = float(raw_q_hyb_mae)
            paired_q = float(raw_quant_mae)
            if paired_hyb > paired_q:
                adj = (paired_hyb - paired_q) * (quant_compared_int / float(n_eval))
                eff_live_mae = max(0.0, float(raw_hyb_mae) - adj)
            else:
                eff_live_mae = float(raw_hyb_mae)
        else:
            eff_live_mae = min(float(raw_hyb_mae), float(raw_quant_mae))
    elif has_hyb_mae:
        eff_live_mae = float(raw_hyb_mae)
    elif has_quant_mae and live_event_weight == 0.0:
        eff_live_mae = float(raw_quant_mae)

    if has_naive_mae and eff_live_mae is not None:
        live_naive_mae = float(raw_naive_mae)
        if live_naive_mae > 0.0:
            eff_uplift_pct = ((live_naive_mae - eff_live_mae) / live_naive_mae) * 100.0
        elif eff_live_mae > 1e-12:
            eff_uplift_pct = -100.0
        else:
            eff_uplift_pct = 0.0
    else:
        raw_up = live_scoreboard.get("model_uplift_mae_pct")
        eff_uplift_pct = float(raw_up) if (raw_up is not None and np.isfinite(float(raw_up))) else 0.0

    persistence_blended = eff_uplift_pct < (persistence_uplift_threshold_pct - _UPLIFT_BOUNDARY_EPS)
    eff_guardrail_alpha = 0.0
    if persistence_blended:
        eff_guardrail_alpha = float(guardrail_alpha)
        if adaptive_persistence_alpha:
            sev_uplift = min(
                1.0,
                max(0.0, (persistence_uplift_threshold_pct - eff_uplift_pct) / 23.0),
            )
            eff_guardrail_alpha = float(
                min(0.90, max(eff_guardrail_alpha, eff_guardrail_alpha + 0.40 * sev_uplift))
            )
            raw_dir_hit = live_scoreboard.get("directional_hit_rate_pct")
            if raw_dir_hit is not None and float(raw_dir_hit) < 30.0:
                sev_hit = min(1.0, max(0.0, (30.0 - float(raw_dir_hit)) / 20.0))
                eff_guardrail_alpha = float(
                    min(0.90, max(eff_guardrail_alpha, float(guardrail_alpha) + 0.40 * sev_hit))
                )
        tax_adj = (
            float(forward_tax_delta)
            if (forward_tax_delta is not None and np.isfinite(float(forward_tax_delta)))
            else 0.0
        )
        persistence_anchor = b_p + tax_adj
        final_price = apply_gated_persistence_blending(
            raw_pred_price=stage1_price,
            current_base_price=persistence_anchor,
            lambda_vol=1.0,
            guardrail_active=True,
            guardrail_alpha=eff_guardrail_alpha,
        )
        gated_quant_price = apply_gated_persistence_blending(
            raw_pred_price=q_p,
            current_base_price=persistence_anchor,
            lambda_vol=1.0,
            guardrail_active=True,
            guardrail_alpha=eff_guardrail_alpha,
        )
    else:
        final_price = round(float(stage1_price), 4)
        gated_quant_price = round(float(q_p), 4)

    meta = {
        "live_guardrail_active": (live_event_weight < 1.0) or persistence_blended,
        "live_event_weight": round(live_event_weight, 4),
        "persistence_blended": persistence_blended,
        "effective_uplift_pct": round(eff_uplift_pct, 2),
        "effective_guardrail_alpha": round(eff_guardrail_alpha, 4),
        "gated_quant_price": gated_quant_price,
    }
    return final_price, meta


def fit_prospective_model(
    X_train: pd.DataFrame,
    y_train: pd.Series,
    X_test: Optional[pd.DataFrame] = None,
    y_test: Optional[pd.Series] = None,
    model_type: str = "ridge",
    base_model: Optional[Any] = None,
    alpha: float = 10.0,
    fit_intercept: bool = True
) -> Any:
    """
    Fits the prospective forecasting model on 100% of historical data
    (combining train and validation/test splits) prior to generating live forward projections (Issue #559 Phase 4 / A-1, Issue #575 N-3).
    Ensures live predictions use the most recent information without data staleness, cloning the evaluated pipeline architecture.
    """
    if X_test is not None and y_test is not None and not X_test.empty and not y_test.empty:
        X_tr = pd.DataFrame(X_train.values, columns=X_train.columns)
        X_te = pd.DataFrame(X_test.values, columns=X_test.columns)
        X_full = pd.concat([X_tr, X_te], axis=0, ignore_index=True)
        y_full = pd.concat([pd.Series(y_train.values), pd.Series(y_test.values)], axis=0, ignore_index=True)
    else:
        X_full = X_train
        y_full = y_train

    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.base import clone

    if base_model is not None:
        try:
            model = clone(base_model)
        except Exception as e:
            logger.warning(f"Could not clone base_model ({e}), falling back to pipeline creation for {model_type}")
            model = None
    else:
        model = None

    if model is None:
        if model_type == "stacking":
            model = build_stacking_ensemble_pipeline()
        elif model_type == "xgboost" and HAS_XGBOOST:
            model = XGBRegressor(n_estimators=100, max_depth=3, learning_rate=0.03, random_state=42)
        elif model_type == "rf":
            model = RandomForestRegressor(n_estimators=100, max_depth=5, random_state=42)
        else:
            model = make_pipeline(
                StandardScaler(),
                StandardizedFeatureClipper(clip_value=3.5),
                Ridge(alpha=alpha, fit_intercept=fit_intercept)
            )

    model.fit(X_full, y_full)
    return model


def train_and_compare_models(split_data: dict, model_type: str = "ridge", log_wandb: bool = False, wandb_run: Any = None) -> dict:

    """
    Trains Baseline Quantitative Model and Hybrid LLM-Augmented Model.
    Performs ablation comparison on the out-of-time test set.
    Supports return-based target formulation with price level reconstruction (Issues #396, #397).
    """
    X_train_quant = split_data['X_train_quant']
    X_train_hybrid = split_data['X_train_hybrid']
    y_train = split_data['y_train']
    
    X_test_quant = split_data['X_test_quant']
    X_test_hybrid = split_data['X_test_hybrid']
    y_test = split_data['y_test']
    
    test_df = split_data['test_df']
    y_current = test_df['gasoline_rbob'] if 'gasoline_rbob' in test_df.columns else pd.Series(1.0, index=test_df.index)
    forecast_horizon = split_data.get('forecast_horizon', 5)

    predict_returns = split_data.get('predict_returns', None)
    if predict_returns is None:
        is_return_target = ('y_train_return' in split_data and split_data['y_train'] is split_data['y_train_return']) or (float(np.nanmax(np.abs(y_train))) < 1.0)
    else:
        is_return_target = bool(predict_returns)
    
    logger.info(f"Training forecasting models using algorithm: {model_type} (is_return_target={is_return_target})...")
    
    if model_type == "stacking":
        model_quant = build_stacking_ensemble_pipeline()
        model_hybrid = build_stacking_ensemble_pipeline()
    elif model_type == "timesfm":
        if TimesFMForecaster is not None:
            model_quant = TimesFMForecaster(horizon_len=len(y_test))
            model_hybrid = TimesFMForecaster(horizon_len=len(y_test))
            model_quant.load_model()
            model_hybrid.load_model()
        else:
            model_quant = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
            model_hybrid = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    elif model_type == "xgboost" and HAS_XGBOOST:
        model_quant = XGBRegressor(n_estimators=100, max_depth=3, learning_rate=0.03, random_state=42)
        model_hybrid = XGBRegressor(n_estimators=100, max_depth=3, learning_rate=0.03, random_state=42)
    elif model_type == "rf":
        model_quant = RandomForestRegressor(n_estimators=100, max_depth=5, random_state=42)
        model_hybrid = RandomForestRegressor(n_estimators=100, max_depth=5, random_state=42)
    else:
        # Standardized Ridge Pipeline with Z-Score Winsorization, Anisotropic LLM Event-Vector
        # Regularization, MAE-Aligned Purged CV Tuning, and Persistence-Centered Zero-Drift
        # Return Shrinkage (Issues #396, #397, #778, #848, #864).
        # For return targets, fit_intercept=False centers the L2 prior at exact naive persistence
        # (E[r_{t+h}] = 0) so large alpha prevents stale training-window drift from degrading OOS MAE.
        ridge_fit_intercept = not is_return_target
        quant_cols = (
            list(X_train_quant.columns)
            if hasattr(X_train_quant, "columns")
            else list(split_data.get("quant_feature_names", []))
        )
        hybrid_cols = (
            list(X_train_hybrid.columns)
            if hasattr(X_train_hybrid, "columns")
            else list(split_data.get("hybrid_feature_names", []))
        )
        quant_level_indices = (
            tuple(
                idx
                for idx, col in enumerate(quant_cols)
                if str(col) in NONSTATIONARY_RETURN_LEVEL_FEATURES
            )
            if is_return_target
            else ()
        )
        hybrid_level_indices = (
            tuple(
                idx
                for idx, col in enumerate(hybrid_cols)
                if str(col) in NONSTATIONARY_RETURN_LEVEL_FEATURES
            )
            if is_return_target
            else ()
        )
        event_feature_indices = tuple(
            idx for idx, col in enumerate(hybrid_cols) if str(col).startswith("event_")
        )
        quant_col_weights = tuple(
            RETURN_TARGET_LEVEL_FEATURE_WEIGHT if idx in quant_level_indices else 1.0
            for idx in range(len(quant_cols))
        )
        hybrid_col_weights = tuple(
            (
                RETURN_TARGET_LEVEL_FEATURE_WEIGHT
                if idx in hybrid_level_indices
                else (LLM_EVENT_VECTOR_WEIGHT if idx in event_feature_indices else 1.0)
            )
            for idx in range(len(hybrid_cols))
        )
        n_cv_splits = min(5, max(2, len(X_train_quant) // max(1, forecast_horizon * 3)))
        if n_cv_splits >= 2 and len(X_train_quant) >= (forecast_horizon * 6):
            purged_cv = PurgedGroupTimeSeriesSplit(
                n_splits=n_cv_splits,
                label_horizon_steps=forecast_horizon,
                embargo_steps=forecast_horizon,
                chronological_only=True
            )
            quant_steps: List[Tuple[str, Any]] = [
                ("standardscaler", StandardScaler()),
                ("standardizedfeatureclipper", StandardizedFeatureClipper(clip_value=3.5)),
            ]
            if quant_level_indices:
                quant_steps.append(
                    (
                        "levelweightscaler",
                        EventVectorWeightScaler(
                            event_indices=quant_level_indices,
                            event_weight=RETURN_TARGET_LEVEL_FEATURE_WEIGHT,
                        ),
                    )
                )
            quant_steps.append(
                (
                    "ridgecv",
                    PurgedFoldwiseRidgeCV(
                        alphas=tuple(RIDGE_CV_ALPHAS),
                        cv=purged_cv,
                        fit_intercept=ridge_fit_intercept,
                        scoring="neg_mean_absolute_error",
                        clip_value=3.5,
                        col_weights=quant_col_weights if quant_col_weights else None,
                    ),
                )
            )
            model_quant = Pipeline(quant_steps)

            hybrid_steps: List[Tuple[str, Any]] = [
                ("standardscaler", StandardScaler()),
                ("standardizedfeatureclipper", StandardizedFeatureClipper(clip_value=3.5)),
            ]
            if hybrid_level_indices:
                hybrid_steps.append(
                    (
                        "levelweightscaler",
                        EventVectorWeightScaler(
                            event_indices=hybrid_level_indices,
                            event_weight=RETURN_TARGET_LEVEL_FEATURE_WEIGHT,
                        ),
                    )
                )
            hybrid_steps.append(
                (
                    "eventvectorweightscaler",
                    EventVectorWeightScaler(
                        event_indices=event_feature_indices,
                        event_weight=LLM_EVENT_VECTOR_WEIGHT,
                    ),
                )
            )
            hybrid_steps.append(
                (
                    "ridgecv",
                    PurgedFoldwiseRidgeCV(
                        alphas=tuple(RIDGE_CV_ALPHAS),
                        cv=purged_cv,
                        fit_intercept=ridge_fit_intercept,
                        scoring="neg_mean_absolute_error",
                        clip_value=3.5,
                        col_weights=hybrid_col_weights if hybrid_col_weights else None,
                    ),
                )
            )
            model_hybrid = Pipeline(hybrid_steps)
        else:
            quant_fallback_steps: List[Tuple[str, Any]] = [
                ("standardscaler", StandardScaler()),
                ("standardizedfeatureclipper", StandardizedFeatureClipper(clip_value=3.5)),
            ]
            if quant_level_indices:
                quant_fallback_steps.append(
                    (
                        "levelweightscaler",
                        EventVectorWeightScaler(
                            event_indices=quant_level_indices,
                            event_weight=RETURN_TARGET_LEVEL_FEATURE_WEIGHT,
                        ),
                    )
                )
            quant_fallback_steps.append(("ridge", Ridge(alpha=1000.0, fit_intercept=ridge_fit_intercept)))
            model_quant = Pipeline(quant_fallback_steps)

            hybrid_fallback_steps: List[Tuple[str, Any]] = [
                ("standardscaler", StandardScaler()),
                ("standardizedfeatureclipper", StandardizedFeatureClipper(clip_value=3.5)),
            ]
            if hybrid_level_indices:
                hybrid_fallback_steps.append(
                    (
                        "levelweightscaler",
                        EventVectorWeightScaler(
                            event_indices=hybrid_level_indices,
                            event_weight=RETURN_TARGET_LEVEL_FEATURE_WEIGHT,
                        ),
                    )
                )
            hybrid_fallback_steps.append(
                (
                    "eventvectorweightscaler",
                    EventVectorWeightScaler(
                        event_indices=event_feature_indices,
                        event_weight=LLM_EVENT_VECTOR_WEIGHT,
                    ),
                )
            )
            hybrid_fallback_steps.append(("ridge", Ridge(alpha=1000.0, fit_intercept=ridge_fit_intercept)))
            model_hybrid = Pipeline(hybrid_fallback_steps)
        
    # 1. Fit Baseline Model (Quantitative Features Only)
    model_quant.fit(X_train_quant, y_train)
    raw_pred_quant = model_quant.predict(X_test_quant)
    
    # 2. Fit Hybrid Model (Quantitative + LLM Unstructured Event Features)
    model_hybrid.fit(X_train_hybrid, y_train)
    raw_pred_hybrid = model_hybrid.predict(X_test_hybrid)

    # 3. Fit Prospective Models on 100% History for Live Forecasts (Issue #559 Phase 4 / A-1, Issue #575 N-3)
    prospective_model_quant = fit_prospective_model(
        X_train=X_train_quant,
        y_train=y_train,
        X_test=X_test_quant,
        y_test=y_test,
        model_type=model_type,
        base_model=model_quant,
        alpha=1000.0 if model_type == "ridge" else 10.0,
        fit_intercept=(not is_return_target) if model_type == "ridge" else True
    )
    prospective_model_hybrid = fit_prospective_model(
        X_train=X_train_hybrid,
        y_train=y_train,
        X_test=X_test_hybrid,
        y_test=y_test,
        model_type=model_type,
        base_model=model_hybrid,
        alpha=1000.0 if model_type == "ridge" else 10.0,
        fit_intercept=(not is_return_target) if model_type == "ridge" else True
    )
    
    # Reconstruct price levels if trained on percentage returns (Issue #397)
    y_curr_arr = np.array(y_current)
    if is_return_target:
        pred_quant = y_curr_arr * (1.0 + np.array(raw_pred_quant))
        pred_hybrid = y_curr_arr * (1.0 + np.array(raw_pred_hybrid))
        y_test_eval = np.array(split_data.get('y_test_price', y_curr_arr * (1.0 + np.array(y_test))))
        pred_quant_ret = np.array(raw_pred_quant)
        pred_hybrid_ret = np.array(raw_pred_hybrid)
        y_test_ret = np.array(split_data.get('y_test_return', y_test))
    else:
        pred_quant = np.array(raw_pred_quant)
        pred_hybrid = np.array(raw_pred_hybrid)
        y_test_eval = np.array(y_test)
        pred_quant_ret = (pred_quant - y_curr_arr) / y_curr_arr
        pred_hybrid_ret = (pred_hybrid - y_curr_arr) / y_curr_arr
        y_test_ret = (y_test_eval - y_curr_arr) / y_curr_arr

    metrics_quant = evaluate_predictions(pd.Series(y_test_eval), pred_quant, y_current)
    metrics_hybrid = evaluate_predictions(pd.Series(y_test_eval), pred_hybrid, y_current)
    metrics_quant_return = evaluate_predictions(pd.Series(y_test_ret), pred_quant_ret)
    metrics_hybrid_return = evaluate_predictions(pd.Series(y_test_ret), pred_hybrid_ret)
    
    # 3. Calculate Improvement Metrics
    mae_imp = ((metrics_quant['MAE'] - metrics_hybrid['MAE']) / metrics_quant['MAE']) * 100.0 if metrics_quant['MAE'] > 0 else 0.0
    rmse_imp = ((metrics_quant['RMSE'] - metrics_hybrid['RMSE']) / metrics_quant['RMSE']) * 100.0 if metrics_quant['RMSE'] > 0 else 0.0

    # 4. Compute Benchmark Baseline Comparisons (Issue #43)
    ma_5d = test_df['gas_ma_7'] if 'gas_ma_7' in test_df.columns else None
    baselines = evaluate_baseline_comparisons(pd.Series(y_test_eval), y_current, ma_5d)
    metrics_persistence = baselines['metrics_persistence']
    metrics_moving_avg = baselines['metrics_moving_avg']
    
    pers_mae = metrics_persistence['MAE']
    hyb_mae = metrics_hybrid['MAE']
    model_uplift_over_persistence_pct = round(((pers_mae - hyb_mae) / pers_mae) * 100.0, 2) if pers_mae > 0 else 0.0
    
    # 5. Compute Quantile Uncertainty Bands (Issue #170)
    quantiles = compute_quantile_uncertainty_bands(pred_hybrid, residual_std=metrics_hybrid.get('RMSE', 0.05))

    # 6. Compute QuantStats Risk & Performance Metrics (Issue #120)
    hybrid_returns = (pred_hybrid - y_curr_arr) / y_curr_arr
    risk_metrics = compute_quantstats_risk_metrics(hybrid_returns)

    # 7. Compute SHAP Feature Attributions (Issue #114)
    shap_attributions = compute_shap_feature_attributions(model_hybrid, X_test_hybrid, split_data['hybrid_feature_names'])

    # Feature Importance for Hybrid Model
    feature_importance = {}
    if hasattr(model_hybrid, 'named_steps'):
        estimator = model_hybrid.named_steps.get('ridgecv', model_hybrid.named_steps.get('ridge', model_hybrid))
    else:
        estimator = model_hybrid
    
    if hasattr(estimator, 'feature_importances_'):
        importances = estimator.feature_importances_
        feature_names = split_data['hybrid_feature_names']
        feature_importance = dict(sorted(zip(feature_names, importances), key=lambda x: x[1], reverse=True))
    elif hasattr(estimator, 'coef_'):
        coefs = np.abs(estimator.coef_)
        feature_names = split_data['hybrid_feature_names']
        feature_importance = dict(sorted(zip(feature_names, coefs), key=lambda x: x[1], reverse=True))

    # 8. Optional Weights & Biases Logging (Issue #80)
    wandb_run_url = None
    if log_wandb or wandb_run or (is_wandb_enabled() and os.environ.get("WANDB_AUTO_LOG") == "1"):
        try:
            active_run = wandb_run or init_wandb_run(job_type="train", name=f"train-{model_type}")
            if active_run:
                log_model_training_run(
                    model_name=f"baseline_quant_{model_type}",
                    hyperparameters={"model_type": model_type, "stage": "quant_baseline"},
                    metrics=metrics_quant,
                    run=active_run
                )
                log_model_training_run(
                    model_name=f"hybrid_llm_{model_type}",
                    hyperparameters={"model_type": model_type, "stage": "hybrid_llm"},
                    metrics={**metrics_hybrid, "mae_improvement_pct": mae_imp, "rmse_improvement_pct": rmse_imp, **risk_metrics},
                    feature_importances=feature_importance,
                    run=active_run
                )
                wandb_run_url = getattr(active_run, "url", None)
                if not wandb_run:
                    finish_wandb_run(active_run)
        except Exception as e:
            logger.debug(f"Notice logging to W&B: {e}")

    # Live inference evaluation using prospective models fit on 100% historical data (Issue #559 Phase 4 / A-1)
    X_live_hybrid = split_data.get('X_live_hybrid', X_test_hybrid.iloc[-1:] if len(X_test_hybrid) > 0 else pd.DataFrame())
    X_live_quant = split_data.get('X_live_quant', X_test_quant.iloc[-1:] if len(X_test_quant) > 0 else pd.DataFrame())
    live_base = float(split_data.get('live_current_price', y_current.iloc[-1] if len(y_current) > 0 else 1.0))
    live_origin_date = split_data.get('live_feature_origin_date', str(test_df['date'].iloc[-1]) if 'date' in test_df.columns and len(test_df) > 0 else None)

    if len(X_live_hybrid) > 0:
        raw_live_pred = float(prospective_model_hybrid.predict(X_live_hybrid)[0])
    else:
        raw_live_pred = float(pred_hybrid[-1]) if len(pred_hybrid) > 0 else 0.0

    if len(X_live_quant) > 0:
        raw_live_pred_quant = float(prospective_model_quant.predict(X_live_quant)[0])
    else:
        raw_live_pred_quant = float(pred_quant[-1]) if len(pred_quant) > 0 else 0.0

    if is_return_target:
        bounded_live_pred = float(np.clip(raw_live_pred, -0.25, 0.25))
        bounded_live_pred_quant = float(np.clip(raw_live_pred_quant, -0.25, 0.25))
        raw_hybrid_price = float(live_base * (1.0 + bounded_live_pred))
        raw_quant_price = float(live_base * (1.0 + bounded_live_pred_quant))
    else:
        raw_hybrid_price = raw_live_pred
        raw_quant_price = raw_live_pred_quant

    # Zero-Event Collinearity Isolation (Issue #864): when all live event_* features are zero,
    # any hybrid-vs-quant divergence is purely quant-weight collinearity drift rather than LLM signal.
    if _has_active_live_event_signal(X_live_hybrid) is False:
        raw_hybrid_price = raw_quant_price

    # Validation-Gated Skill & Persistence Shrinkage (Issues #732, #789, strictly PIT-safe OOS metrics)
    _val_active_mask = np.abs(pred_hybrid - pred_quant) > 1e-6
    _val_active_n = int(_val_active_mask.sum())
    if _val_active_n >= 5:
        _val_h_err = np.abs(y_test_eval[_val_active_mask] - pred_hybrid[_val_active_mask])
        _val_q_err = np.abs(y_test_eval[_val_active_mask] - pred_quant[_val_active_mask])
        hybrid_val_active_win_rate: Optional[float] = float(
            ((_val_h_err < _val_q_err).sum() / _val_active_n) * 100.0
        )
    else:
        hybrid_val_active_win_rate = None

    val_gated_hybrid_price, val_gate_meta = apply_validation_performance_gating(
        raw_hybrid_price=raw_hybrid_price,
        raw_quant_price=raw_quant_price,
        base_price=live_base,
        hybrid_val_mae=metrics_hybrid.get('MAE'),
        quant_val_mae=metrics_quant.get('MAE'),
        persistence_val_mae=metrics_persistence.get('MAE'),
        hybrid_val_win_rate_pct=hybrid_val_active_win_rate,
    )
    val_gated_quant_price = float(val_gate_meta.get('gated_quant_price', raw_quant_price))

    # Plausibility Gating (Issue #428)
    h_eval = int(split_data.get('forecast_horizon', 5))
    r_std = metrics_hybrid.get('RMSE', 0.05)
    live_pred_price, is_gated, gate_reason = enforce_forecast_plausibility_gate(
        hybrid_pred_price=val_gated_hybrid_price,
        quant_pred_price=val_gated_quant_price,
        base_price=live_base,
        horizon_days=h_eval,
        residual_std=r_std
    )
    live_pred_quant_price = val_gated_quant_price
    live_pred_return = (live_pred_price - live_base) / live_base if live_base > 0 else 0.0
    live_pred_quant_return = (live_pred_quant_price - live_base) / live_base if live_base > 0 else 0.0

    return {
        "model_quant": model_quant,
        "model_hybrid": model_hybrid,
        "prospective_model_quant": prospective_model_quant,
        "prospective_model_hybrid": prospective_model_hybrid,
        "metrics_quant": metrics_quant,
        "metrics_hybrid": metrics_hybrid,
        "metrics_quant_return": metrics_quant_return,
        "metrics_hybrid_return": metrics_hybrid_return,
        "metrics_persistence": metrics_persistence,
        "metrics_moving_avg": metrics_moving_avg,
        "mae_improvement_pct": round(mae_imp, 2),
        "rmse_improvement_pct": round(rmse_imp, 2),
        "model_uplift_over_persistence_pct": model_uplift_over_persistence_pct,
        "risk_metrics": risk_metrics,
        "feature_importance": feature_importance,
        "shap_feature_attributions": shap_attributions,
        "predictions_quant": pred_quant,
        "predictions_hybrid": pred_hybrid,
        "predictions_quant_return": pred_quant_ret,
        "predictions_hybrid_return": pred_hybrid_ret,
        "predictions_p10": quantiles["p10"],
        "predictions_p50": quantiles["p50"],
        "predictions_p90": quantiles["p90"],
        "predictions_persistence": baselines['predictions_persistence'],
        "y_test": np.array(y_test_eval),
        "y_test_return": np.array(y_test_ret),
        "test_dates": test_df['date'].values,
        "current_prices": np.array(y_current),
        "is_return_target": is_return_target,
        "wandb_run_url": wandb_run_url,
        "live_pred_price": live_pred_price,
        "live_pred_quant_price": live_pred_quant_price,
        "live_base_price": live_base,
        "live_pred_return": live_pred_return,
        "live_pred_quant_return": live_pred_quant_return,
        "live_feature_origin_date": str(live_origin_date) if live_origin_date is not None else None,
        "forecast_origin_date": str(live_origin_date) if live_origin_date is not None else None,
        "feature_cutoff_date": str(live_origin_date) if live_origin_date is not None else None,
        "plausibility_gated": is_gated,
        "plausibility_reason": gate_reason,
        "validation_gated": val_gate_meta["validation_gated"],
        "validation_event_weight": val_gate_meta["validation_event_weight"],
        "validation_model_weight": val_gate_meta["validation_model_weight"],
        "validation_hybrid_active_win_rate_pct": (
            round(hybrid_val_active_win_rate, 2) if hybrid_val_active_win_rate is not None else None
        ),
        "forecast_target_date": _compute_forecast_target_date(
            live_origin_date, int(split_data.get('forecast_horizon', 5))
        ),
        "is_roll_straddling": _check_roll_straddling(
            live_origin_date,
            _compute_forecast_target_date(live_origin_date, int(split_data.get('forecast_horizon', 5)))
        )[0],
    }


def train_multi_horizon_models(
    market_df: pd.DataFrame,
    events_df: Optional[pd.DataFrame] = None,
    horizons: Optional[list[int]] = None,
    decay_half_life_days: float = 5.0,
    train_ratio: float = 0.8,
    region: str = "Tulsa_OK",
    model_type: str = "ridge",
    log_wandb: bool = False
) -> dict[int, dict]:
    """
    Trains and compares discrete step-ahead forecasting models across multi-day horizons
    (default: h in [1, 2, 3, 4, 5]) (Issue #314, #433).
    Preserves contemporary unlabelled inference features (t=0) across all forecast horizons (Issue #353).
    Enforces post-inference plausibility gating (Issue #428).
    
    Returns a dictionary mapping horizon integer h -> ablation results dictionary:
    {
        1: results_1d,
        2: results_2d,
        3: results_3d,
        4: results_4d,
        5: results_5d
    }
    """
    if horizons is None:
        horizons = [1, 2, 3, 4, 5]

    try:
        from src.feature_engineering import create_feature_matrix, prepare_chronological_splits
    except ImportError:
        from feature_engineering import create_feature_matrix, prepare_chronological_splits

    multi_results = {}
    base_full_matrix = None
    base_attrs = {}

    for h in horizons:
        if base_full_matrix is None:
            feature_df = create_feature_matrix(
                market_df, 
                events_df, 
                forecast_horizon=h, 
                decay_half_life_days=decay_half_life_days,
                region=region
            )
            if hasattr(feature_df, 'attrs') and 'full_feature_matrix' in feature_df.attrs:
                base_full_matrix = feature_df.attrs['full_feature_matrix'].copy()
                base_attrs = feature_df.attrs.copy()
        elif base_full_matrix is not None:
            # Efficiently reuse the pre-engineered exogenous feature matrix (Issue #591)
            full_df = base_full_matrix.copy()
            full_df[f'target_price_{h}d'] = full_df['gasoline_rbob'].shift(-h)
            full_df[f'target_return_{h}d'] = (full_df[f'target_price_{h}d'] - full_df['gasoline_rbob']) / full_df['gasoline_rbob']
            feature_df = full_df.dropna(subset=[f'target_price_{h}d']).reset_index(drop=True)
            feature_df.attrs = base_attrs.copy()
            feature_df.attrs['forecast_horizon'] = h
            feature_df.attrs['unlabelled_inference_frame'] = full_df.iloc[-h:].copy().reset_index(drop=True)
            feature_df.attrs['latest_inference_row'] = full_df.iloc[-1:].copy().reset_index(drop=True)
            feature_df.attrs['full_feature_matrix'] = full_df.copy()
        else:
            feature_df = create_feature_matrix(
                market_df, 
                events_df, 
                forecast_horizon=h, 
                decay_half_life_days=decay_half_life_days,
                region=region
            )

        splits = prepare_chronological_splits(
            feature_df, 
            train_ratio=train_ratio, 
            forecast_horizon=h
        )
        res = train_and_compare_models(splits, model_type=model_type, log_wandb=log_wandb)
        res['splits'] = splits
        res['forecast_horizon'] = h
        
        # Ensure latest live base, hybrid, and pure quantitative forecast prices use t=0 features and prospective models (A-1)
        last_row_hybrid = splits.get('X_live_hybrid', splits['X_test_hybrid'].iloc[-1:])
        last_row_quant = splits.get('X_live_quant', splits['X_test_quant'].iloc[-1:])
        live_base = float(splits.get('live_current_price', splits['test_df']['gasoline_rbob'].iloc[-1]))
        live_origin_date = splits.get('live_feature_origin_date', str(splits['test_df']['date'].iloc[-1]) if 'date' in splits['test_df'].columns else None)

        p_hybrid = res.get('prospective_model_hybrid', res['model_hybrid'])
        p_quant = res.get('prospective_model_quant', res['model_quant'])
        raw_live_pred = float(p_hybrid.predict(last_row_hybrid)[0])
        raw_live_pred_quant = float(p_quant.predict(last_row_quant)[0])
        
        if res.get('is_return_target', False) or splits.get('predict_returns', False):
            bounded_live_pred = float(np.clip(raw_live_pred, -0.25, 0.25))
            bounded_live_pred_quant = float(np.clip(raw_live_pred_quant, -0.25, 0.25))
            raw_hybrid_price = float(live_base * (1.0 + bounded_live_pred))
            raw_quant_price = float(live_base * (1.0 + bounded_live_pred_quant))
        else:
            raw_hybrid_price = raw_live_pred
            raw_quant_price = raw_live_pred_quant

        # Zero-Event Collinearity Isolation (Issue #864): zero live event vectors -> zero LLM delta
        if _has_active_live_event_signal(last_row_hybrid) is False:
            raw_hybrid_price = raw_quant_price

        # Validation-Gated Skill & Persistence Shrinkage (Issues #732, #789, strictly PIT-safe OOS metrics)
        val_gated_hybrid_price, val_gate_meta = apply_validation_performance_gating(
            raw_hybrid_price=raw_hybrid_price,
            raw_quant_price=raw_quant_price,
            base_price=live_base,
            hybrid_val_mae=res.get('metrics_hybrid', {}).get('MAE'),
            quant_val_mae=res.get('metrics_quant', {}).get('MAE'),
            persistence_val_mae=res.get('metrics_persistence', {}).get('MAE'),
            hybrid_val_win_rate_pct=res.get('validation_hybrid_active_win_rate_pct'),
        )
        val_gated_quant_price = float(val_gate_meta.get('gated_quant_price', raw_quant_price))

        # Plausibility Gating (Issue #428)
        r_std = res.get('metrics_hybrid', {}).get('RMSE', 0.05)
        gated_price, is_gated, gate_reason = enforce_forecast_plausibility_gate(
            hybrid_pred_price=val_gated_hybrid_price,
            quant_pred_price=val_gated_quant_price,
            base_price=live_base,
            horizon_days=h,
            residual_std=r_std
        )
        
        res['live_pred_price'] = gated_price
        res['live_pred_quant_price'] = val_gated_quant_price
        res['live_base_price'] = live_base
        res['live_pred_return'] = (gated_price - live_base) / live_base if live_base > 0 else 0.0
        res['live_pred_quant_return'] = (val_gated_quant_price - live_base) / live_base if live_base > 0 else 0.0
        res['plausibility_gated'] = is_gated
        res['plausibility_reason'] = gate_reason
        res['validation_gated'] = val_gate_meta['validation_gated']
        res['validation_event_weight'] = val_gate_meta['validation_event_weight']
        res['validation_model_weight'] = val_gate_meta['validation_model_weight']
        
        res['live_feature_origin_date'] = str(live_origin_date) if live_origin_date is not None else None
        res['forecast_origin_date'] = str(live_origin_date) if live_origin_date is not None else None
        res['feature_cutoff_date'] = str(live_origin_date) if live_origin_date is not None else None
        if live_origin_date is not None:
            tgt_date = _compute_forecast_target_date(live_origin_date, h)
            res['forecast_target_date'] = tgt_date
            is_straddle, roll_expiry = _check_roll_straddling(live_origin_date, tgt_date)
            res['is_roll_straddling'] = is_straddle
            if is_straddle:
                res['contract_roll_expiry'] = roll_expiry
                logger.warning(
                    f"[MarketCalendar] Multi-horizon model h={h} from origin {live_origin_date} to {tgt_date} "
                    f"straddles NYMEX RBOB contract roll expiry on {roll_expiry}."
                )
        else:
            res['forecast_target_date'] = None
            res['is_roll_straddling'] = False

        # Calibrate wholesale predictive density cone (Issue #448, #611)
        if 'gasoline_rbob' in market_df.columns:
            try:
                from src.volatility_engine import WholesaleVolatilityEngine
                v_engine = WholesaleVolatilityEngine()
                v_engine.calibrate(market_df['gasoline_rbob'])
                v_term = v_engine.forecast_volatility_term_structure(live_base, max_horizon=h)
                res['volatility_density'] = v_term['horizons'].get(f'horizon_{h}d', {})
            except Exception as e:
                logger.debug(f"Wholesale volatility calculation skipped for h={h}: {e}")

        multi_results[h] = res

    return multi_results


def predict_with_cedar_residual_decomposition(
    model_quant, 
    X_features: pd.DataFrame, 
    residual_event_delta: float = 0.0
) -> np.ndarray:
    """
    Implements Alibaba CEDAR's Two-Stage Prediction Formula (Meng et al., arXiv:2608.25871v1):
    s_{t+1} = f_theta(s_{<=t}, a_{<=t+1}) + epsilon_t
    
    Parameters:
    - model_quant: Trained Stage I quantitative baseline model f_theta
    - X_features: Feature DataFrame for current timestep
    - residual_event_delta: Estimated residual shock perturbation epsilon_t ($/gal)
    
    Returns:
    - Final adjusted forecast array incorporating event residual decomposition.
    
    Reference: Meng et al. (2026), 'CEDAR: Controlled and Event-Driven Demand Forecasting via Residual Decomposition', arXiv:2608.25871v1
    """
    base_pred = model_quant.predict(X_features)
    final_pred = base_pred + residual_event_delta
    return final_pred


class PurgedGroupTimeSeriesSplit:
    """
    Purged Group Time Series Cross-Validation Splitter (Issue #117, #354, #396).
    Prevents lookahead data leakage in time series models with overlapping labels (e.g. 5-day step-ahead forecasts).
    Supports both Purged K-Fold Cross-Validation and strict Chronological Purged Walk-Forward Splitting.
    
    Ref: Marcos López de Prado (2018), 'Advances in Financial Machine Learning', Chapter 7.
    """
    def __init__(
        self, 
        n_splits: int = 5, 
        label_horizon_steps: int = 5, 
        embargo_steps: int = 5,
        chronological_only: bool = False
    ):
        self.n_splits = n_splits
        self.label_horizon_steps = label_horizon_steps
        self.embargo_steps = embargo_steps
        self.chronological_only = chronological_only

    def split(self, X, y=None, groups=None):
        n_samples = len(X)
        indices = np.arange(n_samples)
        
        # Divide indices into n_splits contiguous groups
        fold_bounds = np.linspace(0, n_samples, self.n_splits + 1, dtype=int)
        start_k = 1 if self.chronological_only else 0
        
        for k in range(start_k, self.n_splits):
            test_start = fold_bounds[k]
            test_end = fold_bounds[k + 1]
            test_indices = indices[test_start:test_end]
            
            if len(test_indices) == 0:
                continue
                
            test_eval_start = test_start
            test_eval_end = test_end + self.label_horizon_steps
            embargo_end = test_eval_end + self.embargo_steps
            
            train_mask = np.ones(n_samples, dtype=bool)
            train_mask[test_indices] = False
            
            for i in range(n_samples):
                if not train_mask[i]:
                    continue
                obs_start = i
                obs_end = i + self.label_horizon_steps
                
                # If chronological_only, training cannot use observations that occurred at or after test_eval_start
                if self.chronological_only and obs_start >= test_eval_start:
                    train_mask[i] = False
                    continue

                overlap = (obs_start <= test_eval_end) and (obs_end >= test_eval_start)
                in_embargo = (test_eval_end <= obs_start < embargo_end)
                
                if overlap or in_embargo:
                    train_mask[i] = False
                    
            train_indices = indices[train_mask]
            if len(train_indices) == 0:
                continue
            yield train_indices, test_indices

    def get_n_splits(self, X=None, y=None, groups=None):
        return self.n_splits - 1 if self.chronological_only else self.n_splits


class CombinatorialPurgedCV:
    """
    Combinatorial Purged Cross-Validation (CPCV) Splitter (Issue #117).
    Generates all C(N, k) combinations of test groups, purging overlapping training
    samples and applying post-test embargo windows for each combination.
    
    Ref: Marcos López de Prado (2018), 'Advances in Financial Machine Learning', Chapter 12.
    """
    def __init__(self, n_splits: int = 6, n_test_splits: int = 2, label_horizon_steps: int = 5, embargo_steps: int = 5):
        self.n_splits = n_splits
        self.n_test_splits = n_test_splits
        self.label_horizon_steps = label_horizon_steps
        self.embargo_steps = embargo_steps

    def split(self, X, y=None, groups=None):
        n_samples = len(X)
        indices = np.arange(n_samples)
        fold_bounds = np.linspace(0, n_samples, self.n_splits + 1, dtype=int)
        
        test_combinations = list(itertools.combinations(range(self.n_splits), self.n_test_splits))
        
        for comb in test_combinations:
            test_mask = np.zeros(n_samples, dtype=bool)
            test_eval_ranges = []
            
            for group_idx in comb:
                g_start = fold_bounds[group_idx]
                g_end = fold_bounds[group_idx + 1]
                test_mask[g_start:g_end] = True
                test_eval_ranges.append((g_start, g_end + self.label_horizon_steps, g_end + self.label_horizon_steps + self.embargo_steps))
                
            test_indices = indices[test_mask]
            train_mask = ~test_mask
            
            for i in range(n_samples):
                if not train_mask[i]:
                    continue
                obs_start = i
                obs_end = i + self.label_horizon_steps
                
                for (t_start, t_eval_end, embargo_end) in test_eval_ranges:
                    overlap = (obs_start <= t_eval_end) and (obs_end >= t_start)
                    in_embargo = (t_eval_end <= obs_start < embargo_end)
                    if overlap or in_embargo:
                        train_mask[i] = False
                        break
                        
            train_indices = indices[train_mask]
            yield train_indices, test_indices

    def get_n_splits(self, X=None, y=None, groups=None):
        return len(list(itertools.combinations(range(self.n_splits), self.n_test_splits)))


def evaluate_model_purged_cv(
    model,
    X: pd.DataFrame | np.ndarray,
    y: pd.Series | np.ndarray,
    cv_splitter=None,
    label_horizon_steps: int = 5,
    embargo_steps: int = 5
) -> dict:
    """
    Evaluates an estimator using Purged & Combinatorial Cross-Validation to eliminate temporal data leakage (Issue #117).
    
    Returns structured evaluation summary:
    - Mean & Std MAE, RMSE, MAPE, Directional Hit Rate %
    - Average purged sample count per fold
    - Detailed fold metrics list
    """
    if cv_splitter is None:
        cv_splitter = PurgedGroupTimeSeriesSplit(n_splits=5, label_horizon_steps=label_horizon_steps, embargo_steps=embargo_steps)
        
    X_arr = np.array(X)
    y_arr = np.array(y)
    n_samples = len(X_arr)
    
    fold_results = []
    purged_counts = []
    
    for fold_idx, (train_idx, test_idx) in enumerate(cv_splitter.split(X_arr, y_arr)):
        if len(train_idx) == 0 or len(test_idx) == 0:
            continue
            
        X_train, y_train = X_arr[train_idx], y_arr[train_idx]
        X_test, y_test = X_arr[test_idx], y_arr[test_idx]
        
        try:
            from sklearn.base import clone
            estimator = clone(model)
        except Exception:
            estimator = model
            
        estimator.fit(X_train, y_train)
        y_pred = estimator.predict(X_test)
        
        y_curr = y_train[-1] if len(y_train) > 0 else y_test[0]
        y_curr_series = pd.Series([y_curr] * len(y_test))
        
        metrics = evaluate_predictions(y_test, y_pred, y_curr_series)
        
        n_purged = n_samples - len(train_idx) - len(test_idx)
        purged_counts.append(n_purged)
        
        fold_results.append({
            "fold": fold_idx + 1,
            "train_size": len(train_idx),
            "test_size": len(test_idx),
            "purged_count": n_purged,
            "mae": metrics["MAE"],
            "rmse": metrics["RMSE"],
            "mape": metrics["MAPE (%)"],
            "directional_acc": metrics["Directional Accuracy (%)"]
        })
        
    if not fold_results:
        return {
            "status": "error",
            "message": "No valid folds generated",
            "folds_evaluated": 0
        }
        
    maes = [f["mae"] for f in fold_results]
    rmses = [f["rmse"] for f in fold_results]
    dir_accs = [f["directional_acc"] for f in fold_results if f["directional_acc"] != "N/A"]
    
    return {
        "status": "success",
        "splitter_type": cv_splitter.__class__.__name__,
        "n_splits": len(fold_results),
        "total_samples": n_samples,
        "mean_purged_samples": round(float(np.mean(purged_counts)), 1),
        "purged_pct": round(float(np.mean(purged_counts)) / max(1, n_samples) * 100.0, 2),
        "mean_mae": round(float(np.mean(maes)), 4),
        "std_mae": round(float(np.std(maes)), 4),
        "mean_rmse": round(float(np.mean(rmses)), 4),
        "std_rmse": round(float(np.std(rmses)), 4),
        "mean_directional_accuracy_pct": round(float(np.mean(dir_accs)), 2) if dir_accs else "N/A",
        "fold_details": fold_results
    }


def evaluate_timesfm_zero_shot_benchmarks(split_data: dict) -> dict:
    """
    Evaluates Google TimesFM Zero-Shot Foundation Model against standard baseline estimators
    (Persistence, Moving Average, Ridge, XGBoost, Stacking Ensemble) across test set (Issues #185 & #112).
    
    Returns structured benchmark dictionary with error metrics and comparative rankings.
    """
    X_train_quant = split_data['X_train_quant']
    X_test_quant = split_data['X_test_quant']
    y_train = split_data['y_train']
    y_test = split_data['y_test']
    test_df = split_data['test_df']
    y_current = test_df['gasoline_rbob']
    
    benchmarks = {}
    
    # 1. Naive Persistence Baseline
    pred_persistence = np.array(y_current)
    benchmarks["persistence"] = evaluate_predictions(y_test, pred_persistence, y_current)
    
    # 2. 5-Day Moving Average Baseline
    if 'gas_ma_7' in test_df.columns:
        pred_ma = np.array(test_df['gas_ma_7'])
    else:
        pred_ma = pred_persistence
    benchmarks["moving_avg_5d"] = evaluate_predictions(y_test, pred_ma, y_current)
    
    # 3. Ridge Regression Baseline (alpha=10.0)
    ridge_pipeline = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    ridge_pipeline.fit(X_train_quant, y_train)
    pred_ridge = ridge_pipeline.predict(X_test_quant)
    benchmarks["ridge"] = evaluate_predictions(y_test, pred_ridge, y_current)
    
    # 4. XGBoost Baseline
    if HAS_XGBOOST:
        xgb_model = XGBRegressor(n_estimators=100, max_depth=3, learning_rate=0.03, random_state=42)
        xgb_model.fit(X_train_quant, y_train)
        pred_xgb = xgb_model.predict(X_test_quant)
        benchmarks["xgboost"] = evaluate_predictions(y_test, pred_xgb, y_current)
        
    # 5. Stacking Ensemble Baseline
    stacking_pipeline = build_stacking_ensemble_pipeline()
    stacking_pipeline.fit(X_train_quant, y_train)
    pred_stacking = stacking_pipeline.predict(X_test_quant)
    benchmarks["stacking"] = evaluate_predictions(y_test, pred_stacking, y_current)
    
    # 6. TimesFM Zero-Shot Foundation Model
    if TimesFMForecaster is not None:
        tfm = TimesFMForecaster(horizon_len=len(y_test))
        tfm.load_model()
        tfm.fit(X_train_quant, y_train)
        pred_tfm = tfm.predict(X_test_quant)
        tfm_status = tfm.get_model_status()
    else:
        pred_tfm = pred_ridge
        tfm_status = {"has_timesfm_pkg": False, "using_fallback": True}
        
    benchmarks["timesfm_zero_shot"] = evaluate_predictions(y_test, pred_tfm, y_current)
    
    # Comparative Rankings by MAE
    rankings = sorted(
        [{"model": k, "mae": v["MAE"], "hit_rate": v.get("Directional Accuracy (%)", 0.0)} for k, v in benchmarks.items()],
        key=lambda x: x["mae"]
    )
    
    # Standard baseline MAE for uplift reference
    base_mae = benchmarks["persistence"]["MAE"]
    tfm_mae = benchmarks["timesfm_zero_shot"]["MAE"]
    tfm_uplift_pct = round(((base_mae - tfm_mae) / base_mae) * 100.0, 2) if base_mae > 0 else 0.0
    
    return {
        "status": "success",
        "benchmarks": benchmarks,
        "rankings": rankings,
        "timesfm_model_status": tfm_status,
        "timesfm_uplift_over_persistence_pct": tfm_uplift_pct
    }


def compute_rolling_volatility_index(prices_series: pd.Series | np.ndarray, window: int = 14) -> float:
    """
    Computes rolling 14-day standard deviation of single-day price changes (Issue #214):
    sigma_14d(r) = std(y_t - y_{t-1}, window=14)
    """
    arr = np.array(prices_series, dtype=float)
    arr = arr[~np.isnan(arr)]
    if len(arr) < 2:
        return 0.015  # Default baseline volatility ($/gal)

    diffs = np.diff(arr)
    if len(diffs) > window:
        diffs = diffs[-window:]

    if len(diffs) < 2:
        return 0.015

    std_val = float(np.std(diffs, ddof=1)) if len(diffs) > 1 else float(np.std(diffs))
    return max(0.0001, round(std_val, 5))


def compute_volatility_gate_weight(volatility_14d: float, threshold: float = 0.015, k: float = 200.0) -> float:
    """
    Calculates adaptive sigmoid blending weight lambda_vol in [0.0, 1.0] (Issue #214):
    lambda_vol = 1 / (1 + exp(-k * (sigma_14d - threshold)))
    """
    val = -k * (volatility_14d - threshold)
    val_clipped = np.clip(val, -50.0, 50.0)
    lambda_vol = 1.0 / (1.0 + np.exp(val_clipped))
    return round(float(lambda_vol), 4)


def apply_gated_persistence_blending(
    raw_pred_price: float,
    current_base_price: float,
    lambda_vol: float,
    guardrail_active: bool = False,
    guardrail_alpha: float = 0.5
) -> float:
    """
    Applies Dynamic Volatility-Gated Persistence Blending (DV-GPB) (Issue #214):
    y_gated = lambda_vol * y_raw + (1 - lambda_vol) * y_current
    If guardrail_active is True (rolling 14d uplift < -2.0%), applies additional persistence bias alpha.
    """
    gated_pred = (lambda_vol * raw_pred_price) + ((1.0 - lambda_vol) * current_base_price)

    if guardrail_active:
        gated_pred = ((1.0 - guardrail_alpha) * gated_pred) + (guardrail_alpha * current_base_price)

    return round(float(gated_pred), 4)


def compute_empirical_residual_prediction_interval(
    predicted_price: float,
    residual_std_30d: float = 0.0612,
    confidence_level: float = 0.95,
    horizon_days: Optional[int] = None
) -> tuple[float, float]:
    """
    Computes dynamic Empirical Residual Prediction Interval bounds (Issues #214, #358, #394):
    PI_{1-\\alpha} = predicted_price +/- z_score * residual_std
    Distinct from a Confidence Interval for the conditional mean E[Y|X], this Prediction Interval
    quantifies the uncertainty of the future price realization Y_{t+h}.
    """
    z_score = 1.96 if confidence_level >= 0.95 else 1.645
    std_val = max(0.01, float(residual_std_30d))

    lower_bound = round(predicted_price - (z_score * std_val), 4)
    upper_bound = round(predicted_price + (z_score * std_val), 4)
    return lower_bound, upper_bound


def compute_empirical_residual_ci(
    predicted_price: float,
    residual_std_30d: float = 0.0612,
    confidence_level: float = 0.95
) -> tuple[float, float]:
    """
    Legacy alias for compute_empirical_residual_prediction_interval (Issue #214, #358).
    Computes 95% prediction interval bounds using empirical residual standard deviation.
    """
    return compute_empirical_residual_prediction_interval(
        predicted_price=predicted_price,
        residual_std_30d=residual_std_30d,
        confidence_level=confidence_level
    )


def compute_conformal_prediction_intervals(
    y_pred: Union[float, np.ndarray, List[float]],
    calibration_residuals: Union[np.ndarray, List[float]],
    alpha: float = 0.05,
    min_calibration_samples: int = 20,
    target_alpha: Optional[float] = None,
    asymmetric: bool = False
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Computes Split / Adaptive Conformal Prediction Intervals with finite-sample (1 - alpha) coverage guarantee
    (Issues #358, #467, #732, #778).
    When asymmetric=False (default):
      Uses absolute nonconformity scores s_i = |y_i - \\hat{y}_i| and computes the finite-sample order statistic:
        k = ceil((n + 1) * (1 - alpha))
      When k > n (small sample or ACI-lowered alpha under distribution shift), smoothly inflates beyond the
      empirical maximum using Student-t RMSE scaling and a bounded shift buffer.
    When asymmetric=True:
      Uses signed residuals r_i = y_i - \\hat{y}_i to compute split lower/upper quantiles at alpha/2 and
      1 - alpha/2, preventing symmetric over-widening on the opposite side of a persistent directional bias.
    When n < min_calibration_samples, enforces a Student-t RMSE floor to prevent small-sample under-coverage.
    Returns (lower_bounds, upper_bounds) around point predictions y_pred.
    """
    raw_resids = np.asarray(calibration_residuals, dtype=float)
    raw_resids = raw_resids[np.isfinite(raw_resids)]
    preds = np.asarray(y_pred, dtype=float)
    n = len(raw_resids)

    if asymmetric and n > 0:
        sorted_signed = np.sort(raw_resids)
        half_alpha = max(0.001, min(0.49, alpha / 2.0))
        k_low = math.floor((n + 1) * half_alpha)
        k_high = math.ceil((n + 1) * (1.0 - half_alpha))
        mean_r = float(np.mean(raw_resids))
        std_r = float(np.std(raw_resids, ddof=1)) if n > 1 else float(np.sqrt(np.mean(raw_resids ** 2)))
        t_mult = min(4.0, float(stats.t.ppf(1.0 - max(0.0025, half_alpha), df=max(2, n - 1))))

        if k_low >= 1:
            q_low = float(sorted_signed[k_low - 1])
        else:
            q_low = min(float(sorted_signed[0]), mean_r - t_mult * max(std_r, 1e-4))
            if target_alpha is not None and alpha < target_alpha:
                shift_boost = 1.0 + min(0.50, ((target_alpha - alpha) / max(0.01, target_alpha)) * 0.35)
                q_low = min(q_low, mean_r - abs(mean_r - float(sorted_signed[0])) * shift_boost)

        if k_high <= n:
            q_high = float(sorted_signed[k_high - 1])
        else:
            q_high = max(float(sorted_signed[-1]), mean_r + t_mult * max(std_r, 1e-4))
            if target_alpha is not None and alpha < target_alpha:
                shift_boost = 1.0 + min(0.50, ((target_alpha - alpha) / max(0.01, target_alpha)) * 0.35)
                q_high = max(q_high, mean_r + abs(float(sorted_signed[-1]) - mean_r) * shift_boost)

        if 2 <= n < min_calibration_samples:
            z_eff = min(3.5, float(stats.t.ppf(1.0 - max(0.005, half_alpha), df=max(2, n - 1))))
            q_low = min(q_low, mean_r - z_eff * max(std_r, 1e-4))
            q_high = max(q_high, mean_r + z_eff * max(std_r, 1e-4))

        if q_high - q_low < 2e-4:
            q_low -= 1e-4
            q_high += 1e-4

        lower_bounds = np.round(preds + q_low, 4)
        upper_bounds = np.round(preds + q_high, 4)
        return lower_bounds, upper_bounds

    residuals = np.abs(raw_resids)
    if n == 0:
        # Fallback to standard baseline heuristic if no calibration residuals
        q = 1.96 * 0.0612
    else:
        # Exact finite-sample conformal order statistic: ceil((n + 1) * (1 - alpha))
        k = math.ceil((n + 1) * (1.0 - alpha))
        sorted_residuals = np.sort(residuals)
        if k <= n:
            q = float(sorted_residuals[k - 1])
        else:
            rmse = float(np.sqrt(np.mean(residuals ** 2)))
            t_mult = min(4.0, float(stats.t.ppf(1.0 - max(0.0025, alpha / 2.0), df=max(2, n - 1))))
            q_tail = max(float(sorted_residuals[-1]), t_mult * rmse)
            if target_alpha is not None and alpha < target_alpha:
                shift_boost = 1.0 + min(0.50, ((target_alpha - alpha) / max(0.01, target_alpha)) * 0.35)
                q = max(q_tail, float(sorted_residuals[-1]) * shift_boost)
            else:
                q = q_tail

        if 2 <= n < min_calibration_samples:
            rmse = float(np.sqrt(np.mean(residuals ** 2)))
            z_eff = min(3.5, float(stats.t.ppf(1.0 - max(0.005, alpha / 2.0), df=max(2, n - 1))))
            q = max(q, z_eff * rmse)

        q = max(1e-4, q)

    lower_bounds = np.round(preds - q, 4)
    upper_bounds = np.round(preds + q, 4)
    return lower_bounds, upper_bounds


def evaluate_prediction_interval_quality(
    actuals: Union[np.ndarray, List[float]],
    lower_bounds: Union[np.ndarray, List[float]],
    upper_bounds: Union[np.ndarray, List[float]],
    nominal_confidence: float = 0.95
) -> Dict[str, Any]:
    """
    Evaluates prediction interval performance (empirical coverage, mean interval width, pinball loss) (Issue #358).
    """
    y_true = np.asarray(actuals, dtype=float)
    y_low = np.asarray(lower_bounds, dtype=float)
    y_high = np.asarray(upper_bounds, dtype=float)

    n = len(y_true)
    if n == 0:
        return {
            "nominal_coverage": nominal_confidence,
            "empirical_coverage_pct": 0.0,
            "mean_interval_width": 0.0,
            "sample_size": 0,
            "status": "NO_DATA"
        }

    in_bounds = (y_true >= y_low) & (y_true <= y_high)
    coverage_pct = round(float(np.mean(in_bounds) * 100.0), 2)
    mean_width = round(float(np.mean(y_high - y_low)), 4)

    # Pinball Quantile Loss for Lower (alpha/2) and Upper (1 - alpha/2)
    alpha = 1.0 - nominal_confidence
    tau_low = alpha / 2.0
    tau_high = 1.0 - (alpha / 2.0)

    err_low = y_true - y_low
    loss_low = float(np.mean(np.maximum(tau_low * err_low, (tau_low - 1.0) * err_low)))

    err_high = y_true - y_high
    loss_high = float(np.mean(np.maximum(tau_high * err_high, (tau_high - 1.0) * err_high)))

    return {
        "nominal_coverage": nominal_confidence,
        "empirical_coverage_pct": coverage_pct,
        "mean_interval_width": mean_width,
        "pinball_loss_lower": round(loss_low, 4),
        "pinball_loss_upper": round(loss_high, 4),
        "total_pinball_loss": round(loss_low + loss_high, 4),
        "sample_size": n,
        "status": "VALID"
    }


class AdaptiveConformalInference:
    """
    Adaptive Conformal Inference (ACI) Engine (Gibbs & Candès 2021) (Issue #449).
    Dynamically tracks prediction interval coverage under distribution shift / non-stationary regimes.

    Formula:
        alpha_{t+1} = alpha_t + gamma * (alpha^* - miss_t)
        where miss_t = 1 if y_t not in [y_low_t, y_high_t] else 0
        and alpha^* is target nominal miscoverage level (e.g. 0.05 for 95% CI).
    """

    def __init__(
        self,
        target_alpha: float = 0.05,
        gamma: float = 0.01,
        initial_alpha: Optional[float] = None
    ):
        self.target_alpha = target_alpha
        self.gamma = gamma
        self.current_alpha = initial_alpha if initial_alpha is not None else target_alpha
        self.history = []

    def update(
        self,
        y_true: float,
        lower_bound: float,
        upper_bound: float
    ) -> float:
        """Updates effective alpha based on realization miss/hit."""
        miss = 1.0 if (y_true < lower_bound or y_true > upper_bound) else 0.0
        self.current_alpha = float(np.clip(
            self.current_alpha + self.gamma * (self.target_alpha - miss),
            0.001,
            0.50
        ))
        self.history.append({
            "target_alpha": self.target_alpha,
            "miss": miss,
            "new_alpha": self.current_alpha
        })
        return self.current_alpha

    def compute_interval(
        self,
        y_pred: Union[float, np.ndarray, List[float]],
        calibration_residuals: Union[np.ndarray, List[float]]
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Computes prediction interval using current adapted alpha."""
        return compute_conformal_prediction_intervals(
            y_pred=y_pred,
            calibration_residuals=calibration_residuals,
            alpha=self.current_alpha,
            target_alpha=self.target_alpha
        )


def compute_calibrated_quantiles(
    y_pred: Union[float, np.ndarray, List[float]],
    residuals: Union[np.ndarray, List[float]],
    quantiles: List[float] = [0.10, 0.50, 0.90],
    nu: float = 5.0
) -> Dict[float, np.ndarray]:
    """
    Computes exact calibrated distribution quantiles (P10, P50, P90, P2.5, P97.5) for probabilistic forecasting (Issue #449).
    Uses Student-t predictive distribution with nu degrees-of-freedom for tail calibration.
    """
    preds = np.asarray(y_pred, dtype=float)
    res = np.abs(np.asarray(residuals, dtype=float))

    scale_est = float(np.std(res, ddof=1)) if len(res) > 1 else (float(np.mean(res)) if len(res) == 1 else 0.0612)
    scale_est = max(0.01, scale_est)

    result_quantiles = {}
    for q in quantiles:
        t_offset = float(stats.t.ppf(q, df=nu)) * scale_est
        result_quantiles[q] = np.round(preds + t_offset, 4)

    return result_quantiles



def train_models_with_feast_point_in_time(
    market_df: pd.DataFrame,
    events_df: pd.DataFrame = None,
    region: str = "Tulsa_OK",
    forecast_horizon: int = 5
) -> dict:
    """
    Trains Ridge and XGBoost models using Feast Feature Store point-in-time features (Issue #94).
    Prevents temporal data leakage during model evaluation.
    """
    from src.feature_engineering import create_feature_matrix, prepare_chronological_splits

    feature_matrix = create_feature_matrix(
        market_df=market_df,
        events_df=events_df,
        forecast_horizon=forecast_horizon,
        region=region,
        use_feast=True
    )
    splits = prepare_chronological_splits(feature_matrix, forecast_horizon=forecast_horizon)
    
    # Train Ridge Model with standard scaling pipeline
    ridge = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    ridge.fit(splits['X_train_hybrid'], splits['y_train'])
    y_pred_ridge = ridge.predict(splits['X_test_hybrid'])
    metrics_ridge = evaluate_predictions(splits['y_test'], y_pred_ridge, splits['test_df']['gasoline_rbob'])
    
    metrics_xgb = None
    if HAS_XGBOOST:
        xgb = XGBRegressor(n_estimators=100, max_depth=3, learning_rate=0.03, random_state=42)
        xgb.fit(splits['X_train_hybrid'], splits['y_train'])
        y_pred_xgb = xgb.predict(splits['X_test_hybrid'])
        metrics_xgb = evaluate_predictions(splits['y_test'], y_pred_xgb, splits['test_df']['gasoline_rbob'])
        
    return {
        "status": "success",
        "region": region,
        "forecast_horizon": forecast_horizon,
        "feature_count": splits['X_train_hybrid'].shape[1],
        "ridge_metrics": metrics_ridge,
        "xgb_metrics": metrics_xgb,
        "used_feast": True
    }


def evaluate_praxist_shock_hypothesis(
    hypothesis_name: str = "Candidate_Shock_Parameters",
    candidate_params: Optional[Dict[str, Any]] = None,
    historical_df: Optional[pd.DataFrame] = None
) -> Dict[str, Any]:
    """
    Evaluates candidate exogenous shock parameters using the Sapient PRAXIST
    autonomous research harness (Issue #188).
    """
    from src.praxist_engine import PraxistResearchHarness
    harness = PraxistResearchHarness()
    params = candidate_params or {
        "half_life_days": 4.5,
        "geopolitical_weight": 0.35,
        "supply_disruption_weight": 0.40,
        "opec_action_weight": 0.25,
        "weekend_gap_multiplier": 1.42
    }
    return harness.evaluate_hypothesis(hypothesis_name, params, historical_df=historical_df)


def run_praxist_research_sweep(
    half_life_options: Optional[List[float]] = None,
    weekend_mult_options: Optional[List[float]] = None
) -> Dict[str, Any]:
    """
    Executes autonomous multi-parameter sweep exploring optimal decay and shock combinations.
    """
    from src.praxist_engine import PraxistResearchHarness
    harness = PraxistResearchHarness()
    return harness.run_autonomous_parameter_sweep(
        half_life_options=half_life_options,
        weekend_mult_options=weekend_mult_options
    )


def evaluate_cospot_spectral_benchmarks(split_data: dict) -> dict:
    """
    Evaluates the empirical performance impact of CoSPOT Compositional Spectral & Wavelet
    feature representations (arXiv:2609.02093v1) against standard feature subsets on out-of-time test data (Issue #215).
    
    Compares:
    1. Standard Quantitative Baseline (without CoSPOT spectral features).
    2. CoSPOT Spectral-Augmented Quantitative Model.
    3. Full Hybrid + CoSPOT Spectral Model.
    4. Online-Adapted CoSPOT Residual Model (geometric decay delta = 0.90).
    """
    from src.cospot_spectral_engine import CoSPOTOnlineAdapter
    
    X_train_quant = split_data['X_train_quant']
    X_test_quant = split_data['X_test_quant']
    X_train_hybrid = split_data['X_train_hybrid']
    X_test_hybrid = split_data['X_test_hybrid']
    y_train = split_data['y_train']
    y_test = split_data['y_test']
    test_df = split_data['test_df']
    y_current = test_df['gasoline_rbob']
    
    cospot_cols = [c for c in X_train_quant.columns if c.startswith('cospot_')]
    non_cospot_quant_cols = [c for c in X_train_quant.columns if not c.startswith('cospot_')]
    
    # 1. Base Model (Without Spectral Features)
    base_pipe = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    X_tr_base = X_train_quant[non_cospot_quant_cols] if non_cospot_quant_cols else X_train_quant
    X_te_base = X_test_quant[non_cospot_quant_cols] if non_cospot_quant_cols else X_test_quant
    base_pipe.fit(X_tr_base, y_train)
    pred_base = base_pipe.predict(X_te_base)
    metrics_base = evaluate_predictions(y_test, pred_base, y_current)
    
    # 2. CoSPOT Spectral-Augmented Model (Quantitative + DFT/DWT Features)
    spectral_pipe = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    spectral_pipe.fit(X_train_quant, y_train)
    pred_spectral = spectral_pipe.predict(X_test_quant)
    metrics_spectral = evaluate_predictions(y_test, pred_spectral, y_current)
    
    # 3. Full Hybrid + Spectral Model
    hybrid_spectral_pipe = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    hybrid_spectral_pipe.fit(X_train_hybrid, y_train)
    pred_hybrid = hybrid_spectral_pipe.predict(X_test_hybrid)
    metrics_hybrid = evaluate_predictions(y_test, pred_hybrid, y_current)
    
    # 4. Online-Adapted CoSPOT Residual Model (delta = 0.90)
    adapter = CoSPOTOnlineAdapter(delta=0.90, learning_rate=0.01)
    # Warm-up on recent training observations
    X_tr_arr = np.array(X_train_quant)
    y_tr_arr = np.array(y_train)
    tr_base_preds = spectral_pipe.predict(X_train_quant)
    for i in range(max(0, len(y_tr_arr) - 30), len(y_tr_arr)):
        adapter.fit_online_step(X_tr_arr[i], y_tr_arr[i], tr_base_preds[i])
        
    # Online sequential testing
    X_te_arr = np.array(X_test_quant)
    y_te_arr = np.array(y_test)
    pred_online = np.zeros(len(y_test))
    for j in range(len(y_test)):
        res_adj = adapter.predict_residual(X_te_arr[j])
        pred_online[j] = pred_spectral[j] + res_adj
        adapter.fit_online_step(X_te_arr[j], y_te_arr[j], pred_spectral[j])
        
    metrics_online = evaluate_predictions(y_test, pred_online, y_current)
    
    # MAE & Directional Accuracy Improvements
    base_mae = metrics_base['MAE']
    spectral_mae = metrics_spectral['MAE']
    mae_improvement_pct = round(((base_mae - spectral_mae) / base_mae) * 100.0, 2) if base_mae > 0 else 0.0
    
    return {
        "status": "success",
        "cospot_feature_count": len(cospot_cols),
        "cospot_features": cospot_cols,
        "metrics_base_without_spectral": metrics_base,
        "metrics_cospot_spectral_quant": metrics_spectral,
        "metrics_cospot_spectral_hybrid": metrics_hybrid,
        "metrics_cospot_online_adapted": metrics_online,
        "mae_improvement_pct": mae_improvement_pct,
        "predictions_base": pred_base,
        "predictions_spectral": pred_spectral,
        "predictions_online": pred_online
    }





