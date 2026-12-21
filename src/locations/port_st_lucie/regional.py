"""
Port St. Lucie, Florida Regional Gas Price Forecasting Module (src/locations/port_st_lucie/regional.py)
Fuses Port St. Lucie regional market data, PADD 1C South Atlantic waterborne marine supply dynamics,
Port Everglades & Port Canaveral petroleum terminal offloading, Florida State Motor Fuel Tax ($0.384/gal),
and localized NOAA Weather Alerts for St. Lucie County (FLZ147 / Zip 34952).
"""

import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime
import logging

from src.noaa_weather import get_port_st_lucie_weather_dataset
from src.data_ingestion import get_historical_event_dataset
from src.live_fuel_feed import fetch_live_metro_retail_price

logger = logging.getLogger(__name__)

def fetch_port_st_lucie_market_data(
    start_date: str = "2022-01-01", 
    end_date: str = None,
    live_current_price: float = None
) -> pd.DataFrame:
    """
    Fetches market data tailored to Port St. Lucie, FL & PADD 1C South Atlantic region
    and dynamically calibrates the retail series to match live pump prices.
    """
    if live_current_price is None:
        live_current_price = fetch_live_metro_retail_price("Port_St_Lucie_FL")["price"]

    if end_date is None:
        end_date = datetime.now().strftime("%Y-%m-%d")

    logger.info(f"Fetching market data for Port St. Lucie, FL region (Live Pump Price Anchor: ${live_current_price:.2f}/gal)...")
    
    from src.data_ingestion import fetch_market_data
    from src.eia_retail_feed import attach_retail_history_column, get_regional_retail_history
    base_df = fetch_market_data(start_date=start_date, end_date=end_date)
    if base_df is None or base_df.empty or 'gasoline_rbob' not in base_df.columns:
        return _generate_synthetic_port_st_lucie_data(start_date, end_date, live_current_price)
        
    market_df = base_df.copy()
    # Authentic regional retail history via EIA Florida / PADD 1C survey (Issues #607, #608, #732)
    attach_retail_history_column(
        market_df,
        'port_st_lucie_retail_gasoline',
        get_regional_retail_history("Port_St_Lucie_FL", market_df['date'], live_current_price),
    )
    market_df['brent_crude_per_gal'] = market_df['brent_crude'] / 42.0
    market_df['port_st_lucie_rack_crack_spread'] = market_df['port_st_lucie_retail_gasoline'] - market_df['brent_crude_per_gal']
    
    return market_df


def _generate_synthetic_port_st_lucie_data(start_date: str, end_date: str, live_current_price: float = 4.145) -> pd.DataFrame:
    """
    Generates synthetic time series for Port St. Lucie, FL when offline or yfinance fails.
    """
    dates = pd.date_range(start=start_date, end=end_date, freq='B')
    np.random.seed(42)
    n = len(dates)
    
    brent_crude = 78.0 + np.cumsum(np.random.normal(0, 1.1, n))
    wti_crude = brent_crude - 4.0 + np.random.normal(0, 0.4, n)
    rbob = (brent_crude / 42.0) * 1.28 + np.cumsum(np.random.normal(0, 0.022, n))
    dynamic_margin = live_current_price - rbob[-1]
    margin_fluctuations = 0.10 * np.sin(np.linspace(0, 4 * np.pi, n)) + np.random.normal(0, 0.02, n)
    margin_fluctuations -= margin_fluctuations[-1]
    psl_retail = rbob + dynamic_margin + margin_fluctuations
    
    return pd.DataFrame({
        'date': dates,
        'gasoline_rbob': np.maximum(rbob, 1.50),
        'wti_crude': np.maximum(wti_crude, 40.0),
        'brent_crude': np.maximum(brent_crude, 45.0),
        'port_st_lucie_retail_gasoline': np.maximum(psl_retail, 2.00),
        'brent_crude_per_gal': brent_crude / 42.0,
        'port_st_lucie_rack_crack_spread': psl_retail - (brent_crude / 42.0)
    })


def get_port_st_lucie_regional_events() -> pd.DataFrame:
    """
    Merges full macro LLM event logs (Finlight.me news, Executive Social Media, Maritime, Key Movers)
    with PADD 1C Port Everglades waterborne barge offloading, Florida State Motor Fuel Tax ($0.384/gal),
    Atlantic hurricane landfalls, and localized St. Lucie County (FLZ147) NOAA Weather.
    """
    # 1. Fetch Master Macro Event Dataset
    macro_events_df = get_historical_event_dataset()

    # 2. Port St. Lucie, FL & PADD 1C Regional Logistics, Waterborne Tanker & Hurricane Disruption Dataset
    psl_events = [
        {"date": "2022-09-28", "headline": "Hurricane Ian forces emergency port closures at Port Everglades and Tampa marine oil terminals, disrupting Treasure Coast tank truck supply.", "category": "Port Everglades Marine Closure"},
        {"date": "2023-04-13", "headline": "Historic 25-inch flash deluge floods Fort Lauderdale & Port Everglades fuel loading racks, halting tank truck dispatches to Port St. Lucie.", "category": "Port Everglades Deluge Outage"},
        {"date": "2023-10-01", "headline": "Florida annual motor fuel tax holiday expires, reinstating state excise tax of $0.253/gal ($0.384/gal total St. Lucie tax burden).", "category": "Policy/FL Gas Tax"},
        {"date": "2024-08-05", "headline": "Hurricane Debby marine storm surge bottlenecks Straits of Florida barge transit lanes to Port Canaveral petroleum terminals.", "category": "Marine Barge Transit Bottleneck"},
        {"date": "2024-10-09", "headline": "Hurricane Milton landfall shuts Port Canaveral berths, triggering acute retail panic buying along I-95 & Florida Turnpike corridors.", "category": "Port Canaveral Hurricane Shutdown"},
        {"date": "2025-02-15", "headline": "Peak South Florida winter tourist driving season surges regional gasoline demand across St. Lucie County retail hubs.", "category": "Tourist Driving Season Spike"}
    ]
    
    regional_df = pd.DataFrame(psl_events)
    regional_df['date'] = pd.to_datetime(regional_df['date'])
    
    # 3. Merge Localized NOAA Weather Alerts for St. Lucie County FL (FLZ147 / Zip 34952)
    noaa_psl_df = get_port_st_lucie_weather_dataset()
    frames = [macro_events_df, regional_df]
    
    if not noaa_psl_df.empty:
        noaa_psl_df['category'] = "NOAA Weather St. Lucie County (FLZ147)"
        frames.append(noaa_psl_df)

    # 4. Ingest Live USGS Water Data Telemetry (Issue #56)
    try:
        from src.usgs_water_feed import USGSWaterFeedConnector
        water_connector = USGSWaterFeedConnector()
        water_telemetry = water_connector.fetch_live_water_telemetry(cluster="gulf_coast")
        indices = water_telemetry.get("indices", {})
        if indices.get("gulf_marine_departure_risk_index", 0.0) >= 0.40:
            gulf_risk = indices.get("gulf_marine_departure_risk_index", 0.0)
            frames.append(pd.DataFrame([{
                "date": pd.to_datetime(datetime.now().strftime("%Y-%m-%d")),
                "headline": f"USGS Gulf Coast water telemetry indicates severe marine departure disruption (Departure Risk: {gulf_risk:.2f}); waterborne tank barge deliveries to Port Everglades & Port Canaveral throttled.",
                "category": "Gulf Waterborne Delay"
            }]))
    except Exception as e:
        logger.warning(f"Could not load live USGS water telemetry for Port St. Lucie: {e}")
        
    # Ingest Live Regional Intraday Anomalies (Issue #283)
    try:
        from src.data_ingestion import load_live_regional_intraday_events
        intraday_psl_df = load_live_regional_intraday_events("Port_St_Lucie")
        if not intraday_psl_df.empty:
            frames.append(intraday_psl_df)
    except Exception as e:
        logger.debug(f"Could not load live regional intraday events for Port St. Lucie: {e}")

    combined_df = pd.concat(frames, ignore_index=True)
    combined_df['date'] = pd.to_datetime(combined_df['date'])
    return combined_df.sort_values('date').reset_index(drop=True)

