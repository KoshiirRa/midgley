# Midgley LLM Energy Price Forecasting Engine — Technical Breakdown & Math Audit

**Log Timestamp:** `2026-12-31 03:09:28`  
**Run Mode:** `LIVE_PROSPECTIVE`  
**Primary Event Trigger:** Daily Forecast Batch Execution (2026-12-31 03:09:28)  

---

## 1. Execution Audit & Trigger Headline Context

- **Headline Trigger:** Daily Forecast Batch Execution (2026-12-31 03:09:28)
- **Active Ingested News Links:**
- [NYMEX RBOB Futures & WTI Crude Spot Energy Commodity Benchmark Refresh](https://www.cmegroup.com/markets/energy/refined-products/rbob-gasoline.html) (CME Group / NYMEX)
- [NOAA National Weather Service Multi-Basin Severe Weather & Freeze Warning Ingestion](https://www.weather.gov) (NOAA NWS Storm Alert)
- [Executive Policy Feed & OPEC Weekend Open Price Gap Intelligence](https://www.bloomberg.com/energy) (Bloomberg Market Wire)


---

## 2. Ingested Factor Score Vector (Exact Run Values)

- **Supply Disruption Score ($S$):** `0.10`
- **Price Pressure Shock ($\Delta P$):** `+0.02`
- **Geopolitical Risk Score ($G$):** `0.15`
- **Demand Sentiment Score ($D$):** `0.00`
- **OPEC Action Score ($O$):** `0.00`
- **Decay Half-Life ($t_{1/2}$):** `5.0 days`

---

## 3. Step-by-Step Exponential Memory Decay Math for This Run

Exponential Memory Decay Model Equation:
$$M_t = M_{t-1} \cdot e^{-\frac{\ln(2)}{t_{1/2}}} + S_t$$
![Exponential Decay Formula](https://latex.codecogs.com/svg.latex?M_t%20%3D%20M_%7Bt-1%7D%20%5Ccdot%20e%5E%7B-%5Cfrac%7B%5Cln%282%29%7D%7Bt_%7B1/2%7D%7D%7D%20%2B%20S_t)

Decay Parameter Substitutions:
- Decay constant: $\lambda = \frac{\ln(2)}{5.0} = 0.13863 \text{ day}^{-1}$
- Daily retention multiplier: $\gamma = e^{-0.13863} \approx 0.87055$


Numeric Retention Schedule for This Run ($M_0 = 0.1000$):
- **Day 0 (Initial Shock Target)**: $M_0 = 0.1000$
- **Day 1 Decayed Shock**: $M_1 = 0.1000 \times 0.87055 = 0.0871$
- **Day 2 Decayed Shock**: $M_2 = 0.1000 \times (0.87055)^2 = 0.0758$
- **Day 3 Decayed Shock**: $M_3 = 0.1000 \times (0.87055)^3 = 0.0660$
- **Day 4 Decayed Shock**: $M_4 = 0.1000 \times (0.87055)^4 = 0.0574$
- **Day 5 (Target Horizon)**: $M_5 = 0.1000 \times 0.50000 = 0.0500$ (50.0% residual event memory)

---

## 4. Regional Metro Calibration Equations (Substituted Run Values)

- **National Wholesale**: $P = \$2.457 + (+\$0.000) = \$2.458\text{/gal}$ (Delta: +\$0.000/gal, +0.01\%)
- **Tulsa, OK Retail**: $P = \$2.810 + (+\$0.098) = \$2.908\text{/gal}$ (Delta: +\$0.098/gal, +3.48\%)
- **Newark, DE Retail**: $P = \$3.139 + (+\$0.000) = \$3.139\text{/gal}$ (Delta: +\$0.000/gal, +0.00\%)
- **Cincinnati, OH/KY**: $P = \$2.747 + (+\$0.000) = \$3.132\text{/gal}$ (Delta: +\$0.000/gal, +0.00\%)
- **Greenville, NC Retail**: $P = \$3.705 + (+\$0.023) = \$3.642\text{/gal}$ (Delta: +\$0.023/gal, +0.63\%)
- **Charlotte, NC Retail**: $P = \$3.075 + (+\$0.051) = \$3.127\text{/gal}$ (Delta: +\$0.051/gal, +1.67\%)
- **Port St. Lucie, FL Retail**: $P = \$3.293 + (+\$0.003) = \$3.310\text{/gal}$ (Delta: +\$0.003/gal, +0.10\%)
- **Chicago, IL/IN Retail**: $P = \$3.605 + (+\$0.002) = \$3.618\text{/gal}$ (Delta: +\$0.002/gal, +0.06\%)
- **Houston, TX Retail**: $P = \$2.900 + (+\$0.006) = \$2.942\text{/gal}$ (Delta: +\$0.006/gal, +0.22\%)
- **Los Angeles, CA Retail**: $P = \$5.280 + (-\$0.015) = \$5.206\text{/gal}$ (Delta: -\$0.015/gal, -0.28\%)
- **Denver, CO Retail**: $P = \$3.012 + (-\$0.003) = \$3.012\text{/gal}$ (Delta: -\$0.003/gal, -0.11\%)
- **New York, NY Retail**: $P = \$3.523 + (-\$0.001) = \$3.521\text{/gal}$ (Delta: -\$0.001/gal, -0.02\%)
- **Oakland, CA Retail**: $P = \$5.200 + (-\$0.014) = \$5.135\text{/gal}$ (Delta: -\$0.014/gal, -0.26\%) *(includes CA statutory CARB excise, Cap-and-Trade & LCFS fee overhead of $0.953/gal)*
- **SF Bay Area Region**: $P = \$5.237 + (-\$0.013) = \$5.172\text{/gal}$ (Delta: -\$0.013/gal, -0.26\%) *(includes CA statutory CARB excise, Cap-and-Trade & LCFS fee overhead of $0.953/gal)*
- **ULSD Distillate Crack Engine (WIP)**: Illustrative $P_{\text{RBOB}} = \$2.450\text{/gal}$, $P_{\text{ULSD}} = \$2.850\text{/gal}$, $P_{\text{WTI}} = \$75.00\text{/bbl}$, Distillate Crack Spread = $\$1.064\text{/gal}$, 3-2-1 Crack Margin = $\$0.798\text{/gal}$ *(Experimental Work-In-Progress undergoing multi-week feedback loop empirical evaluation)*


---

## 5. NOAA SPC-Style Technical Discussion & Narrative Synopsis

### Executive Forecast Summary
SUMMARY FOR RUN [2026-12-31 03:09:28]: Baseline daily batch market conditions prevail with minimal exogenous shocks. Ingested supply disruption S=0.10 and geopolitical risk G=0.15 yield a price pressure vector of ΔP=+0.02/gal. Primary trigger: 'Daily Forecast Batch Execution (2026-12-31 03:09:28)'. The standardized Ridge model calculates stable wholesale futures re-anchoring, with Day-5 residual event memory decaying from M₀=0.1000 down to M₅=0.0500.

### Technical Discussion & Market Dynamics
TECHNICAL DISCUSSION & MARKET DYNAMICS FOR THIS RUN:

1. Qualitative Shock Integration & Decay Dynamics:
During execution 2026-12-31 03:09:28 (Mode: LIVE_PROSPECTIVE), primary event trigger 'Daily Forecast Batch Execution (2026-12-31 03:09:28)' was processed by the extraction engine. Inspiration stream ingested 3 headline bulletins from sources (NOAA NWS Storm Alert, CME Group / NYMEX, Bloomberg Market Wire). Ingested factor vector: Supply Disruption S=0.10, Price Pressure ΔP=+0.02, Geopolitical Risk G=0.15. Exponential decay constant λ = ln(2)/5.0 = 0.13863 day⁻¹ dictates daily retention factor γ ≈ 0.87055. Initial shock retention schedule for this specific execution:
  - Day 0: M₀ = 0.1000
  - Day 1: M₁ = 0.0871
  - Day 5: M₅ = 0.0500 (50.0% residual memory acting on Day-5 target horizon).

2. Substituted Regional Metro Price Calibrations:
The base commodity forecast was calibrated across all 8 modeled metro locales for this run:
  • National Wholesale: $2.458/gal (+$0.000/gal, +0.01%)
  • Tulsa, OK Retail: $2.908/gal (+$0.098/gal, +3.48%)
  • Newark, DE Retail: $3.139/gal (+$0.000/gal, +0.00%)
  • Cincinnati, OH/KY: $3.132/gal (+$0.000/gal, +0.00%)
  • Greenville, NC Retail: $3.642/gal (+$0.023/gal, +0.63%)
  • Charlotte, NC Retail: $3.127/gal (+$0.051/gal, +1.67%)
  • Port St. Lucie, FL Retail: $3.310/gal (+$0.003/gal, +0.10%)
  • Chicago, IL/IN Retail: $3.618/gal (+$0.002/gal, +0.06%)
  • Houston, TX Retail: $2.942/gal (+$0.006/gal, +0.22%)
  • Los Angeles, CA Retail: $5.206/gal ($-0.015/gal, -0.28%)
  • Denver, CO Retail: $3.012/gal ($-0.003/gal, -0.11%)
  • New York, NY Retail: $3.521/gal ($-0.001/gal, -0.02%)
  • Oakland, CA Retail: $5.135/gal ($-0.014/gal, -0.26%)
  • SF Bay Area Region: $5.172/gal ($-0.013/gal, -0.26%)

Largest upward shift for this run: Tulsa, OK Retail at $2.908/gal (+0.098/gal). Largest downward shift for this run: Los Angeles, CA Retail at $5.206/gal (-0.015/gal). California locations (Oakland & SF Bay Area) incorporate statutory $0.953/gal CARB excise, Cap-and-Trade, and LCFS fee overhead on top of the base commodity calibration.

### Forecast Uncertainty & Counterfactual Catalysts
FORECAST UNCERTAINTY & CATALYST SCENARIOS FOR THIS RUN:

Evaluated tail-risk catalysts specific to execution [2026-12-31 03:09:28]:
• Execution Context: Run type 'LIVE_PROSPECTIVE' triggered by 'Daily Forecast Batch Execution (2026-12-31 03:09:28)'. Overall price pressure vector sits at ΔP=+0.02/gal.
• Weather & Convective Risk: SPC convective outlook and NOAA zip-code alerts for Tulsa (74101), Newark (19711), Cincinnati (45202), Carolinas (27834/28202), and Oakland (94612) map zero active severe tornado trips for this forecast run.
• Maritime & Geopolitical Exposure: Geopolitical risk score G=0.15. Counterfactual Strait of Hormuz blockade would inject +$0.109/gal (+2.88%) to current baseline.
• Executive Social Media Gap Analysis: If weekend executive social media posts emerge while commodity exchanges are closed, Monday morning open price gap volatility is projected at 1.42x normal intraday range.
• Climatological Plausibility Horizon: [SEASONALLY_PLAUSIBLE] Carquinez Strait Atmospheric River Runoff & Tanker Berthing Halt; [SEASONALLY_PLAUSIBLE] Polar Vortex Arctic Blast & Gulf Coast Refining Freeze-Off Shock; [EVERGREEN] Cushing Keystone Pipeline Rupture & Terminal Lock; [EVERGREEN] Strait of Hormuz Tanker Blockade (21M bpd)

---

## 6. Advanced Quantitative Feature & Physical Data Formulas

### 3-2-1 Refining Crack Spread Formula (Issue #169)
$$\text{Crack}_{321} (\$/\text{bbl}) = \frac{2 \times (P_{\text{RBOB}} \times 42) + 1 \times (P_{\text{HO}} \times 42) - 3 \times P_{\text{WTI}}}{3}$$

### Stacking Ensemble Quantile Prediction Bounds (Issue #170)
$$P_{10} = P_{50} - 1.2815\sigma, \quad P_{90} = P_{50} + 1.2815\sigma$$

### Dynamic Volatility-Gated Persistence Blending (DV-GPB) (Issue #214)
$$\lambda_{\text{vol}} = \frac{1}{1 + e^{-200.0 \cdot (\sigma_{14\text{d}} - 0.015)}}, \quad \hat{y}_{t+5} = \lambda_{\text{vol}} \hat{y}_{\text{model}} + (1 - \lambda_{\text{vol}}) y_t$$

### Horizon-Specific Adaptive Conformal & RMSE 95% Prediction Intervals (Issues #214, #449, #732, #778, #882)
$$\alpha_{t+1,h} = \alpha_{t,h} + \gamma(\alpha^* - \text{miss}_{t,h}), \quad \text{PI}_{95\%,h} = \hat{y}_{t+h} \pm \max\!\left(q_{1-\alpha_{t,h}}(|e_h|),\; t_{1-\alpha_{t,h}/2} \cdot \text{RMSE}_{r,h}\right)$$
*(Residual calibration cascade: Tier 1 live horizon-specific and Tier 2 live all-horizon exclude all backtests; Tier 3 pools all-time live rows with post-`2026-12-26` causal backtests only, treating missing/unparseable `log_timestamp` as pre-cutoff. ACI $\alpha_{t,h}$ and `compute_regional_residual_std()` exclude all backtests; when no eligible Tier 3 rows exist (<3 residuals), sparse regions fall back to live-only `compute_regional_residual_std()`, defaulting to `$0.0612/gal * sqrt(h/5)` under 3 live rows.)*

### USGS 3D Hypocentral Attenuation & Ground Shaking Intensity (Issue #55)
$$R = \sqrt{d^2 + h^2}, \quad w(R) = \frac{1}{1 + (R/35)^2}, \quad I = 10^{M - M_{\text{base}}} \times w(R)$$

### USGS Hydrological Streamflow & Barge Bottleneck Index (Issue #56)
$$\text{Index}_{\text{barge}} = \max\left(0, \min\left(1, \frac{\text{Gage}_{\text{threshold}} - \text{Gage}_t}{\text{Gage}_{\text{threshold}} - \text{Gage}_{\text{min}}}\right)\right)$$

### Multi-Feed AQI Standardized Flaring Outage Detection Z-Score (Issue #54)
$$Z_{\text{PM2.5}} = \frac{\text{PM2.5}_t - \mu_{30\text{d}}}{\sigma_{30\text{d}}}, \quad Z_{\text{SO2}} = \frac{\text{SO2}_t - \mu_{30\text{d}}}{\sigma_{30\text{d}}}$$

### EPA Ozone & Statutory Seasonal RVP Compliance Surcharge (Issue #73)
$$\text{Surcharge}_{\text{RVP}} = \Delta \text{Spread}_{\text{Summer Blend}} + 0.040 \cdot \mathbf{1}_{\text{AQI}_{\text{O3}} \ge 101}$$

### U.S. Census Commuter Inelastic Demand Score (Issue #75)
$$\text{Score}_{\text{inelastic}} = \frac{\text{DriveAlone} + \text{Carpool}}{\text{TotalCommuters}} \times (1 - \text{TransitIndex})$$

### Treasury 10Y-2Y Term Spread & Momentum Delta (Issue #66)
$$\text{Spread}_{10\text{Y}-2\text{Y}} = Y_{10\text{Y}} - Y_{2\text{Y}}, \quad \Delta \text{Spread}_{5\text{d}} = \text{Spread}_t - \text{Spread}_{t-5}$$

### Qlib Symbolic Alpha Factor Information Coefficient (Issue #127)
$$IC_t = \text{Corr}(f_t, r_{t+h}), \quad IC_{IR} = \frac{\mu(IC)}{\sigma(IC)}$$

### Multi-Horizon Forecast Scoreboard Accuracy (Issue #209)
$$\text{MAE}_H = \frac{1}{N_H} \sum_{i=1}^{N_H} |\hat{y}_{i, H} - y_{i, H}|, \quad H \in [1\text{d}, 2\text{d}, 3\text{d}, 4\text{d}, 5\text{d}]$$

### Stage-2 Regional Retail Pass-Through & Validation Gating (Issues #862, #900)
$$\hat{P}_{r,t+h}^{\text{stage1}} = P_{r,t}^{\text{add}} + w_{\text{ECM}} \left(\hat{P}_{r,t+h}^{\text{ECM}} - P_{r,t}^{\text{add}}\right), \quad P_{r,t}^{\text{add}} = P_{r,t} + \kappa_r \Delta\hat{P}_{\text{RBOB},t+h} + \Delta\tau_{r,t\to t+h}$$
*($\kappa_{\text{CA}} = 1.0325$, else $1.0$; canonical per-series product & geography provenance allowlists verify `actual_series_id`, `actual_source`, `region`, strict boolean flags, dict `obs_availability_dates` containers, resilient `src.http_client` EIA DNAV/FRED transport without caching degraded `is_snapshot_fallback` entries, and test-env gating for `explicit_test_observed`, rejecting static, isolated-PADD, synthetic, broader-geography FRED, national-for-local, wrong-product/wrong-region, snapshot, unrecorded/contradictory-wrapper, and unverified legacy cache entries across OOS validation, ECM fitting, and ground-truth lookup; candidate series selection is causal per origin (each origin uses the highest-priority candidate with at least two observations published by that origin, with explicit series-handoff regimes), multi-revision EIA retail vintages keyed by `(series_id, obs_date, published_at)` resolve each origin to the latest revision published by that origin (later revisions never leak into or drop earlier origins), and production/train-only `AsymmetricECM` cointegration and inference series apply point-in-time statutory tax-holiday normalization (`resolve_point_in_time_tax_rate` with `announced_on <= min(obs_date, as_of)`) alongside causal Edgeworth cycle inputs anchored to the latest published causal observation; OOS, scoreboards & historical backfills use train-only causal trajectories dropping non-finite rows, holiday-aware EIA / intraday-UTC verified AAA availability checks with minimum EIA release floor, future/malformed-timestamp rejection, `actual_generation_timestamp` persistence for both AAA and EIA backfills (without settling unpublished exact EIA survey dates using prior weeks' surveys), and `actual_generation_timestamp <= as_of` scoreboard enforcement, NYMEX trading-calendar target/tax alignment with strict ISO `announced_on <= as_of`, pre-delta `expiration_date` validation (inclusive restoration on `expiration_date + 1d`), and chronological paired restoration, cutoff-anchored independent full/30d/10d windows handling exact $0.0$ benchmarks, horizon-first live gating using unrounded exact scoreboard MAEs with paired quant-cohort alignment, sample-floor gating, missing-quant handling, and IEEE-754 boundary tolerance, and severity-adaptive persistence blending $\alpha \in [0.50, 0.90]$ toward tax-adjusted persistence $P_{r,t} + \Delta\tau_{r,t\to t+h}$.)*



---
*Report generated automatically by Midgley Dashboard Generator Engine at 2026-12-31 03:09:28.*
