"""
Cincinnati, OH & Northern Kentucky Regional Gas Price Forecasting Module (src/locations/cincinnati/regional.py)
Fuses Cincinnati metro area market data across state lines, modeling the dual-state fuel tax differential
(Ohio state motor fuel tax 38.5¢/gal vs Kentucky state motor fuel tax 26.0¢/gal), Marathon Catlettsburg Refinery
(291,000 bpd capacity), Ohio & Lower Mississippi River petroleum barge logistics (Cairo confluence & Memphis low-water draft restrictions),
and localized NOAA Weather Alerts for Hamilton County OH (OHZ077) & Boone/Kenton/Campbell Counties KY (KYZ091-KYZ093).
"""

import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple, Union
import logging

from src.noaa_weather import get_cincinnati_weather_dataset
from src.data_ingestion import get_historical_event_dataset
from src.live_fuel_feed import fetch_live_metro_retail_price

logger = logging.getLogger(__name__)

def fetch_cincinnati_market_data(
    start_date: str = "2022-01-01", 
    end_date: str = None,
    live_oh_price: float = None,
    live_ky_price: float = None,
    live_current_price: float = None
) -> pd.DataFrame:
    """
    Fetches market data tailored to Cincinnati, OH & Northern KY (Tri-State Metro Area)
    and dynamically calibrates the dual-state retail series to match live pump prices:
      - Ohio Side (Hamilton County): State Tax: 38.5¢/gal
      - Kentucky Side (Boone/Kenton/Campbell): State Tax: 26.0¢/gal
      - Cross-River Tax & Retail Differential: ~$0.125/gal.
    """
    if live_oh_price is None:
        live_oh_price = live_current_price if live_current_price is not None else fetch_live_metro_retail_price("Cincinnati_OH")["price"]
    if live_ky_price is None:
        live_ky_price = fetch_live_metro_retail_price("Cincinnati_KY")["price"]

    if end_date is None:
        end_date = datetime.now().strftime("%Y-%m-%d")

    logger.info(f"Fetching market data for Cincinnati OH/KY region (Live OH: ${live_oh_price:.3f}/gal, Live KY: ${live_ky_price:.3f}/gal)...")
    
    from src.data_ingestion import fetch_market_data
    from src.eia_retail_feed import attach_retail_history_column, get_regional_retail_history
    base_df = fetch_market_data(start_date=start_date, end_date=end_date)
    if base_df is None or base_df.empty or 'gasoline_rbob' not in base_df.columns:
        return _generate_synthetic_cincinnati_data(start_date, end_date, live_oh_price, live_ky_price)
        
    market_df = base_df.copy()
    latest_rbob = market_df['gasoline_rbob'].iloc[-1]
    
    # Authentic regional retail series via EIA survey (Issues #607, #608)
    attach_retail_history_column(
        market_df,
        'cincinnati_oh_retail_gasoline',
        get_regional_retail_history("Cincinnati_OH", market_df['date'], live_oh_price),
    )
    attach_retail_history_column(
        market_df,
        'cincinnati_ky_retail_gasoline',
        get_regional_retail_history("Cincinnati_KY", market_df['date'], live_ky_price),
    )
    market_df['cincinnati_metro_avg_retail'] = (market_df['cincinnati_oh_retail_gasoline'] + market_df['cincinnati_ky_retail_gasoline']) / 2.0
    
    market_df['brent_crude_per_gal'] = market_df['brent_crude'] / 42.0
    market_df['oh_ky_tax_spread'] = market_df['cincinnati_oh_retail_gasoline'] - market_df['cincinnati_ky_retail_gasoline']
    market_df['catlettsburg_crack_spread'] = market_df['cincinnati_oh_retail_gasoline'] - market_df['brent_crude_per_gal']
    
    return market_df


def _generate_synthetic_cincinnati_data(
    start_date: str, 
    end_date: str, 
    live_oh_price: float = 4.080, 
    live_ky_price: float = 4.160
) -> pd.DataFrame:
    dates = pd.date_range(start=start_date, end=end_date, freq='B')
    np.random.seed(42)
    n = len(dates)
    
    brent_crude = 77.0 + np.cumsum(np.random.normal(0, 1.15, n))
    wti_crude = brent_crude - 3.5 + np.random.normal(0, 0.4, n)
    rbob = (brent_crude / 42.0) * 1.30 + np.cumsum(np.random.normal(0, 0.023, n))
    
    margin_oh = live_oh_price - rbob[-1]
    margin_ky = live_ky_price - rbob[-1]
    
    var_oh = 0.14 * np.sin(np.linspace(0, 4 * np.pi, n)) + np.random.normal(0, 0.02, n)
    var_ky = 0.12 * np.cos(np.linspace(0, 4 * np.pi, n)) + np.random.normal(0, 0.02, n)
    var_oh -= var_oh[-1]
    var_ky -= var_ky[-1]
    
    oh_retail = rbob + margin_oh + var_oh
    ky_retail = rbob + margin_ky + var_ky
    metro_avg = (oh_retail + ky_retail) / 2.0
    
    return pd.DataFrame({
        'date': dates,
        'gasoline_rbob': np.maximum(rbob, 1.50),
        'wti_crude': np.maximum(wti_crude, 40.0),
        'brent_crude': np.maximum(brent_crude, 45.0),
        'cincinnati_oh_retail_gasoline': np.maximum(oh_retail, 2.10),
        'cincinnati_ky_retail_gasoline': np.maximum(ky_retail, 1.98),
        'cincinnati_metro_avg_retail': np.maximum(metro_avg, 2.04),
        'brent_crude_per_gal': brent_crude / 42.0,
        'oh_ky_tax_spread': oh_retail - ky_retail,
        'catlettsburg_crack_spread': oh_retail - (brent_crude / 42.0)
    })


def get_cincinnati_regional_events() -> pd.DataFrame:
    """
    Merges full macro LLM event logs with PADD 2 Ohio Valley refining dynamics (Marathon Catlettsburg KY 291k bpd),
    Ohio River petroleum barge logistics, Lower Mississippi River downriver low-water bottlenecks (Cairo confluence),
    Buckeye Pipeline shipments, state gas tax differential updates (OH 38.5¢ vs KY 26.0¢), and localized Tri-State NOAA Weather.
    """
    # 1. Fetch Master Macro Event Dataset
    macro_events_df = get_historical_event_dataset()

    # 2. Cincinnati & Ohio River Valley Regional Logistics, Refining & Tax Disruption Dataset
    cincinnati_events = [
        {"date": "2022-03-10", "headline": "Marathon Petroleum Catlettsburg, KY Refinery (291,000 bpd) initiates un-planned fluid catalytic cracker shutdown, tightening Ohio Valley unleaded supply.", "category": "Catlettsburg Refinery Outage"},
        {"date": "2022-07-01", "headline": "Ohio General Assembly re-affirms state motor fuel tax of $0.385/gal; Kentucky fuel tax holds at $0.260/gal, maintaining $0.125/gal cross-river gas price spread.", "category": "Policy/Gas Tax"},
        {"date": "2022-10-12", "headline": "Mississippi River drought drops Memphis gage to record low (-10.7 ft); petroleum barges to Ohio River face draft restrictions (-40% capacity limit) and Cairo tow jams.", "category": "Mississippi River Low-Water"},
        {"date": "2023-02-20", "headline": "USACE performs scheduled overhaul of Markland Locks & Dam on Ohio River near Cincinnati, restricting petroleum barge throughput and expanding local rack margins.", "category": "Ohio River Lock Maintenance"},
        {"date": "2023-08-15", "headline": "Buckeye Pipeline system reports minor pump station pressure drop near Dayton, OH, temporarily throttling product flow to Cincinnati terminals.", "category": "Regional Pipeline"},
        {"date": "2023-10-05", "headline": "Lower Mississippi River autumn low-water crisis restricts tow traffic at Cairo, IL confluence; Gulf Coast unleaded barge spot freight rates surge +320%.", "category": "Mississippi River Low-Water"},
        {"date": "2024-05-12", "headline": "Cross-river fuel commuting surge: NKY gas retailers report record volume from Hamilton County, OH drivers avoiding $0.385/gal Ohio gas tax.", "category": "Cross-River Arbitrage"},
        {"date": "2025-01-22", "headline": "Winter ice lockout on Upper Ohio River traps petroleum barges downstream; Cincinnati fuel distributors switch to rail transport, adding +$0.112/gal to rack price.", "category": "Ohio River Ice Lockout"}
    ]
    
    regional_df = pd.DataFrame(cincinnati_events)
    regional_df['date'] = pd.to_datetime(regional_df['date'])
    
    # 3. Merge Localized NOAA Weather Alerts for Cincinnati Metro & NKY
    noaa_cin_df = get_cincinnati_weather_dataset()
    noaa_formatted = noaa_cin_df[['date', 'headline', 'weather_type']].rename(columns={'weather_type': 'category'})
    
    # 4. Ingest Live USGS Water Data Telemetry (Issue #56)
    usgs_events = []
    try:
        from src.usgs_water_feed import USGSWaterFeedConnector
        water_connector = USGSWaterFeedConnector()
        water_telemetry = water_connector.fetch_live_water_telemetry(cluster="inland_barge")
        indices = water_telemetry.get("indices", {})
        if indices.get("is_barge_draft_restricted", False):
            bottleneck_idx = indices.get("hydrological_barge_bottleneck_index", 0.0)
            usgs_events.append({
                "date": pd.to_datetime(datetime.now().strftime("%Y-%m-%d")),
                "headline": f"USGS river telemetry confirms Mississippi/Ohio low-water draft restrictions (Bottleneck Index: {bottleneck_idx:.2f}); barge payload throttled, widening Ohio Valley rack margins.",
                "category": "Mississippi River Low-Water"
            })
    except Exception as e:
        logger.warning(f"Could not load live USGS water telemetry for Cincinnati: {e}")

    # 5. Ingest Live AQI & Industrial Flaring Telemetry (Catlettsburg Refining Hub, Issue #54)
    try:
        from src.aqi_feed import AQIFeedConnector
        aqi_connector = AQIFeedConnector()
        aqi_telemetry = aqi_connector.fetch_live_aqi_telemetry(corridor="tri_state")
        aqi_headline = aqi_connector.generate_aqi_event_headline(corridor="tri_state", telemetry=aqi_telemetry)
        if aqi_headline:
            usgs_events.append(aqi_headline)
    except Exception as e:
        logger.warning(f"Could not load live AQI telemetry for Catlettsburg/Tri-State: {e}")

    frames = [macro_events_df, regional_df, noaa_formatted]
    if usgs_events:
        frames.append(pd.DataFrame(usgs_events))

    # Ingest Live Regional Intraday Anomalies (Issue #283)
    try:
        from src.data_ingestion import load_live_regional_intraday_events
        intraday_cincinnati_df = load_live_regional_intraday_events("Cincinnati")
        if not intraday_cincinnati_df.empty:
            frames.append(intraday_cincinnati_df)
    except Exception as e:
        logger.debug(f"Could not load live regional intraday events for Cincinnati: {e}")

    # Combine Macro + Regional + Local NOAA Weather + USGS Hydrology + AQI
    combined_events = pd.concat(frames, ignore_index=True)
    return combined_events.sort_values('date').reset_index(drop=True)


def compute_cincinnati_edgeworth_forecast(
    market_df: pd.DataFrame,
    live_oh_price: Optional[float] = None,
    live_ky_price: Optional[float] = None,
    horizon_days: int = 5
) -> Dict[str, Any]:
    """
    Computes Edgeworth price cycle diagnostics and restoration hazard forecast for Cincinnati OH/KY (Issue #447).
    """
    from src.edgeworth_cycle import EdgeworthCycleAnalyzer, RestorationHazardModel

    analyzer = EdgeworthCycleAnalyzer(jump_threshold_cpg=0.08)
    hazard_model = RestorationHazardModel()

    # Diagnostics on Ohio retail series
    oh_series = market_df.get('cincinnati_oh_retail_gasoline', pd.Series(dtype=float))
    rbob_series = market_df.get('gasoline_rbob', pd.Series(dtype=float))

    diag = analyzer.compute_cycle_diagnostics(oh_series)

    if not oh_series.empty and not rbob_series.empty:
        hazard_model.fit(oh_series, rbob_series)

    current_oh = live_oh_price if live_oh_price is not None else (float(oh_series.iloc[-1]) if not oh_series.empty else 3.25)
    current_rbob = float(rbob_series.iloc[-1]) if not rbob_series.empty else 2.45

    # Estimate elapsed days since last sharp restoration
    elapsed = 4
    if len(oh_series) >= 10:
        d_oh = oh_series.diff()
        jumps_idx = np.where(d_oh >= 0.08)[0]
        if len(jumps_idx) > 0:
            elapsed = int(len(oh_series) - 1 - jumps_idx[-1])

    forecast_oh = hazard_model.forecast_expected_horizon_change(
        current_retail=current_oh,
        current_wholesale=current_rbob,
        elapsed_days=elapsed,
        horizon_days=horizon_days
    )

    return {
        "region": "Cincinnati_Tri_State",
        "cycle_diagnostics": diag,
        "hazard_model_forecast": forecast_oh
    }


