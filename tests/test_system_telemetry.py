"""
Unit tests for System Telemetry & API Quota Protection Engine (Issues #107 & #108).
"""

import os
import unittest
from fastapi.testclient import TestClient
from src.api_server import app
from src.telemetry import (
    get_current_environment,
    calculate_llm_cost,
    log_llm_usage,
    log_agent_memory_op,
    get_all_quota_statuses,
    format_prometheus_metrics,
    is_api_call_suppressed_for_environment
)

class TestSystemTelemetry(unittest.TestCase):

    def setUp(self):
        os.environ["TESTING"] = "1"
        self.client = TestClient(app)

    def test_environment_detection_default_dev(self):
        """Verify environment defaults to 'dev' when MIDGLEY_ENV is unset."""
        if "MIDGLEY_ENV" in os.environ:
            del os.environ["MIDGLEY_ENV"]
        if "GITHUB_ACTIONS" in os.environ:
            del os.environ["GITHUB_ACTIONS"]
            
        self.assertEqual(get_current_environment(), "dev")

    def test_environment_detection_prod_override(self):
        """Verify MIDGLEY_ENV=prod resolves to 'prod'."""
        os.environ["MIDGLEY_ENV"] = "prod"
        self.assertEqual(get_current_environment(), "prod")
        del os.environ["MIDGLEY_ENV"]

    def test_llm_cost_calculation(self):
        """Verify LLM cost estimation logic per 1M tokens."""
        cost_gemini_38 = calculate_llm_cost("gemini-3.8-flash", prompt_tokens=100_000, completion_tokens=100_000)
        # (0.1M * 0.75) + (0.1M * 3.75) = 0.075 + 0.375 = 0.45
        self.assertAlmostEqual(cost_gemini_38, 0.45, places=4)

        cost_gemini_legacy = calculate_llm_cost("gemini-2.5-flash", prompt_tokens=100_000, completion_tokens=100_000)
        # (0.1M * 0.075) + (0.1M * 0.30) = 0.0075 + 0.03 = 0.0375
        self.assertAlmostEqual(cost_gemini_legacy, 0.0375, places=4)

        cost_gpt = calculate_llm_cost("gpt-4o-mini", prompt_tokens=1_000_000, completion_tokens=1_000_000)
        # (1M * 0.15) + (1M * 0.60) = 0.75
        self.assertAlmostEqual(cost_gpt, 0.75, places=4)

    def test_telemetry_logging_persistence_test_mode(self):
        """Verify log_llm_usage respects testing suppression or persistence flags."""
        os.environ["TEST_TELEMETRY_PERSIST"] = "1"
        res = log_llm_usage("google", "gemini-3.8-flash", prompt_tokens=150, completion_tokens=50, environment="dev")
        self.assertIn("total_tokens", res)
        self.assertEqual(res["total_tokens"], 200)
        del os.environ["TEST_TELEMETRY_PERSIST"]

    def test_get_all_quota_statuses(self):
        """Verify get_all_quota_statuses returns finlight, oilpriceapi, alpha_vantage, and gemini keys."""
        quotas = get_all_quota_statuses()
        self.assertIn("finlight", quotas)
        self.assertIn("oilpriceapi", quotas)
        self.assertIn("alpha_vantage", quotas)
        self.assertIn("gemini_llm", quotas)

    def test_agent_memory_telemetry_logging(self):
        """Verify log_agent_memory_op records retain, recall, and reflect metrics."""
        os.environ["TEST_TELEMETRY_PERSIST"] = "1"
        res = log_agent_memory_op(operation="retain", backend="hindsight_cloud", status="success", latency_ms=15.4, environment="dev")
        self.assertEqual(res["operation"], "retain")
        self.assertEqual(res["backend"], "hindsight_cloud")
        self.assertEqual(res["latency_ms"], 15.4)

        res_recall = log_agent_memory_op(operation="recall", backend="sqlite_fts5", status="success", latency_ms=2.1, environment="dev")
        self.assertEqual(res_recall["operation"], "recall")
        self.assertEqual(res_recall["backend"], "sqlite_fts5")
        del os.environ["TEST_TELEMETRY_PERSIST"]

    def test_format_prometheus_metrics(self):
        """Verify format_prometheus_metrics generates valid Prometheus text feed with memory metrics."""
        metrics_text = format_prometheus_metrics(environment="dev")
        self.assertIn("llm_tokens_consumed_total", metrics_text)
        self.assertIn("llm_estimated_cost_usd_total", metrics_text)
        self.assertIn('model="gemini-3.8-flash"', metrics_text)
        self.assertIn("api_quota_remaining_ratio", metrics_text)
        self.assertIn("agent_memory_operations_total", metrics_text)
        self.assertIn("agent_memory_backend_calls_total", metrics_text)
        self.assertIn('environment="dev"', metrics_text)

    def test_api_call_suppression(self):
        """Verify API call suppression rule when TESTING=1."""
        os.environ["TESTING"] = "1"
        self.assertTrue(is_api_call_suppressed_for_environment("finlight"))

    def test_api_server_prometheus_metrics_endpoint(self):
        """Verify GET /metrics endpoint returns 200 text/plain Prometheus feed."""
        res = self.client.get("/metrics?environment=dev")
        self.assertEqual(res.status_code, 200)
        self.assertIn("llm_tokens_consumed_total", res.text)
        self.assertIn("agent_memory_operations_total", res.text)
        self.assertIn('environment="dev"', res.text)

    def test_generate_telemetry_page(self):
        """Verify generate_telemetry_page generates HTML containing Hindsight, Connector, and Fallback sections (Issue #237)."""
        from src.dashboard_generator import generate_telemetry_page, TELEMETRY_PATH, TELEMETRY_SUB_PATH
        generate_telemetry_page()
        self.assertTrue(os.path.exists(TELEMETRY_PATH))
        self.assertTrue(os.path.exists(TELEMETRY_SUB_PATH))

        with open(TELEMETRY_PATH, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("Vectorize Hindsight Episodic Memory", content)
        self.assertIn("Data Connector Performance &amp; Freshness Audit", content.replace("&", "&amp;"))
        self.assertIn("Zero-Cost Fallback &amp; Cumulative Token Savings", content.replace("&", "&amp;"))
        self.assertIn("API Provider Quota Ledgers", content)

    def test_generate_telemetry_page_zero_paired_quant_renders_na(self):
        """Verify telemetry page renders N/A (0 paired) cleanly when all quant baselines are missing (Issue #884)."""
        from unittest.mock import patch
        import numpy as np
        import pandas as pd
        from src.dashboard_generator import generate_telemetry_page, TELEMETRY_PATH

        dates = pd.date_range("2026-11-01", periods=15, freq="D")
        zero_quant_df = pd.DataFrame({
            "log_timestamp": [d.strftime("%Y-%m-%d 04:00:00") for d in dates],
            "forecast_target_date": [d.strftime("%Y-%m-%d") for d in dates],
            "region": ["Tulsa_OK"] * len(dates),
            "current_base_price": [3.10] * len(dates),
            "predicted_5d_price": [3.14] * len(dates),
            "actual_5d_price": [3.15] * len(dates),
            "quant_baseline_5d_price": [np.nan] * len(dates),
            "directional_hit": [1.0] * len(dates),
            "run_type": ["LIVE_PROSPECTIVE"] * len(dates),
            "is_retroactive_backtest": [False] * len(dates),
        })

        with patch("src.learning_tracker.load_prediction_dataset", return_value=zero_quant_df):
            generate_telemetry_page()

        with open(TELEMETRY_PATH, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("(0 paired)", content)
        self.assertIn("N/A", content)
        self.assertIn("Firecrawl.dev Web Scraper", content)
        self.assertIn("zipMap", content)

if __name__ == '__main__':
    unittest.main()

