# Midgley LLM Energy Price Forecasting Engine — Technical Breakdown & Math Audit

**Log Timestamp:** `2026-12-12 12:13:22`  
**Run Mode:** `LIVE_PROSPECTIVE`  
**Primary Event Trigger:** Daily Forecast Batch Execution (2026-12-12 12:13:22)  

---

## 1. Execution Audit & Trigger Headline Context

- **Headline Trigger:** Daily Forecast Batch Execution (2026-12-12 12:13:22)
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

- **National Wholesale**: $P = \$2.356 + (-\$0.001) = \$2.356\text{/gal}$ (Delta: -\$0.001/gal, -0.03\%)
- **Tulsa, OK Retail**: $P = \$2.656 + (-\$0.001) = \$2.674\text{/gal}$ (Delta: -\$0.001/gal, -0.04\%)
- **Newark, DE Retail**: $P = \$3.330 + (-\$0.010) = \$3.286\text{/gal}$ (Delta: -\$0.010/gal, -0.30\%)
- **Cincinnati, OH/KY**: $P = \$2.831 + (+\$0.013) = \$2.950\text{/gal}$ (Delta: +\$0.013/gal, +0.45\%)
- **Greenville, NC Retail**: $P = \$3.705 + (+\$0.023) = \$3.642\text{/gal}$ (Delta: +\$0.023/gal, +0.63\%)
- **Charlotte, NC Retail**: $P = \$3.231 + (-\$0.012) = \$3.197\text{/gal}$ (Delta: -\$0.012/gal, -0.39\%)
- **Port St. Lucie, FL Retail**: $P = \$3.346 + (-\$0.018) = \$3.285\text{/gal}$ (Delta: -\$0.018/gal, -0.53\%)
- **Chicago, IL/IN Retail**: $P = \$3.742 + (-\$0.006) = \$3.718\text{/gal}$ (Delta: -\$0.006/gal, -0.16\%)
- **Houston, TX Retail**: $P = \$2.960 + (-\$0.012) = \$2.918\text{/gal}$ (Delta: -\$0.012/gal, -0.39\%)
- **Los Angeles, CA Retail**: $P = \$5.281 + (-\$0.020) = \$5.199\text{/gal}$ (Delta: -\$0.020/gal, -0.37\%)
- **Denver, CO Retail**: $P = \$2.979 + (+\$0.001) = \$2.989\text{/gal}$ (Delta: +\$0.001/gal, +0.02\%)
- **New York, NY Retail**: $P = \$3.700 + (-\$0.019) = \$3.612\text{/gal}$ (Delta: -\$0.019/gal, -0.52\%)
- **Oakland, CA Retail**: $P = \$5.283 + (-\$0.019) = \$5.208\text{/gal}$ (Delta: -\$0.019/gal, -0.36\%) *(includes CA statutory CARB excise, Cap-and-Trade & LCFS fee overhead of $0.953/gal)*
- **SF Bay Area Region**: $P = \$5.399 + (-\$0.019) = \$5.324\text{/gal}$ (Delta: -\$0.019/gal, -0.35\%) *(includes CA statutory CARB excise, Cap-and-Trade & LCFS fee overhead of $0.953/gal)*
- **ULSD Distillate Crack Engine (WIP)**: Illustrative $P_{\text{RBOB}} = \$2.450\text{/gal}$, $P_{\text{ULSD}} = \$2.850\text{/gal}$, $P_{\text{WTI}} = \$75.00\text{/bbl}$, Distillate Crack Spread = $\$1.064\text{/gal}$, 3-2-1 Crack Margin = $\$0.798\text{/gal}$ *(Experimental Work-In-Progress undergoing multi-week feedback loop empirical evaluation)*


---

## 5. NOAA SPC-Style Technical Discussion & Narrative Synopsis

### Executive Forecast Summary
SUMMARY FOR RUN [2026-12-12 12:13:22]: Baseline daily batch market conditions prevail with minimal exogenous shocks. Ingested supply disruption S=0.10 and geopolitical risk G=0.15 yield a price pressure vector of ΔP=+0.02/gal. Primary trigger: 'Daily Forecast Batch Execution (2026-12-12 12:13:22)'. The standardized Ridge model calculates stable wholesale futures re-anchoring, with Day-5 residual event memory decaying from M₀=0.1000 down to M₅=0.0500.

### Technical Discussion & Market Dynamics
TECHNICAL DISCUSSION & MARKET DYNAMICS FOR THIS RUN:

1. Qualitative Shock Integration & Decay Dynamics:
During execution 2026-12-12 12:13:22 (Mode: LIVE_PROSPECTIVE), primary event trigger 'Daily Forecast Batch Execution (2026-12-12 12:13:22)' was processed by the extraction engine. Inspiration stream ingested 3 headline bulletins from sources (Bloomberg Market Wire, NOAA NWS Storm Alert, CME Group / NYMEX). Ingested factor vector: Supply Disruption S=0.10, Price Pressure ΔP=+0.02, Geopolitical Risk G=0.15. Exponential decay constant λ = ln(2)/5.0 = 0.13863 day⁻¹ dictates daily retention factor γ ≈ 0.87055. Initial shock retention schedule for this specific execution:
  - Day 0: M₀ = 0.1000
  - Day 1: M₁ = 0.0871
  - Day 5: M₅ = 0.0500 (50.0% residual memory acting on Day-5 target horizon).

2. Substituted Regional Metro Price Calibrations:
The base commodity forecast was calibrated across all 8 modeled metro locales for this run:
  • National Wholesale: $2.356/gal ($-0.001/gal, -0.03%)
  • Tulsa, OK Retail: $2.674/gal ($-0.001/gal, -0.04%)
  • Newark, DE Retail: $3.286/gal ($-0.010/gal, -0.30%)
  • Cincinnati, OH/KY: $2.950/gal (+$0.013/gal, +0.45%)
  • Greenville, NC Retail: $3.642/gal (+$0.023/gal, +0.63%)
  • Charlotte, NC Retail: $3.197/gal ($-0.012/gal, -0.39%)
  • Port St. Lucie, FL Retail: $3.285/gal ($-0.018/gal, -0.53%)
  • Chicago, IL/IN Retail: $3.718/gal ($-0.006/gal, -0.16%)
  • Houston, TX Retail: $2.918/gal ($-0.012/gal, -0.39%)
  • Los Angeles, CA Retail: $5.199/gal ($-0.020/gal, -0.37%)
  • Denver, CO Retail: $2.989/gal (+$0.001/gal, +0.02%)
  • New York, NY Retail: $3.612/gal ($-0.019/gal, -0.52%)
  • Oakland, CA Retail: $5.208/gal ($-0.019/gal, -0.36%)
  • SF Bay Area Region: $5.324/gal ($-0.019/gal, -0.35%)

Largest upward shift for this run: Greenville, NC Retail at $3.642/gal (+0.023/gal). Largest downward shift for this run: Los Angeles, CA Retail at $5.199/gal (-0.020/gal). California locations (Oakland & SF Bay Area) incorporate statutory $0.953/gal CARB excise, Cap-and-Trade, and LCFS fee overhead on top of the base commodity calibration.

### Forecast Uncertainty & Counterfactual Catalysts
FORECAST UNCERTAINTY & CATALYST SCENARIOS FOR THIS RUN:

Evaluated tail-risk catalysts specific to execution [2026-12-12 12:13:22]:
• Execution Context: Run type 'LIVE_PROSPECTIVE' triggered by 'Daily Forecast Batch Execution (2026-12-12 12:13:22)'. Overall price pressure vector sits at ΔP=+0.02/gal.
• Weather & Convective Risk: SPC convective outlook and NOAA zip-code alerts for Tulsa (74101), Newark (19711), Cincinnati (45202), Carolinas (27834/28202), and Oakland (94612) map zero active severe tornado trips for this forecast run.
• Maritime & Geopolitical Exposure: Geopolitical risk score G=0.15. Counterfactual Strait of Hormuz blockade would inject +$0.109/gal (+2.88%) to current baseline.
• Executive Social Media Gap Analysis: If weekend executive social media posts emerge while commodity exchanges are closed, Monday morning open price gap volatility is projected at 1.42x normal intraday range.
• Climatological Plausibility Horizon: [SEASONALLY_PLAUSIBLE] Santa Ana Red Flag Wildfire & SCE/LADWP Grid PSPS Curtailment; [SEASONALLY_PLAUSIBLE] Carquinez Strait Atmospheric River Runoff & Tanker Berthing Halt; [SEASONALLY_PLAUSIBLE] Lower Mississippi & Ohio River Low-Water Barge Bottleneck; [SEASONALLY_PLAUSIBLE] Polar Vortex Arctic Blast & Gulf Coast Refining Freeze-Off Shock

---

## 6. Advanced Quantitative Feature & Physical Data Formulas

### 3-2-1 Refining Crack Spread Formula (Issue #169)
$$\text{Crack}_{321} (\$/\text{bbl}) = \frac{2 \times (P_{\text{RBOB}} \times 42) + 1 \times (P_{\text{HO}} \times 42) - 3 \times P_{\text{WTI}}}{3}$$

### Stacking Ensemble Quantile Prediction Bounds (Issue #170)
$$P_{10} = P_{50} - 1.2815\sigma, \quad P_{90} = P_{50} + 1.2815\sigma$$

### Dynamic Volatility-Gated Persistence Blending (DV-GPB) (Issue #214)
$$\lambda_{\text{vol}} = \frac{1}{1 + e^{-200.0 \cdot (\sigma_{14\text{d}} - 0.015)}}, \quad \hat{y}_{t+5} = \lambda_{\text{vol}} \hat{y}_{\text{model}} + (1 - \lambda_{\text{vol}}) y_t$$

### Horizon-Specific Adaptive Conformal & RMSE 95% Prediction Intervals (Issues #214, #449, #732, #778)
$$\alpha_{t+1,h} = \alpha_{t,h} + \gamma(\alpha^* - \text{miss}_{t,h}), \quad \text{PI}_{95\%,h} = \hat{y}_{t+h} \pm \max\!\left(q_{1-\alpha_{t,h}}(|e_h|),\; t_{1-\alpha_{t,h}/2} \cdot \text{RMSE}_{r,h}\right)$$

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



---
*Report generated automatically by Midgley Dashboard Generator Engine at 2026-12-12 12:13:22.*
