"""
Unit tests for RESTful API Server Gateway (src/api_server.py)
Verifies GET /health, GET /api/v1/prices/live, GET /api/v1/forecast/predict,
GET /api/v1/combined, POST /api/v1/forecast/simulate, and /.well-known/ai-plugin.json.
"""

import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient

from src.api_server import app


import os

class TestAPIServer(unittest.TestCase):

    def setUp(self):
        os.environ["TESTING"] = "1"
        self.client = TestClient(app)

    def test_health_check(self):
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "online")
        self.assertIn("Midgley", data["system"])

    def test_get_live_prices(self):
        res = self.client.get("/api/v1/prices/live?locale=oakland")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["locale"]["code"], "oakland")
        self.assertGreater(data["price_per_gal"], 0.0)
        self.assertEqual(data["carb_tax_regulatory_burden_per_gal"], 0.953)

    def test_get_live_prices_zip_code(self):
        res = self.client.get("/api/v1/prices/live?zip_code=74103")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["zip_code"], "74103")

    def test_get_forecast(self):
        res = self.client.get("/api/v1/forecast/predict?locale=tulsa&days=5")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        fc = data["forecast"]
        self.assertTrue(fc["model_version"].startswith("v1."))
        self.assertEqual(fc["forecast_horizon_days"], 5)
        self.assertGreater(fc["predicted_price_per_gal"], 0.0)
        self.assertTrue(any(d in fc["projected_direction"] for d in ["UP", "DOWN", "FLAT"]))
        self.assertIn("feature_attributions", fc)
        self.assertIn("driver_breakdown", fc)
        self.assertIn("summary_text", fc["driver_breakdown"])
        self.assertEqual(len(fc["feature_attributions"]), 6)

    def test_get_combined(self):
        res = self.client.get("/api/v1/combined?locale=cincinnati")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("live_lookup", data)
        self.assertIn("forecast", data)
        self.assertIn("key_drivers", data)
        self.assertIn("driver_breakdown", data)
        self.assertIn("summary_text", data["driver_breakdown"])
        self.assertEqual(len(data["key_drivers"]), 6)

    def test_get_rbob_wholesale(self):
        res = self.client.get("/api/v1/rbob")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertTrue(data["timestamp"].endswith("Z"))
        self.assertEqual(data["locale"]["code"], "national")
        self.assertEqual(data["locale"]["region_id"], "National")
        self.assertEqual(data["locale"]["name"], "National Wholesale RBOB Futures")
        self.assertEqual(data["live_lookup"]["source"], "NYMEX RBOB Front-Month Futures")
        self.assertEqual(data["live_lookup"]["provenance"]["granularity"], "NATIONAL_WHOLESALE")
        self.assertFalse(data["live_lookup"]["provenance"]["is_fallback_granularity"])
        self.assertTrue(data["live_lookup"]["provenance"]["timestamp"].endswith("Z"))
        fc = data["forecast"]
        self.assertEqual(fc["forecast_horizon_days"], 5)
        self.assertEqual(fc["current_base_price"], data["live_lookup"]["current_price_per_gal"])
        for d_idx in range(1, 6):
            self.assertIn(f"day_{d_idx}_price", fc)
        self.assertIn("feature_attributions", fc)
        self.assertIn("futures_commodity", fc["feature_attributions"])
        self.assertIn("refining_crack_margin", fc["feature_attributions"])

    def test_get_greenville_forecast(self):
        res = self.client.get("/api/v1/combined?locale=greenville")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["locale"]["region_id"], "Greenville_NC")
        self.assertEqual(data["locale"]["padd_region"], "PADD 1C South Atlantic")

    def test_get_charlotte_forecast(self):
        res = self.client.get("/api/v1/combined?locale=charlotte")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["locale"]["region_id"], "Charlotte_NC")
        self.assertEqual(data["locale"]["padd_region"], "PADD 1C South Atlantic")

    def test_get_port_st_lucie_forecast(self):
        res = self.client.get("/api/v1/combined?locale=port_st_lucie")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["locale"]["region_id"], "Port_St_Lucie_FL")
        self.assertEqual(data["locale"]["padd_region"], "PADD 1C South Atlantic")

    def test_post_simulate(self):
        payload = {
            "scenario_id": "hormuz_blockade",
            "locale": "oakland"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["scenario"]["id"], "hormuz_blockade")
        sim = data["simulation"]
        self.assertGreater(sim["simulated_price_per_gal"], sim["baseline_price_per_gal"])

    def test_post_simulate_chicago_whiting(self):
        payload = {
            "scenario_id": "whiting_refinery_outage",
            "locale": "chicago"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["scenario"]["id"], "whiting_refinery_outage")
        sim = data["simulation"]
        self.assertEqual(sim["target_locale"], "Chicago_IL")
        self.assertGreater(sim["simulated_price_per_gal"], sim["baseline_price_per_gal"])

    def test_post_simulate_houston_hurricane(self):
        payload = {
            "scenario_id": "gulf_hurricane_shut_in",
            "locale": "houston"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["scenario"]["id"], "gulf_hurricane_shut_in")
        sim = data["simulation"]
        self.assertEqual(sim["target_locale"], "Houston_TX")
        self.assertGreater(sim["simulated_price_per_gal"], sim["baseline_price_per_gal"])

    def test_post_simulate_los_angeles_el_segundo(self):
        payload = {
            "scenario_id": "socal_refinery_fccu_outage",
            "locale": "los_angeles"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["scenario"]["id"], "socal_refinery_fccu_outage")
        sim = data["simulation"]
        self.assertEqual(sim["target_locale"], "Los_Angeles_CA")
        self.assertGreater(sim["simulated_price_per_gal"], sim["baseline_price_per_gal"])

    def test_get_denver_forecast(self):
        res = self.client.get("/api/v1/combined?locale=denver")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["locale"]["region_id"], "Denver_CO")
        self.assertEqual(data["locale"]["padd_region"], "PADD 4 Rocky Mountain")

    def test_post_simulate_denver_suncor(self):
        payload = {
            "scenario_id": "suncor_commerce_city_freeze_outage",
            "locale": "denver"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["scenario"]["id"], "suncor_commerce_city_freeze_outage")
        sim = data["simulation"]
        self.assertEqual(sim["target_locale"], "Denver_CO")
        self.assertGreater(sim["simulated_price_per_gal"], sim["baseline_price_per_gal"])

    def test_get_new_york_forecast(self):
        res = self.client.get("/api/v1/combined?locale=new_york")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["locale"]["region_id"], "New_York_NY")
        self.assertEqual(data["locale"]["padd_region"], "PADD 1B Central Atlantic")

    def test_post_simulate_new_york_buckeye(self):
        payload = {
            "scenario_id": "buckeye_pipeline_linden_disruption",
            "locale": "new_york"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["scenario"]["id"], "buckeye_pipeline_linden_disruption")
        sim = data["simulation"]
        self.assertEqual(sim["target_locale"], "New_York_NY")
        self.assertGreater(sim["simulated_price_per_gal"], sim["baseline_price_per_gal"])

    def test_post_simulate_invalid_id(self):
        payload = {
            "scenario_id": "invalid_scenario_xyz",
            "locale": "oakland"
        }
        res = self.client.post("/api/v1/forecast/simulate", json=payload)
        self.assertEqual(res.status_code, 404)

    def test_ai_plugin_manifest(self):
        res = self.client.get("/.well-known/ai-plugin.json")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["schema_version"], "v1")
        self.assertEqual(data["name_for_human"], "Midgley Gas Price Intelligence")

    def test_post_webhook_hmac_verification(self):
        import hmac
        import hashlib
        import json
        from unittest.mock import patch

        secret = "test_secret_key_123"
        payload = {"headline": "Canada Announces Retaliatory Tariffs as Trade War Escalates", "url": "https://news.google.com/articles/123", "source": "Test_Runner"}
        body_bytes = json.dumps(payload).encode("utf-8")
        valid_sig = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()

        with patch.dict("os.environ", {"MIDGLEY_WEBHOOK_SECRET": secret}):
            # Test 1: Valid signature -> 200 OK
            res_valid = self.client.post(
                "/api/v1/events/webhook",
                content=body_bytes,
                headers={"Content-Type": "application/json", "X-Midgley-Signature": valid_sig}
            )
            self.assertEqual(res_valid.status_code, 200)

            # Test 2: Invalid signature -> 401 Unauthorized
            res_invalid = self.client.post(
                "/api/v1/events/webhook",
                content=body_bytes,
                headers={"Content-Type": "application/json", "X-Midgley-Signature": "bad_signature"}
            )
            self.assertEqual(res_invalid.status_code, 401)

            # Test 3: Missing signature header -> 401 Unauthorized
            res_missing = self.client.post(
                "/api/v1/events/webhook",
                content=body_bytes,
                headers={"Content-Type": "application/json"}
            )
            self.assertEqual(res_missing.status_code, 401)

    def test_post_webhook_flexible_payload_aliases(self):
        import hmac
        import hashlib
        import json
        from unittest.mock import patch

        secret = "test_secret_key_123"
        payload_alias = {
            "title": "Colonial Pipeline Halts Line 1 Intake at Selma Terminal",
            "link": "https://news.google.com/articles/456",
            "origin": "Test_Zapier_Applet"
        }
        body_bytes = json.dumps(payload_alias).encode("utf-8")
        valid_sig = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()

        with patch.dict("os.environ", {"MIDGLEY_WEBHOOK_SECRET": secret}):
            res = self.client.post(
                "/api/v1/events/webhook",
                content=body_bytes,
                headers={"Content-Type": "application/json", "X-Midgley-Signature": valid_sig}
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["status"], "success")
            self.assertEqual(data["result"]["headline"], "Colonial Pipeline Halts Line 1 Intake at Selma Terminal")
            self.assertEqual(data["result"]["url"], "https://news.google.com/articles/456")
            self.assertEqual(data["result"]["source"], "Test_Zapier_Applet")
            self.assertIn("Greenville", data["result"]["target_locales"])
            self.assertIn("Charlotte", data["result"]["target_locales"])

    def test_get_forecast_scoreboard(self):
        res = self.client.get("/api/v1/forecast/scoreboard?locale=tulsa&window=30&horizon=5")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("summary", data)
        self.assertIn("horizon_breakdown", data)
        self.assertIn("regional_breakdown", data)
        self.assertIn("recent_evaluations", data)
        self.assertEqual(data["filters"]["window_days"], "30")
        self.assertEqual(data["filters"]["horizon"], "5")

        sum_data = data["summary"]
        self.assertIn("mae_dollars", sum_data)
        self.assertIn("rmse_dollars", sum_data)
        self.assertIn("directional_hit_rate_pct", sum_data)
        self.assertIn("model_uplift_mae_pct", sum_data)
        self.assertEqual(sum_data.get("horizon_filter"), 5)

        # Verify horizon_breakdown structure
        self.assertIsInstance(data["horizon_breakdown"], list)
        self.assertEqual(len(data["horizon_breakdown"]), 5)
        self.assertEqual(data["horizon_breakdown"][0]["horizon_days"], 1)
        self.assertEqual(data["horizon_breakdown"][4]["horizon_days"], 5)

    def test_get_ipasis_security_telemetry_endpoint(self):
        res = self.client.get("/api/v1/security/ip-status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("ipasis_telemetry", data)
        self.assertIn("daily_requests_used", data["ipasis_telemetry"])
        self.assertIn("daily_allowance", data["ipasis_telemetry"])

    @patch("src.ipasis_security.IPASISSecurityVerifier.check_ip_reputation")
    def test_post_webhook_blocked_tor_ip(self, mock_check_ip):
        import json

        mock_check_ip.return_value = {
            "ip": "87.118.116.103",
            "is_blocked": True,
            "reason": "High-Risk Tor/Abuse Origin",
            "privacy": {"Tor": True, "Proxy": False, "VPN": True, "Abuse": True},
            "provider": "IPASIS"
        }

        payload = {"headline": "Tor Exit Node Webhook Injection Attack", "url": "https://example.com/bad"}
        body_bytes = json.dumps(payload).encode("utf-8")

        res = self.client.post(
            "/api/v1/events/webhook",
            content=body_bytes,
            headers={"Content-Type": "application/json", "X-Forwarded-For": "87.118.116.103"}
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn("IPASIS security filter", res.json()["detail"])

    def test_unauthenticated_request_fails(self):
        """Verifies that requests without API key return 401 Unauthorized when TESTING mode is off."""
        with patch.dict(os.environ, {"TESTING": "0"}):
            res = self.client.get("/api/v1/prices/live?locale=tulsa")
            self.assertEqual(res.status_code, 401)
            self.assertIn("Unauthorized", res.json()["detail"])

    def test_authenticated_request_success(self):
        """Verifies that requests with a valid API key header return 200 OK."""
        from src.key_manager import global_key_manager
        key_res = global_key_manager.create_key(user_id="test_runner_user", tier="privileged")
        token = key_res["token"]

        with patch.dict(os.environ, {"TESTING": "0"}):
            res = self.client.get(
                "/api/v1/prices/live?locale=tulsa",
                headers={"X-API-Key": token}
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["status"], "success")

    def test_admin_api_unauthorized_without_secret(self):
        """Verifies Method B admin key endpoint rejects requests without X-Admin-Secret header."""
        res = self.client.post("/api/v1/admin/keys", json={"user_id": "test_user"})
        self.assertEqual(res.status_code, 401)
        self.assertIn("X-Admin-Secret", res.json()["detail"])

    def test_admin_api_key_provisioning_method_b(self):
        """Verifies Method B admin endpoints allow key creation, listing, and revocation with valid configured secret."""
        admin_secret = "test_custom_admin_secret_12345"
        with patch.dict(os.environ, {"MIDGLEY_ADMIN_SECRET": admin_secret}):
            headers = {"X-Admin-Secret": admin_secret}

            # 1. Create key via Method B
            res = self.client.post(
                "/api/v1/admin/keys",
                json={"user_id": "method_b_user", "tier": "privileged", "rate_limit_rpm": 30, "environment": "dev"},
                headers=headers
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["status"], "success")
            key_data = data["key_data"]
            self.assertEqual(key_data["user_id"], "method_b_user")
            self.assertEqual(key_data["tier"], "privileged")
            prefix = key_data["key_prefix"]

            # 2. List keys via Method B
            res_list = self.client.get("/api/v1/admin/keys", headers=headers)
            self.assertEqual(res_list.status_code, 200)
            self.assertGreater(res_list.json()["total_keys"], 0)

            # 3. Revoke key via Method B
            res_del = self.client.delete(f"/api/v1/admin/keys/{prefix}", headers=headers)
            self.assertEqual(res_del.status_code, 200)
            self.assertEqual(res_del.json()["status"], "success")

    def test_admin_secret_fails_closed_when_unconfigured(self):
        """Verifies admin endpoints fail closed (401) when MIDGLEY_ADMIN_SECRET is unset or empty (Issue #341)."""
        env_without_secret = os.environ.copy()
        env_without_secret.pop("MIDGLEY_ADMIN_SECRET", None)

        with patch.dict(os.environ, env_without_secret, clear=True):
            # Test with former hardcoded fallback secret
            res = self.client.post(
                "/api/v1/admin/keys",
                json={"user_id": "attacker"},
                headers={"X-Admin-Secret": "midgley_dev_admin_secret_2026"}
            )
            self.assertEqual(res.status_code, 401)

            # Test with empty secret in env
            with patch.dict(os.environ, {"MIDGLEY_ADMIN_SECRET": ""}):
                res_empty = self.client.post(
                    "/api/v1/admin/keys",
                    json={"user_id": "attacker"},
                    headers={"X-Admin-Secret": "any_secret"}
                )
                self.assertEqual(res_empty.status_code, 401)

    def test_global_api_key_middleware_enforcement(self):
        """Verifies global middleware enforces MIDGLEY_API_KEY on protected routes while exempting public routes (Issue #344)."""
        valid_api_key = "midgley_global_secret_key_999"
        with patch.dict(os.environ, {"MIDGLEY_API_KEY": valid_api_key, "TESTING": "0"}):
            # Protected endpoint without API key should return 401
            res_unauth = self.client.get("/api/v1/forecast/predict?locale=tulsa")
            self.assertEqual(res_unauth.status_code, 401)
            self.assertEqual(res_unauth.json()["error"], "Unauthorized")

            # Protected endpoint with invalid key should return 401
            res_bad = self.client.get(
                "/api/v1/forecast/predict?locale=tulsa",
                headers={"X-API-Key": "wrong_key"}
            )
            self.assertEqual(res_bad.status_code, 401)

            # Protected endpoint with valid Bearer token should succeed
            res_bearer = self.client.get(
                "/api/v1/prices/live?locale=tulsa",
                headers={"Authorization": f"Bearer {valid_api_key}"}
            )
            self.assertEqual(res_bearer.status_code, 200)

            # Protected endpoint with valid X-API-Key header should succeed
            res_header = self.client.get(
                "/api/v1/prices/live?locale=tulsa",
                headers={"X-API-Key": valid_api_key}
            )
            self.assertEqual(res_header.status_code, 200)

            # Truly public endpoints must remain accessible without API key
            res_health = self.client.get("/health")
            self.assertEqual(res_health.status_code, 200)

            res_root = self.client.get("/")
            self.assertEqual(res_root.status_code, 200)

    def test_get_system_cache_status(self):
        """Verifies GET /api/v1/system/cache-status returns cache stats and requires admin auth for active probes."""
        res = self.client.get("/api/v1/system/cache-status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("cache_stats", data)
        self.assertIsNone(data["probes"])

        # With active probe flag in non-test mode without admin header -> 401
        with patch.dict(os.environ, {"TESTING": "0", "MIDGLEY_ADMIN_SECRET": "admin_probe_secret"}):
            res_unauth = self.client.get("/api/v1/system/cache-status?probe=true")
            self.assertEqual(res_unauth.status_code, 401)

            # With active probe flag and valid admin header -> 200
            res_auth = self.client.get(
                "/api/v1/system/cache-status?probe=true",
                headers={"X-Admin-Secret": "admin_probe_secret"}
            )
            self.assertEqual(res_auth.status_code, 200)
            probe_data = res_auth.json()
            self.assertIsNotNone(probe_data["probes"])
            self.assertIn("local_sqlite", probe_data["probes"])
            self.assertIn("turso", probe_data["probes"])
            self.assertIn("cloudflare", probe_data["probes"])

    def test_tier_enforcement_basic_vs_privileged(self):
        """Verifies basic tier keys are rejected with 403 on LLM simulation, graph ingest, and arena submit (Issue #437)."""
        from src.key_manager import global_key_manager
        basic_key_dict = global_key_manager.create_key(user_id="bob", tier="basic", environment="dev")
        basic_token = basic_key_dict["token"]

        priv_key_dict = global_key_manager.create_key(user_id="alice", tier="privileged", environment="dev")
        priv_token = priv_key_dict["token"]

        with patch.dict(os.environ, {"TESTING": "0"}):
            # 1. POST /api/v1/forecast/simulate with custom_headline -> Basic should 403, Privileged should 200
            res_basic_sim = self.client.post(
                "/api/v1/forecast/simulate",
                json={"scenario_id": "hormuz_blockade", "custom_headline": "Oil tanker blocked in Hormuz"},
                headers={"X-API-Key": basic_token}
            )
            self.assertEqual(res_basic_sim.status_code, 403)

            res_priv_sim = self.client.post(
                "/api/v1/forecast/simulate",
                json={"scenario_id": "hormuz_blockade", "custom_headline": "Oil tanker blocked in Hormuz"},
                headers={"X-API-Key": priv_token}
            )
            self.assertEqual(res_priv_sim.status_code, 200)

            # 2. POST /api/v1/connectors/headline-arena/submit -> Basic 403, Privileged 200
            arena_payload = {
                "asset": "RB",
                "open_price": 2.50,
                "p50": 2.55,
                "p10": 2.45,
                "p90": 2.65,
                "live_in_dev": False
            }
            res_basic_arena = self.client.post(
                "/api/v1/connectors/headline-arena/submit",
                json=arena_payload,
                headers={"X-API-Key": basic_token}
            )
            self.assertEqual(res_basic_arena.status_code, 403)

            res_priv_arena = self.client.post(
                "/api/v1/connectors/headline-arena/submit",
                json=arena_payload,
                headers={"X-API-Key": priv_token}
            )
            self.assertEqual(res_priv_arena.status_code, 200)

            # 3. POST /api/v1/graph/ingest -> Basic 403, Privileged 200
            graph_payload = {
                "headline": "New refining capacity comes online",
                "supply_disruption": 0.2
            }
            res_basic_graph = self.client.post(
                "/api/v1/graph/ingest",
                json=graph_payload,
                headers={"X-API-Key": basic_token}
            )
            self.assertEqual(res_basic_graph.status_code, 403)

            res_priv_graph = self.client.post(
                "/api/v1/graph/ingest",
                json=graph_payload,
                headers={"X-API-Key": priv_token}
            )
            self.assertEqual(res_priv_graph.status_code, 200)

    def test_webhook_timestamp_replay_protection(self):
        """Verifies webhook requests reject expired or replayed timestamps outside 5-minute freshness window (Issue #437)."""
        import time
        import hmac
        import hashlib

        secret = "super_test_webhook_secret_999"
        raw_body = b'{"headline": "Breaking energy crisis news"}'
        current_ts = int(time.time())
        expired_ts = current_ts - 600 # 10 minutes ago (> 300s window)

        # Fresh signature: hmac(f"{current_ts}." + raw_body)
        fresh_payload = f"{current_ts}.".encode("utf-8") + raw_body
        fresh_sig = hmac.new(secret.encode("utf-8"), fresh_payload, hashlib.sha256).hexdigest()

        # Expired signature
        expired_payload = f"{expired_ts}.".encode("utf-8") + raw_body
        expired_sig = hmac.new(secret.encode("utf-8"), expired_payload, hashlib.sha256).hexdigest()

        with patch.dict(os.environ, {"MIDGLEY_WEBHOOK_SECRET": secret, "MIDGLEY_ENV": "prod", "TESTING": "0"}):
            # Expired timestamp should be rejected with 401
            res_expired = self.client.post(
                "/api/v1/events/webhook",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Midgley-Signature": expired_sig,
                    "X-Signature-Timestamp": str(expired_ts)
                }
            )
            self.assertEqual(res_expired.status_code, 401)

            # Fresh timestamp should pass
            res_fresh = self.client.post(
                "/api/v1/events/webhook",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Midgley-Signature": fresh_sig,
                    "X-Signature-Timestamp": str(current_ts)
                }
            )
            self.assertEqual(res_fresh.status_code, 200)


if __name__ == "__main__":
    unittest.main()


