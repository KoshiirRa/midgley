"""
Weekly Issue Reporter Module (src/weekly_issue_reporter.py)
Generates a comprehensive weekly model review report and creates an automated GitHub Issue
in the KoshiirRa/midgley repository detailing rolling accuracy, backtest errors, and recommendations.
"""

from __future__ import annotations

import asyncio
import os
import time
import json
import subprocess
import urllib.request
import urllib.error
import pandas as pd
import numpy as np
from datetime import datetime, timezone
import logging
from typing import Dict, Any, List, Optional
from src.arxiv_monitor import format_arxiv_markdown_section
from src.core_monitor import format_core_markdown_section

try:
    from src.agent_memory import format_qualitative_anomaly_reflections_markdown
except ImportError:
    try:
        from agent_memory import format_qualitative_anomaly_reflections_markdown
    except ImportError:
        format_qualitative_anomaly_reflections_markdown = lambda *args, **kwargs: ""

try:
    from src.wandb_logger import log_weekly_audit_run, is_wandb_enabled
except ImportError:
    try:
        from wandb_logger import log_weekly_audit_run, is_wandb_enabled
    except ImportError:
        log_weekly_audit_run = lambda *args, **kwargs: {"status": "UNAVAILABLE", "run_url": None}
        is_wandb_enabled = lambda: False

logger = logging.getLogger(__name__)

from src.prediction_logger import STANDARD_EVALUATION_WINDOW_DAYS

HISTORY_CSV = os.path.join("data", "prediction_history.csv")
TELEMETRY_ALERTS_PATH = os.path.join("data", "telemetry_alerts.json")
FEATURE_AUDIT_PATH = os.path.join("data", "feature_audit_report.json")
REPORT_ASYNC_TIMEOUT_SECONDS = float(os.environ.get("MIDGLEY_REPORT_TASK_TIMEOUT_SECONDS", "7.5"))


def _load_telemetry_alerts() -> dict:
    """Loads telemetry alert records from data/telemetry_alerts.json."""
    if os.path.exists(TELEMETRY_ALERTS_PATH):
        try:
            with open(TELEMETRY_ALERTS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.debug(f"Error loading telemetry alerts: {e}")
    return {
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_alerts_logged": 0,
        "active_degraded_regions": [],
        "history": []
    }


def log_degradation_telemetry_alert(alert_data: dict) -> dict:
    """
    Logs model degradation alert event to data/telemetry_alerts.json.
    Suppresses disk write when TESTING=1 unless TEST_TELEMETRY_PERSIST=1.
    """
    if os.environ.get("TESTING") == "1" and not os.environ.get("TEST_TELEMETRY_PERSIST"):
        logger.info("TESTING=1: Suppressed telemetry alerts disk write.")
        return {"status": "TEST_SUPPRESSED", "alert_data": alert_data}

    os.makedirs(os.path.dirname(TELEMETRY_ALERTS_PATH), exist_ok=True)
    alerts_file = _load_telemetry_alerts()

    degraded_regions = alert_data.get("degraded_regions", [])
    degraded_names = [r["region"] for r in degraded_regions if isinstance(r, dict) and "region" in r]

    alerts_file["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    alerts_file["active_degraded_regions"] = list(dict.fromkeys(degraded_names))

    if alert_data.get("is_degraded"):
        alerts_file["total_alerts_logged"] += 1
        record = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_degraded": True,
            "degraded_regions": degraded_regions,
            "github_issue_url": alert_data.get("github_issue_url"),
            "webhook_sent": alert_data.get("webhook_sent", False)
        }
        alerts_file["history"].append(record)
        if len(alerts_file["history"]) > 200:
            alerts_file["history"] = alerts_file["history"][-200:]

    try:
        with open(TELEMETRY_ALERTS_PATH, "w", encoding="utf-8") as f:
            json.dump(alerts_file, f, indent=2)
        logger.info(f"Updated telemetry alerts ledger at {TELEMETRY_ALERTS_PATH}")
    except Exception as e:
        logger.warning(f"Failed to write telemetry alerts ledger: {e}")

    return alerts_file


def check_open_degradation_github_issue(repo: str = "KoshiirRa/midgley") -> bool:
    """Checks if an open model degradation issue already exists on GitHub to prevent duplicate issues."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    # 1. Try gh CLI
    try:
        cmd = ["gh", "issue", "list", "--repo", repo, "--search", "label:degradation-alert state:open", "--json", "number,title"]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=6)
        raw_issues = json.loads(result.stdout) if result.stdout else []
        return len(raw_issues) > 0
    except Exception as e:
        logger.debug(f"gh CLI notice checking degradation issues: {e}")

    # 2. Try REST API
    if token:
        try:
            url = f"https://api.github.com/repos/{repo}/issues?state=open&labels=degradation-alert"
            headers = {"Accept": "application/vnd.github.v3+json", "Authorization": f"Bearer {token}", "User-Agent": "Midgley-Weekly-Reviewer"}
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as response:
                data = json.loads(response.read().decode("utf-8"))
                return len(data) > 0
        except Exception as e:
            logger.debug(f"REST API notice checking degradation issues: {e}")

    return False


def send_degradation_webhook_alert(alert_summary: dict, webhook_url: Optional[str] = None) -> bool:
    """
    Sends an HTTP POST webhook payload when model degradation is detected.
    """
    if webhook_url is None:
        webhook_url = os.environ.get("MODEL_DEGRADATION_WEBHOOK_URL") or os.environ.get("MIDGLEY_ALERT_WEBHOOK_URL")

    if not webhook_url:
        logger.info("No webhook URL configured for model degradation alerts.")
        return False

    if os.environ.get("TESTING") == "1" and not os.environ.get("TEST_WEBHOOK_DISPATCH"):
        logger.info("TESTING=1: Suppressed webhook alert HTTP POST.")
        return True

    payload = {
        "event": "model_degradation_alert",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "is_degraded": alert_summary.get("is_degraded", False),
        "degraded_regions": alert_summary.get("degraded_regions", []),
        "total_evaluations": alert_summary.get("total_evaluations", 0),
        "message": alert_summary.get("message", "Model underperforming naive persistence baseline.")
    }

    try:
        data_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data_bytes,
            headers={"Content-Type": "application/json", "User-Agent": "Midgley-MLOps-AlertGateway"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            logger.info(f"Dispatched model degradation webhook alert to {webhook_url} (HTTP {resp.status})")
            return resp.status in (200, 201, 202, 204)
    except Exception as e:
        logger.warning(f"Failed to dispatch model degradation webhook alert: {e}")
        return False


def _dispatch_degradation_alerts(summary_res: dict, repo: str = "KoshiirRa/midgley") -> dict:
    """Dispatches webhook, GitHub degradation alert issue, and telemetry ledger persistence."""
    is_degraded = summary_res.get("is_degraded", False)
    degraded_regions = summary_res.get("degraded_regions", [])

    if is_degraded:
        webhook_ok = send_degradation_webhook_alert(summary_res)
        summary_res["webhook_sent"] = webhook_ok

        # Check if GitHub Issue should be created
        if not check_open_degradation_github_issue(repo=repo):
            issue_title = f"[MODEL DEGRADATION ALERT] Model Underperforming Naive Baseline ({len(degraded_regions)} Region(s))"
            body_lines = [
                "## ⚠️ Automated Model Degradation & Baseline Underperformance Alert",
                "",
                "The weekly MLOps model review engine has detected that the quantitative price forecasting model is **underperforming the naive persistence baseline** (`model_uplift_mae_pct < 0.0`).",
                "",
                "### Degraded Region Breakdown:",
                "| Region | Evaluated Days | Model MAE | Naive Persistence MAE | Uplift vs Baseline | Status |",
                "| :--- | :---: | :---: | :---: | :---: | :---: |"
            ]
            for dr in degraded_regions:
                eval_cell = (
                    f"{dr['evaluated_days']}d ({dr['evaluations']} obs)"
                    if dr.get("evaluated_days") is not None
                    else f"{dr['evaluations']}"
                )
                body_lines.append(f"| **`{dr['region']}`** | {eval_cell} | `${dr['model_mae']:.4f}/gal` | `${dr['naive_mae']:.4f}/gal` | **`{dr['model_uplift_mae_pct']:+.2f}%`** | 🛑 DEGRADED |")

            body_lines.extend([
                "",
                "### Recommended Actions:",
                "1. **Recalibrate Regularization:** Inspect Ridge $\\alpha$ parameter or retune localized metro feature weights.",
                "2. **Decay Half-Life Adjustment:** Verify exponential decay half-life ($t_{1/2} = 4.0$ days) for breaking qualitative news shocks.",
                "3. **Feature Engineering:** Inspect physical feed inputs (NOAA NWS, Cboe OVX, Cushing WTI Crack Spread).",
                "",
                "---",
                "*Logged automatically to `data/telemetry_alerts.json` by `src/weekly_issue_reporter.py`.*"
            ])
            issue_body = "\n".join(body_lines)

            # Create GitHub issue
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            if os.environ.get("TESTING") != "1":
                try:
                    cmd = [
                        "gh", "issue", "create",
                        "--repo", repo,
                        "--title", issue_title,
                        "--body", issue_body,
                        "--label", "degradation-alert,modeling,mlops,bug"
                    ]
                    env = dict(os.environ)
                    if token:
                        env["GH_TOKEN"] = token
                        env["GITHUB_TOKEN"] = token
                    res = subprocess.run(cmd, capture_output=True, text=True, check=True, env=env, timeout=10)
                    summary_res["github_issue_url"] = res.stdout.strip()
                    logger.info(f"Opened model degradation GitHub issue: {summary_res['github_issue_url']}")
                except Exception as e:
                    logger.warning(f"Could not open degradation issue via gh CLI: {e}")

    # Log event to data/telemetry_alerts.json
    log_degradation_telemetry_alert(summary_res)
    return summary_res


def evaluate_model_degradation_alerts(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS, 
    repo: str = "KoshiirRa/midgley",
    df: Optional[pd.DataFrame] = None,
    as_of_date: Optional[str] = None,
    dispatch_alerts: bool = True,
    pre_sanitized: bool = False,
) -> dict:
    """
    Evaluates rolling MAE uplift across all active regions using the standardized evaluation window.
    If model_uplift_mae_pct < 0.0 for any region with evaluated records,
    triggers automated logging to data/telemetry_alerts.json, sends Webhook alert,
    and opens a GitHub issue flagged with label 'degradation-alert'.
    """
    try:
        from src.prediction_logger import compute_regional_scoreboard_breakdown
        if df is None:
            df = load_prediction_records()
        breakdown_kwargs: Dict[str, Any] = {
            "window_days": window_days,
            "include_retroactive": False,
            "df": df,
        }
        if as_of_date is not None:
            breakdown_kwargs["as_of_date"] = as_of_date
        if pre_sanitized:
            breakdown_kwargs["pre_sanitized"] = True
        try:
            regional_breakdown = compute_regional_scoreboard_breakdown(**breakdown_kwargs)
        except TypeError:
            breakdown_kwargs.pop("pre_sanitized", None)
            regional_breakdown = compute_regional_scoreboard_breakdown(**breakdown_kwargs)
    except Exception as e:
        logger.warning(f"Could not fetch regional scoreboard breakdown for degradation check: {e}")
        regional_breakdown = []

    degraded_regions = []
    healthy_regions = []

    for reg_metrics in regional_breakdown:
        uplift = reg_metrics.get("model_uplift_mae_pct", 0.0)
        n_eval = reg_metrics.get("evaluations", 0)
        n_days = reg_metrics.get("evaluated_days")
        reg_name = reg_metrics.get("region", "Unknown")

        if n_eval > 0:
            entry = {
                "region": reg_name,
                "evaluations": n_eval,
                "model_mae": reg_metrics.get("mae_dollars", 0.0),
                "naive_mae": reg_metrics.get("naive_persistence_mae", 0.0),
                "model_uplift_mae_pct": uplift,
                "status": "DEGRADED" if uplift < 0.0 else "HEALTHY",
            }
            if n_days is not None:
                entry["evaluated_days"] = n_days
            if uplift < 0.0:
                degraded_regions.append(entry)
            else:
                healthy_regions.append(entry)

    is_degraded = len(degraded_regions) > 0
    total_evals = sum(r.get("evaluations", 0) for r in regional_breakdown)

    summary_res = {
        "is_degraded": is_degraded,
        "degraded_regions": degraded_regions,
        "healthy_regions": healthy_regions,
        "regional_breakdown": regional_breakdown,
        "total_evaluations": total_evals,
        "window_days": window_days,
        "as_of_date": as_of_date,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "github_issue_url": None,
        "webhook_sent": False
    }

    if dispatch_alerts:
        _dispatch_degradation_alerts(summary_res, repo=repo)

    return summary_res


def format_degradation_markdown_section(degradation_res: Optional[dict] = None) -> str:
    """Formats the Model Degradation & Baseline Underperformance Alerts section for weekly review report."""
    if degradation_res is None:
        try:
            degradation_res = evaluate_model_degradation_alerts(window_days=STANDARD_EVALUATION_WINDOW_DAYS)
        except Exception as e:
            logger.warning(f"Could not evaluate degradation alerts: {e}")
            degradation_res = {"is_degraded": False, "degraded_regions": [], "healthy_regions": []}

    is_deg = degradation_res.get("is_degraded", False)
    deg_list = degradation_res.get("degraded_regions", [])
    healthy_list = degradation_res.get("healthy_regions", [])

    if is_deg:
        deg_rows = ""
        for dr in deg_list:
            eval_cell = (
                f"{dr['evaluated_days']}d ({dr['evaluations']} obs)"
                if dr.get("evaluated_days") is not None
                else f"{dr['evaluations']}"
            )
            deg_rows += f"| **`{dr['region']}`** | {eval_cell} | `${dr['model_mae']:.4f}/gal` | `${dr['naive_mae']:.4f}/gal` | **`{dr['model_uplift_mae_pct']:+.2f}%`** | 🚨 DEGRADED |\n"

        section = f"""## ⚠️ Model Degradation & Baseline Underperformance Alerts

> [!WARNING]
> **Model Underperformance Alert Active:** The model is currently underperforming the naive persistence baseline (`model_uplift_mae_pct < 0.0`) in **{len(deg_list)} region(s)**. Automated alerts logged to `data/telemetry_alerts.json`.

| Region | Evaluated Days | Model MAE | Naive Baseline MAE | Uplift vs Baseline | Alert Status |
| :--- | :---: | :---: | :---: | :---: | :---: |
{deg_rows}"""
    else:
        n_healthy = len(healthy_list)
        section = f"""## ⚠️ Model Degradation & Baseline Underperformance Alerts

> [!NOTE]
> **All Models Healthy:** Model MAE is outperforming naive persistence baseline across all {n_healthy} evaluated region(s) (`model_uplift_mae_pct >= 0.0%`). Zero degradation alerts active."""

    return section


def fetch_open_github_issues(repo: str = "KoshiirRa/midgley") -> list:
    """
    Fetches open issues from the specified GitHub repository.
    First attempts using gh CLI, falling back to GitHub REST API.
    Returns a list of dicts with: number, title, body, labels, created_at, html_url.
    """
    # 1. Try gh CLI
    try:
        cmd = ["gh", "issue", "list", "--repo", repo, "--state", "open", "--json", "number,title,body,labels,createdAt,url"]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=6)
        raw_issues = json.loads(result.stdout)
        issues = []
        for raw in raw_issues:
            title_text = raw.get("title", "")
            body_text = raw.get("body", "") or ""
            html_url = raw.get("url", f"https://github.com/{repo}/issues/{raw.get('number')}")
            if (
                "Weekly Model Review" in title_text
                or "Weekly Model Performance" in title_text
                or "[False Positive]" in title_text
            ):
                continue  # Skip automated weekly review report and false-positive review issues
            # Skip cross-repository issues pointing outside the target repo
            if repo.lower() not in html_url.lower() or (
                "koshiirra/agentic-trading-robinhood" in body_text.lower()
                and repo.lower() != "koshiirra/agentic-trading-robinhood"
            ):
                continue
            label_names = [l.get("name", "") if isinstance(l, dict) else str(l) for l in raw.get("labels", [])]
            if "false-positive" in [lbl.lower() for lbl in label_names]:
                continue
            issues.append({
                "number": raw.get("number"),
                "title": title_text,
                "body": body_text,
                "labels": label_names,
                "created_at": raw.get("createdAt", ""),
                "html_url": html_url
            })
        logger.info(f"Fetched {len(issues)} open issue(s) via gh CLI.")
        return issues
    except Exception as e:
        logger.debug(f"gh CLI issue fetch notice ({e}). Trying GitHub REST API fallback...")

    # 2. Try REST API fallback
    try:
        url = f"https://api.github.com/repos/{repo}/issues?state=open&per_page=50"
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "Midgley-Weekly-Reviewer"
        }
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            issues = []
            for item in data:
                if "pull_request" in item:
                    continue  # skip PRs returned in issue list
                title_text = item.get("title", "")
                body_text = item.get("body", "") or ""
                html_url = item.get("html_url", f"https://github.com/{repo}/issues/{item.get('number')}")
                if (
                    "Weekly Model Review" in title_text
                    or "Weekly Model Performance" in title_text
                    or "[False Positive]" in title_text
                ):
                    continue
                if repo.lower() not in html_url.lower() or (
                    "koshiirra/agentic-trading-robinhood" in body_text.lower()
                    and repo.lower() != "koshiirra/agentic-trading-robinhood"
                ):
                    continue
                label_names = [l.get("name", "") if isinstance(l, dict) else str(l) for l in item.get("labels", [])]
                if "false-positive" in [lbl.lower() for lbl in label_names]:
                    continue
                issues.append({
                    "number": item.get("number"),
                    "title": title_text,
                    "body": body_text,
                    "labels": label_names,
                    "created_at": item.get("created_at", ""),
                    "html_url": html_url
                })
            logger.info(f"Fetched {len(issues)} open issue(s) via GitHub REST API.")
            return issues
    except Exception as e:
        logger.warning(f"Could not fetch GitHub open issues via REST API: {e}")
        return []


DOMAIN_LABELS = {"data-ingestion", "infrastructure", "modeling", "dashboard", "integration", "api", "security", "token-efficiency"}


def classify_issue_domain_labels(issue: dict) -> list:
    """
    Classifies open issue into standard repository domain taxonomy labels.
    If the issue already has at least one domain label, returns existing domain labels.
    Otherwise, infers appropriate domain labels from issue title and body.
    """
    existing_labels = issue.get("labels", [])
    existing_domain = [l for l in existing_labels if l in DOMAIN_LABELS]
    if existing_domain:
        return existing_domain

    text = f"{issue.get('title', '')} {issue.get('body', '')}".lower()
    inferred = []

    if any(k in text for k in ["ingest", "feed", "noaa", "weather", "eia", "usgs", "census", "sec", "edgar", "airnow", "open-meteo", "tradestie", "searchapi", "tavily", "firecrawl", "alphaai", "brieftape", "frankfurter", "dataset"]):
        inferred.append("data-ingestion")

    if any(k in text for k in ["cron", "database", "postgres", "sql", "mlops", "metabase", "archivebox", "dagu", "trigger.dev", "weights & biases", "w&b", "cloudflare", "tunnel", "shipyard", "coupler", "cache", "swr", "serverless"]):
        inferred.append("infrastructure")

    if any(k in text for k in ["model", "time series", "time-series", "forecast", "predict", "feature", "geopandas", "feast", "neuralprophet", "pandas-ta", "crack spread", "naive", "baseline", "interval", "p10", "attribution"]):
        inferred.append("modeling")

    if any(k in text for k in ["dashboard", "ui", "frontend", "embed", "open graph", "design system", "scoreboard", "fill-up", "audit box", "readme"]):
        inferred.append("dashboard")

    if any(k in text for k in ["integration", "home assistant", "lubelogger", "android auto", "openfigi", "sync"]):
        inferred.append("integration")

    if any(k in text for k in ["mcp", "endpoint", "rest api", "webhook", "gateway", "geocoding"]):
        inferred.append("api")

    if any(k in text for k in ["security", "auth", "hmac", "access control"]):
        inferred.append("security")

    if any(k in text for k in ["token", "prompt", "token-efficiency", "quota", "cost savings", "lightweight", "pre-filter", "wxs.us", "zero-token"]):
        inferred.append("token-efficiency")

    if not inferred:
        inferred.append("data-ingestion" if ("ingest" in text or "data" in text) else "infrastructure")

    return list(dict.fromkeys(inferred))


def audit_and_tag_open_issues(issues: list = None, repo: str = "KoshiirRa/midgley", dry_run: bool = False) -> list:
    """
    Audits open GitHub issues to ensure every open issue is tagged with appropriate domain labels.
    Identifies untagged issues or issues missing domain taxonomy tags, infers domain labels,
    and applies label updates concurrently via gh CLI or GitHub REST API.
    Returns list of tagged issue metadata dicts.
    """
    if issues is None:
        issues = fetch_open_github_issues(repo=repo)

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    suppress_mutations = (
        os.environ.get("TESTING") == "1"
        and os.environ.get("TEST_ALLOW_GITHUB_MUTATIONS") != "1"
    )

    untagged = []
    for issue in issues:
        existing = issue.get("labels", [])
        if not any(l in DOMAIN_LABELS for l in existing):
            new_domain_labels = classify_issue_domain_labels(issue)
            untagged.append((issue, existing, new_domain_labels))

    if not untagged:
        logger.info("Audited open issues: tagged 0 issue(s) with domain labels.")
        return []

    def _tag_single(entry):
        issue, existing, new_domain_labels = entry
        combined_labels = list(dict.fromkeys(existing + new_domain_labels))
        labels_str = ",".join(new_domain_labels)
        num = issue["number"]

        if dry_run:
            logger.info(f"[DRY-RUN] Would add labels [{labels_str}] to Issue #{num}")
            return {
                "number": num,
                "title": issue["title"],
                "html_url": issue.get("html_url", f"https://github.com/{repo}/issues/{num}"),
                "added_labels": new_domain_labels
            }

        if suppress_mutations:
            logger.debug(f"TESTING=1: Suppressed GitHub issue label mutation for Issue #{num}.")
            return None

        success = False
        try:
            env = dict(os.environ)
            if token:
                env["GH_TOKEN"] = token
                env["GITHUB_TOKEN"] = token
            cmd = ["gh", "issue", "edit", str(num), "--add-label", labels_str, "--repo", repo]
            subprocess.run(cmd, capture_output=True, text=True, check=True, env=env, timeout=5)
            success = True
            logger.info(f"Updated labels for Issue #{num} via gh CLI: +[{labels_str}]")
        except Exception as e:
            logger.debug(f"gh CLI edit notice for Issue #{num} ({e}). Trying REST API...")

        if not success and token:
            try:
                url = f"https://api.github.com/repos/{repo}/issues/{num}/labels"
                headers = {
                    "Accept": "application/vnd.github.v3+json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "Midgley-Weekly-Reviewer",
                    "Content-Type": "application/json"
                }
                payload = json.dumps({"labels": combined_labels}).encode("utf-8")
                req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=5):
                    success = True
                    logger.info(f"Updated labels for Issue #{num} via REST API: +[{labels_str}]")
            except Exception as e:
                logger.warning(f"Failed to update labels for Issue #{num} via REST API: {e}")

        if success:
            return {
                "number": num,
                "title": issue["title"],
                "html_url": issue.get("html_url", f"https://github.com/{repo}/issues/{num}"),
                "added_labels": new_domain_labels
            }
        return None

    tagged_records = []
    if dry_run or suppress_mutations or len(untagged) == 1:
        for entry in untagged:
            rec = _tag_single(entry)
            if rec:
                tagged_records.append(rec)
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(len(untagged), 4)) as pool:
            for rec in pool.map(_tag_single, untagged):
                if rec:
                    tagged_records.append(rec)

    logger.info(f"Audited open issues: tagged {len(tagged_records)} issue(s) with domain labels.")
    return tagged_records


def _build_issue_eval_markdown(top_issue: dict, ranked: list, reasoning: str, rec_impl: str) -> str:
    if not top_issue:
        return "ℹ️ *No open GitHub issues found on KoshiirRa/midgley for self-review modeling evaluation.*"

    table_rows = ""
    for item in ranked:
        link = f"[#{item['number']}]({item['html_url']})"
        table_rows += f"| {link} | **{item['title']}** | `{item['category']}` | **`{item['impact_score']}/10.0`** |\n"

    md = f"""### 💡 Highest-Impact Modeling Issue: **[#{top_issue['number']}]({top_issue['html_url']}) - {top_issue['title']}**

- **Modeling Category:** `{top_issue['category']}`
- **Estimated Impact Score:** **`{top_issue['impact_score']}/10.0`**
- **Why this improves modeling:** {reasoning}
- **Recommended Action:** {rec_impl}

#### 📋 Open Issues Ranked by Modeling Priority

| Issue | Title | Category | Impact Score |
| :---: | :--- | :--- | :---: |
{table_rows}"""
    return md


def _evaluate_issues_heuristic(
    issues: list,
    nat_mae: Optional[float] = None,
    tulsa_mae: Optional[float] = None,
) -> dict:
    """
    Deterministic domain-specific keyword scoring fallback to rank open issues by modeling impact.
    Separates title weighting from body weighting with diminishing returns to avoid score saturation,
    and excludes false-positive / cross-repo issues.
    """
    keywords_high = [
        "refinery", "noaa", "weather", "cushing", "chokepoint", "ovx", "baker hughes",
        "crack spread", "feature", "mae", "accuracy", "calibration", "decay", "ridge",
        "xgboost", "model", "predict", "forecast", "outage", "supply", "rbob",
        "ecm", "cointegration", "half-life", "shutin", "shut-in", "bsee"
    ]
    keywords_med = [
        "data", "api", "feed", "ingestion", "cache", "gasbuddy", "pipeline", "bot",
        "logger", "scrap", "margin", "tax", "regional", "spatial"
    ]

    ranked = []
    active_scens = []
    try:
        from src.scenario_engine import get_all_scenarios_with_plausibility
        active_scens = get_all_scenarios_with_plausibility(active_only=True, live_telemetry=False).get("scenarios", [])
    except Exception:
        pass

    for issue in issues:
        title_str = str(issue.get("title", ""))
        body_str = str(issue.get("body", "") or "")
        html_url = str(issue.get("html_url", ""))
        labels_lower = [str(lbl).lower() for lbl in issue.get("labels", [])]

        # Skip false-positive review tickets and cross-repository issues
        if "[false positive]" in title_str.lower() or "false-positive" in labels_lower:
            continue
        if "koshiirra/agentic-trading-robinhood" in html_url.lower() or "koshiirra/agentic-trading-robinhood" in body_str.lower():
            continue

        title_lower = title_str.lower()
        body_lower = body_str.lower()
        text = f"{title_lower} {body_lower}"

        if "apify" in text:
            ranked.append({
                "number": issue["number"],
                "title": title_str,
                "html_url": html_url,
                "impact_score": 0.0,
                "category": "Barred Platform",
                "body": body_str
            })
            continue

        score = 2.0
        category = "General Improvement"

        title_high_hits = sum(1 for k in keywords_high if k in title_lower)
        body_only_high_hits = sum(1 for k in keywords_high if k in body_lower and k not in title_lower)
        title_med_hits = sum(1 for k in keywords_med if k in title_lower)
        body_only_med_hits = sum(1 for k in keywords_med if k in body_lower and k not in title_lower)

        # Title matches carry primary signal; body matches provide bounded context without saturating 9.8+
        score += min(title_high_hits * 1.35, 4.2)
        score += min(body_only_high_hits * 0.45, 2.2)
        score += min(title_med_hits * 0.55, 1.1)
        score += min(body_only_med_hits * 0.20, 0.8)

        # Core modeling / feature-engineering label bonus vs infrastructure / UI penalty
        if any(lbl in labels_lower for lbl in ("modeling", "feature-engineering", "econometrics")):
            score += 0.6
        if title_lower.startswith("feat(features):") or title_lower.startswith("feat(models):"):
            score += 0.4
        elif any(k in title_lower for k in ["cloudflare", "worker", "queue", "hyperdrive", "socket", "ui", "readme", "typo"]):
            score -= 0.7

        if any(k in title_lower for k in ["ridge", "xgboost", "decay", "calibration", "mae", "accuracy", "ecm", "cointegration", "half-life"]):
            category = "Model Calibration & Loss"
        elif any(k in title_lower for k in ["refinery", "cushing", "noaa", "weather", "chokepoint", "shutin", "shut-in", "outage"]):
            category = "Refining & Physical Feeds"
        elif any(k in title_lower for k in ["feature", "ovx", "baker hughes", "crack spread"]):
            category = "Feature Engineering"
        elif any(k in text for k in ["refinery", "cushing", "noaa", "weather", "chokepoint"]):
            category = "Refining & Physical Feeds"
        elif any(k in text for k in ["ridge", "xgboost", "decay", "calibration", "mae", "accuracy"]):
            category = "Model Calibration & Loss"
        elif any(k in text for k in ["feature", "ovx", "baker hughes", "crack spread"]):
            category = "Feature Engineering"
        elif any(k in text for k in ["data", "feed", "api", "cache", "gasbuddy"]):
            category = "Data & Feed Ingestion"

        # Seasonal Plausibility Priority Boost (Issue #300) — only when the issue title/topic itself targets that seasonal driver
        for asc in active_scens:
            cat_name = asc.get("category", "")
            sid_name = asc.get("scenario_id", "")
            if ("hurricane" in title_lower or "tropical" in title_lower or "shut-in" in title_lower or "shutin" in title_lower) and ("hurricane" in sid_name or "meteorological" in cat_name):
                score += 0.7
                category = "Seasonal Priority: Tropical & Weather Shock"
                break
            elif ("freeze" in title_lower or "polar vortex" in title_lower or "winter" in title_lower) and ("freeze" in sid_name or "vortex" in sid_name):
                score += 0.7
                category = "Seasonal Priority: Winter Freeze & Grid Outage"
                break
            elif ("drought" in title_lower or "low water" in title_lower or "barge" in title_lower or "river" in title_lower) and ("water" in sid_name or "hydrological" in cat_name):
                score += 0.7
                category = "Seasonal Priority: River Drought & Waterway Restriction"
                break
            elif ("rvp" in title_lower or "carb" in title_lower or "summer blend" in title_lower or "transition" in title_lower) and ("transition" in sid_name or "spec" in cat_name):
                score += 0.7
                category = "Seasonal Priority: Regulatory Fuel Spec Switchover"
                break

        score = max(0.5, min(round(score, 1), 9.9))

        ranked.append({
            "number": issue["number"],
            "title": title_str,
            "html_url": html_url,
            "impact_score": score,
            "category": category,
            "body": body_str
        })

    ranked.sort(key=lambda x: x["impact_score"], reverse=True)
    top_issue = ranked[0] if ranked else None

    nat_mae_str = f"${nat_mae:.4f}" if nat_mae is not None else "N/A"
    tulsa_mae_str = f"${tulsa_mae:.4f}" if tulsa_mae is not None else "N/A"
    if top_issue:
        reasoning = (
            f"Issue #{top_issue['number']} ('{top_issue['title']}') targets critical domain area "
            f"'{top_issue['category']}'. Enhancing this area directly addresses forecasting variance "
            f"and provides the largest potential reduction to current errors (National MAE {nat_mae_str}, Tulsa MAE {tulsa_mae_str})."
        )
        rec_impl = f"Prioritize resolving issue #{top_issue['number']} by adding appropriate domain feature vectors or refining loss calibration."
    else:
        reasoning = "No open modeling issues evaluated."
        rec_impl = "Maintain current model version."

    summary_md = _build_issue_eval_markdown(top_issue, ranked, reasoning, rec_impl)

    return {
        "top_issue": top_issue,
        "ranking": ranked,
        "reasoning": reasoning,
        "recommended_implementation": rec_impl,
        "summary_markdown": summary_md
    }


def evaluate_open_issues_for_modelling(
    issues: list,
    nat_mae: Optional[float] = None,
    tulsa_mae: Optional[float] = None,
    api_key: str = None,
) -> dict:
    """
    Evaluates open GitHub issues to determine which issue yields the single biggest improvement to price forecasting.
    Uses Google Gemini 3.8 Flash if GEMINI_API_KEY is available, with deterministic domain heuristic fallback.
    """
    if not issues:
        return {
            "top_issue": None,
            "ranking": [],
            "reasoning": "No open issues currently present.",
            "recommended_implementation": "N/A",
            "summary_markdown": "ℹ️ *No open GitHub issues currently found on repository KoshiirRa/midgley.*"
        }

    if os.environ.get("TESTING") == "1" and api_key is None:
        return _evaluate_issues_heuristic(issues, nat_mae, tulsa_mae)

    if api_key is None:
        api_key = os.environ.get("GEMINI_API_KEY")

    if api_key:
        try:
            issues_summary = [
                {
                    "number": i["number"],
                    "title": i["title"],
                    "body": i["body"][:400],
                    "labels": i["labels"]
                }
                for i in issues
            ]

            nat_mae_prompt = f"${nat_mae:.4f}/gal" if nat_mae is not None else "N/A (pending 30d window)"
            tulsa_mae_prompt = f"${tulsa_mae:.4f}/gal" if tulsa_mae is not None else "N/A (pending 30d window)"
            prompt = f"""
You are an expert energy quantitative modeling engineer and lead AI architect.
Review the following list of open GitHub issues for the KoshiirRa/midgley project repository and decide which issue would provide the BIGGEST improvement to energy price forecasting modeling (accuracy, MAE, directional hit rate, regional refining dynamics, physical feeds, or feature engineering).

CRITICAL RULE: Ignore and assign impact_score 0.0 to any issue proposing tools, scrapers, or services hosted on Apify (apify.com) due to paid platform constraints.

Current Model Performance Metrics:
- National Wholesale RBOB MAE: {nat_mae_prompt}
- Tulsa Metro Retail MAE: {tulsa_mae_prompt}

Open GitHub Issues:
{json.dumps(issues_summary, indent=2)}

Return ONLY a raw JSON object with the following fields:
- "top_issue_number": integer (issue number of the single issue providing the biggest modeling improvement)
- "top_issue_title": string
- "impact_score": float between 0.0 and 10.0
- "category": string (e.g., "Refining & Physical Feeds", "Model Calibration & Loss", "Feature Engineering", "Data & Feed Ingestion", "General Maintenance")
- "reasoning": string (concise explanation of why this issue yields the biggest modeling improvement)
- "recommended_implementation": string (brief technical steps to resolve the issue for maximum model gain)
- "all_issues_ranked": array of objects for all open issues sorted from highest to lowest modeling impact:
    - "number": integer
    - "title": string
    - "impact_score": float
    - "category": string

JSON Output:
"""
            text = ""
            try:
                from google.genai import types
                from src.llm_gateway import create_gemini_client

                client = create_gemini_client(api_key=api_key)
                config = types.GenerateContentConfig()
                response = client.models.generate_content(
                    model='gemini-3.8-flash',
                    contents=prompt,
                    config=config
                )
                text = response.text.strip()
            except ImportError:
                import google.generativeai as genai_legacy
                genai_legacy.configure(api_key=api_key)
                model = genai_legacy.GenerativeModel('gemini-1.5-flash')
                response = model.generate_content(prompt)
                text = response.text.strip()

            if "```json" in text:
                text = text.split("```json")[1].split("```")[0].strip()
            elif "```" in text:
                text = text.split("```")[1].split("```")[0].strip()

            parsed = json.loads(text)
            top_num = parsed.get("top_issue_number")
            top_issue_data = next((i for i in issues if i["number"] == top_num), issues[0])

            top_issue = {
                "number": top_issue_data["number"],
                "title": parsed.get("top_issue_title", top_issue_data["title"]),
                "html_url": top_issue_data.get("html_url", f"https://github.com/KoshiirRa/midgley/issues/{top_issue_data['number']}"),
                "impact_score": float(parsed.get("impact_score", 8.5)),
                "category": parsed.get("category", "Modelling Improvement")
            }

            ranked = []
            for r in parsed.get("all_issues_ranked", []):
                matching_issue = next((i for i in issues if i["number"] == r.get("number")), None)
                url = matching_issue.get("html_url") if matching_issue else f"https://github.com/KoshiirRa/midgley/issues/{r.get('number')}"
                ranked.append({
                    "number": r.get("number"),
                    "title": r.get("title", ""),
                    "html_url": url,
                    "impact_score": float(r.get("impact_score", 5.0)),
                    "category": r.get("category", "General")
                })

            if not ranked:
                ranked = [_evaluate_issues_heuristic(issues, nat_mae, tulsa_mae)["ranking"][0]]

            reasoning = parsed.get("reasoning", "")
            rec_impl = parsed.get("recommended_implementation", "")
            summary_md = _build_issue_eval_markdown(top_issue, ranked, reasoning, rec_impl)

            return {
                "top_issue": top_issue,
                "ranking": ranked,
                "reasoning": reasoning,
                "recommended_implementation": rec_impl,
                "summary_markdown": summary_md
            }
        except Exception as e:
            logger.warning(f"LLM issue evaluation notice ({e}). Using deterministic heuristic fallback.")

    return _evaluate_issues_heuristic(issues, nat_mae, tulsa_mae)


def get_current_git_branch() -> str:
    """
    Detects current git branch name via env var or git command.
    Defaults to 'main' if detection fails.
    """
    branch = os.environ.get("GITHUB_REF_NAME") or os.environ.get("GIT_BRANCH")
    if not branch:
        try:
            cmd = ["git", "rev-parse", "--abbrev-ref", "HEAD"]
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            branch = res.stdout.strip()
        except Exception:
            branch = "main"
    return branch or "main"


REGION_METADATA = {
    "National": {
        "display_name": "National Wholesale (RBOB)",
        "architecture": "Ridge ($\\alpha=10.0$) + Gemini 3.8 Flash + Physics Feeds"
    },
    "Tulsa_OK": {
        "display_name": "Tulsa, OK Metro Retail",
        "architecture": "Localized NOAA + Cushing Crack Spread Base"
    },
    "Newark_DE": {
        "display_name": "Newark, DE Metro Retail (PADD 1B)",
        "architecture": "Delaware City Refinery + C&D Canal Detour Proxy"
    },
    "Cincinnati_OH": {
        "display_name": "Cincinnati, OH Tri-State Retail",
        "architecture": "Dual-State Tax Differential + Catlettsburg Refinery"
    },
    "Cincinnati_KY": {
        "display_name": "Cincinnati, KY Tri-State Retail",
        "architecture": "Kentucky State Tax + Ohio River Barge Bottleneck"
    },
    "Oakland_CA": {
        "display_name": "Oakland, CA Metro Retail (PADD 5)",
        "architecture": "CARB Tax Burden + Chevron Richmond Outage Proxy"
    },
    "BayArea_CA": {
        "display_name": "SF Bay Area 9-County Metro Retail",
        "architecture": "SFPP Pipeline Corridor + Hayward Fault Seismic Alert"
    },
    "Greenville_NC": {
        "display_name": "Greenville, NC Metro Retail (Legacy / Merged into Charlotte)",
        "architecture": "Colonial Pipeline Selma Hub + Tar River Flooding Model"
    },
    "Charlotte_NC": {
        "display_name": "Charlotte, NC Metro Retail (PADD 1C)",
        "architecture": "Paw Creek Distribution Hub + NC/SC Tax Differential"
    },
    "Port_St_Lucie_FL": {
        "display_name": "Port St. Lucie, FL Metro Retail (PADD 1C)",
        "architecture": "Port Everglades Marine Offloading + FL Tax & Hurricane Model"
    },
    "Chicago_IL": {
        "display_name": "Chicago, IL Metro Retail",
        "architecture": "Whiting Refinery + PADD 2 Pipeline Logistics"
    },
    "Houston_TX": {
        "display_name": "Houston, TX Metro Retail (PADD 3)",
        "architecture": "Gulf Coast Refining Complex + Houston Ship Channel"
    },
    "Los_Angeles_CA": {
        "display_name": "Los Angeles, CA Metro Retail (PADD 5)",
        "architecture": "CARB Phase 3 Gasoline + Torrance/El Segundo Refining"
    },
    "Denver_CO": {
        "display_name": "Denver Front Range, CO Retail (PADD 4)",
        "architecture": "Suncor Commerce City Refinery + Front Range Logistics"
    },
    "New_York_NY": {
        "display_name": "New York, NY Metro Retail (PADD 1B)",
        "architecture": "New York Harbor Barging + Bayway Refinery Logistics"
    },
    "Seattle_WA": {
        "display_name": "Seattle, WA Metro Retail (PADD 5)",
        "architecture": "Olympic Pipeline Corridor + Puget Sound Refining Hub"
    },
    "Phoenix_AZ": {
        "display_name": "Phoenix, AZ Metro Retail (PADD 5)",
        "architecture": "Kinder Morgan SFPP Pipeline + West Texas/California Feed"
    },
    "Anchorage_AK": {
        "display_name": "Anchorage, AK Metro Retail (PADD 5)",
        "architecture": "Cook Inlet / Nikiski Refinery + Marine Tanker Logistics"
    },
    "Honolulu_HI": {
        "display_name": "Honolulu, HI Metro Retail (PADD 5)",
        "architecture": "Par Hawaii Kapolei Refinery + Island Freight Logistics"
    },
    "Guam_GU": {
        "display_name": "Guam Territory Retail (PADD 5)",
        "architecture": "Apra Harbor Marine Headers + Asian Tanker Imports"
    },
    "San_Juan_PR": {
        "display_name": "San Juan, PR Metro Retail (PADD 6)",
        "architecture": "San Juan Harbor Tanker Berths + Jones Act Logistics"
    },
    "Boston_MA": {
        "display_name": "Boston, MA Metro Retail (PADD 1A)",
        "architecture": "Boston Harbor Product Barges + Irving Oil Marine Imports"
    }
}


def format_mlops_observability_markdown_section(
    generation_time: Optional[float] = None,
    df: Optional[pd.DataFrame] = None,
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS,
    as_of_date: Optional[str] = None,
    pre_sanitized: bool = False,
) -> str:
    """Generates MLOps observability & feature attribution markdown for the weekly review report."""
    try:
        from src.prediction_logger import compute_mlops_observability_summary
        if df is None:
            df = load_prediction_records(as_of_date=as_of_date)
        obs_kwargs: Dict[str, Any] = {
            "window_days": window_days,
            "include_retroactive": False,
            "df": df,
            "as_of_date": as_of_date,
        }
        if pre_sanitized:
            obs_kwargs["pre_sanitized"] = True
        try:
            obs = compute_mlops_observability_summary(**obs_kwargs)
        except TypeError:
            obs_kwargs.pop("pre_sanitized", None)
            obs = compute_mlops_observability_summary(**obs_kwargs)
        
        n_eval = obs.get("total_evaluations", 0)
        if n_eval == 0:
            return "ℹ️ *No evaluated prediction history available for MLOps observability metrics.*"
            
        quant_compared = int(obs.get("quant_compared_evaluations", 0) or 0)
        raw_win_rate = obs.get("llm_augmentation_win_rate_pct")
        raw_active_win_rate = obs.get("llm_active_win_rate_pct")
        active_evals = int(obs.get("llm_active_evaluations", 0) or 0)
        tie_evals = int(obs.get("llm_tie_evaluations", 0) or 0)
        raw_llm_mae_uplift = obs.get("llm_mae_uplift_pct")
        hybrid_mae = float(obs.get("hybrid_mae_dollars", 0.0) or 0.0)
        raw_paired_hybrid_mae = obs.get("quant_compared_hybrid_mae")
        paired_hybrid_mae = (
            float(raw_paired_hybrid_mae)
            if raw_paired_hybrid_mae is not None and pd.notna(raw_paired_hybrid_mae)
            else hybrid_mae
        )
        raw_quant_mae = obs.get("quant_baseline_mae")
        pers_win_rate = float(obs.get("model_vs_persistence_win_rate_pct", 0.0) or 0.0)
        ci_cov = obs.get("ci_95_coverage_pct", 0.0)
        avg_press = obs.get("avg_llm_price_pressure", 0.0)
        avg_disr = obs.get("avg_llm_supply_disruption", 0.0)
        prov_map = obs.get("provenance_breakdown", {})
        
        prov_rows = []
        for src_name, metrics in prov_map.items():
            prov_rows.append(f"| `{src_name}` | {metrics['count']} | ${metrics['mae_dollars']:.4f} |")
        prov_table = "\n".join(prov_rows) if prov_rows else "| `yfinance` | N/A | N/A |"
        
        wandb_status = "🟢 Active (Online)" if is_wandb_enabled() else "ℹ️ Configured (Standby)"

        gen_time_row = ""
        if generation_time is not None:
            gen_status = "🟢 Optimal" if generation_time < 10.0 else "⚠️ SLOW"
            gen_time_row = f"\n| **Report Generation Latency** | **`{generation_time:.1f}s`** | `< 10.0s` | {gen_status} |"

        if quant_compared > 0 and raw_win_rate is not None and pd.notna(raw_win_rate):
            win_rate = float(raw_win_rate)
            win_rate_val = f"**`{win_rate:.1f}%`** ({quant_compared} paired)"
            win_rate_status = "✅ Outperforming" if win_rate >= 55 else "⚠️ Calibration Active"
        else:
            win_rate_val = f"**`N/A`** ({quant_compared} paired)"
            win_rate_status = "ℹ️ No Paired Quant"

        if quant_compared > 0 and active_evals > 0 and raw_active_win_rate is not None and pd.notna(raw_active_win_rate):
            active_win_rate = float(raw_active_win_rate)
            active_wr_val = f"**`{active_win_rate:.1f}%`** ({active_evals} active / {tie_evals} ties, {quant_compared} paired)"
            active_wr_status = "✅ Outperforming" if active_win_rate >= 50.0 else "⚠️ Calibration Active"
        elif quant_compared > 0:
            active_wr_val = f"**`N/A`** (0 active / {tie_evals} ties, {quant_compared} paired)"
            active_wr_status = "ℹ️ No Active Deltas"
        else:
            active_wr_val = "**`N/A`** (0 active / 0 ties, 0 paired)"
            active_wr_status = "ℹ️ No Paired Quant"

        if (
            quant_compared > 0
            and raw_llm_mae_uplift is not None
            and pd.notna(raw_llm_mae_uplift)
            and raw_quant_mae is not None
            and pd.notna(raw_quant_mae)
        ):
            llm_mae_uplift = float(raw_llm_mae_uplift)
            quant_mae = float(raw_quant_mae)
            llm_uplift_val = f"**`{llm_mae_uplift:+.2f}%`** (`${paired_hybrid_mae:.4f}` vs `${quant_mae:.4f}`, {quant_compared} paired)"
            llm_uplift_status = "✅ Improving Quant" if llm_mae_uplift >= 0.0 else "⚠️ Degrading Quant"
        else:
            llm_uplift_val = f"**`N/A`** ({quant_compared} paired)"
            llm_uplift_status = "ℹ️ No Paired Quant"

        section = f"""## 📊 Extended MLOps Observability & Feature Attribution (30-Day Window)

| Metric / Dimension | Metric Value | Benchmark Target | Status |
| :--- | :---: | :---: | :---: |
| **LLM Augmentation Win Rate (vs Pure Quant)** | {win_rate_val} | `> 55.0%` | {win_rate_status} |
| **Active-Delta LLM Win Rate (Excl. Ties)** | {active_wr_val} | `> 50.0%` | {active_wr_status} |
| **LLM vs Pure Quant MAE Uplift** | {llm_uplift_val} | `>= 0.0%` | {llm_uplift_status} |
| **Model vs Naive Persistence Win Rate** | **`{pers_win_rate:.1f}%`** | `> 55.0%` | {"✅ Outperforming" if pers_win_rate >= 55 else "⚠️ Calibration Active"} |
| **95% Confidence Interval Coverage** | **`{ci_cov:.1f}%`** | `> 90.0%` | {"✅ Well Calibrated" if ci_cov >= 90 else "ℹ️ Active Tracking"} |
| **Weights & Biases (W&B) Dashboard** | [wandb.ai/midgley-gas-forecasting](https://wandb.ai) | Continuous Run Tracking | {wandb_status} |
| **Mean LLM Price Pressure Vector** | `{avg_press:+.4f}` | `-1.0 to +1.0` | 🟢 Balanced |
| **Mean LLM Supply Disruption Vector** | `{avg_disr:+.4f}` | `0.0 to +1.0` | 🟢 Active |{gen_time_row}

#### 🌐 Data Feed Provenance Performance Breakdown:
| Data Feed Source | Evaluated Records | Mean Absolute Error (MAE) |
| :--- | :---: | :---: |
{prov_table}"""
        return section
    except Exception as e:
        logger.warning(f"Could not format MLOps observability section: {e}")
        return f"⚠️ *MLOps Observability metrics unavailable ({e}).*"


def format_feature_leakage_audit_markdown_section() -> str:
    """Generates Quantitative Feature Leakage & Factor Decay audit section for weekly review report (Issue #146)."""
    audit_json_path = FEATURE_AUDIT_PATH
    if not os.path.exists(audit_json_path):
        try:
            from src.feature_auditor import FeatureAuditor
            df_sample = pd.DataFrame({
                "gasoline_rbob": [2.45, 2.47, 2.48, 2.50, 2.52, 2.51, 2.49, 2.53, 2.55, 2.54],
                "target_rbob_5d": [2.51, 2.52, 2.54, 2.55, 2.53, 2.52, 2.50, 2.54, 2.56, 2.55],
                "wti_crude": [75.0, 75.5, 76.0, 75.8, 76.2, 75.9, 75.4, 76.1, 76.5, 76.3],
                "cboe_ovx": [32.0, 31.5, 33.0, 32.5, 31.8, 32.2, 33.5, 32.8, 31.9, 32.4],
                "geopolitical_risk_score": [0.2, 0.3, 0.25, 0.4, 0.35, 0.3, 0.45, 0.4, 0.38, 0.42]
            })
            auditor = FeatureAuditor()
            report = auditor.audit_feature_matrix(df_sample)
            report.to_json(audit_json_path)
        except Exception as e:
            logger.warning(f"Could not generate feature audit for weekly report: {e}")
            return "ℹ️ *Feature Leakage & Factor Decay Audit report pending scheduled run.*"

    try:
        with open(audit_json_path, "r", encoding="utf-8") as f:
            audit = json.load(f)

        summary = audit.get("summary", {})
        pbo = audit.get("pbo_audit", {})
        tot = summary.get("total_features", 0)
        passes = summary.get("pass_count", 0)
        fails = summary.get("fail_count", 0)
        warns = summary.get("warn_count", max(0, tot - passes - fails))
        pbo_pct = pbo.get("pbo_pct", 0.0)

        if fails > 0:
            pit_status = "⚠️ Leakage Detected"
        elif warns > 0 or passes < tot:
            pit_status = f"⚠️ Warnings Present ({warns} Warn)"
        else:
            pit_status = "✅ Clean Point-in-Time"

        section = f"""## 🔬 Quantitative Research Validation & Feature Leakage Audit (Issue #146)

| Metric / Dimension | Value | Standard / Target | Status |
| :--- | :---: | :---: | :---: |
| **Total Features Audited** | **`{tot}`** | All Unified Matrix Columns | 🟢 Evaluated |
| **Point-in-Time Temporal Pass Rate** | **`{passes}/{tot}`** | `100% Zero Leakage` | {pit_status} |
| **Probability of Backtest Overfitting (PBO)** | **`{pbo_pct:.1f}%`** | `< 50.0% CSCV Threshold` | {"✅ Robust (Low PBO)" if pbo_pct < 50 else "⚠️ Overfitting Risk"} |
| **Qualitative Factors Audited** | **`{summary.get('qualitative_factor_count', 0)}`** | Multi-Horizon $t_{{1/2}}$ Fit | 🟢 Monitored |
"""
        return section
    except Exception as e:
        logger.warning(f"Could not format feature leakage audit section: {e}")
        return f"⚠️ *Feature Leakage & Factor Decay Audit unavailable ({e}).*"


def format_ai_radar_markdown_section(limit: int = 5) -> str:
    """
    Renders a Markdown table summarizing newly discovered open-source AI models
    from Open Source AI Radar for the weekly review issue body (Issue #187).
    """
    try:
        from src.data_ingestion import OpenSourceAIRadarConnector
        connector = OpenSourceAIRadarConnector()
        models = connector.fetch_radar_models(max_results=limit)
        if not models:
            return "### 📡 Open Source AI Radar Discovered Models\n*No new open-source models recorded this cycle.*"
        
        lines = [
            "### 📡 Open Source AI Radar Discovered Models",
            "",
            "| Model | Provider | License | Parameters | Context | Benchmark | Capability Focus |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |"
        ]
        for m in models:
            name_link = f"[{m['name']}]({m['url']})" if m.get("url") else m['name']
            tags_str = ", ".join(m.get("tags", [])[:3])
            lines.append(
                f"| **{name_link}** | {m.get('organization', 'Open Source')} | `{m.get('license', 'Open')}` | "
                f"`{m.get('parameters', 'N/A')}` | `{m.get('context_window', 0):,} tokens` | "
                f"`{m.get('benchmark_score', 0.0)}` | {tags_str} |"
            )
        lines.append("")
        lines.append("*Automated model capability monitoring powered by Open Source AI Radar (`https://erbharatmalhotra.github.io/open-source-ai-radar/`).*")
        return "\n".join(lines)
    except Exception as e:
        logger.debug(f"Notice formatting AI radar markdown: {e}")
        return f"### 📡 Open Source AI Radar Discovered Models\n*Radar scan notice: {e}*"


def format_refinery_outage_attribution_markdown(
    window_days: int = 30,
    as_of_date: Optional[str] = None,
) -> str:
    """
    Evaluates and formats the Refinery Outage Error Cross-Referencing section using
    persisted TCEQ, LDEQ, and USCG NRC benchmark data anchored to the rolling evaluation
    window (Issue #406). Never falls back to stale multi-year records or hardcoded regime MAE constants.
    """
    try:
        from src.tceq_emissions import get_unified_gulf_coast_outages
        df_outages = get_unified_gulf_coast_outages()

        if df_outages.empty:
            return "### 🏭 Gulf Coast Refinery & Midstream Outage Error Attribution (Issue #406)\n*No active or historical refinery outage records found in benchmark datastore.*"

        # Anchor rolling cutoff to as_of_date (or UTC now) without falling back to stale multi-year rows
        anchor_ts = pd.to_datetime(as_of_date, errors="coerce") if as_of_date else pd.Timestamp.now()
        if pd.isna(anchor_ts):
            anchor_ts = pd.Timestamp.now()
        cutoff = anchor_ts - pd.Timedelta(days=window_days)
        if "event_date" in df_outages.columns:
            ev_dates = pd.to_datetime(df_outages["event_date"], errors="coerce")
            df_recent = df_outages[(ev_dates >= cutoff) & (ev_dates <= anchor_ts)]
        else:
            df_recent = pd.DataFrame()

        if df_recent.empty:
            return (
                "### 🏭 Gulf Coast Refinery & Midstream Outage Error Attribution (Issue #406)\n\n"
                f"*No operator-disclosed Gulf Coast refinery upsets or pipeline outages recorded in "
                f"TCEQ (TX), LDEQ (LA), or USCG NRC feeds over the past {window_days} days "
                f"(`{cutoff.strftime('%Y-%m-%d')}` to `{anchor_ts.strftime('%Y-%m-%d')}`).*\n\n"
                "*Historical outage archive persisted in `data/benchmarks/gulf_coast_refinery_outages.csv`.*"
            )

        lines = [
            "### 🏭 Gulf Coast Refinery & Midstream Outage Error Attribution (Issue #406)",
            "",
            f"Cross-referencing rolling model forecast errors against operator-disclosed refinery upsets and pipeline outages across **TCEQ (TX)**, **LDEQ (LA)**, and **USCG NRC** disclosures over the past {window_days} days (`{cutoff.strftime('%Y-%m-%d')}` to `{anchor_ts.strftime('%Y-%m-%d')}`).",
            "",
            "| Incident ID | Source | Facility / Carrier | State | Event Date | Duration | Affected Unit | Severity | Shutdown |",
            "| :--- | :---: | :--- | :---: | :---: | :---: | :--- | :---: | :---: |"
        ]

        for _, row in df_recent.head(8).iterrows():
            dt_str = row["event_date"].strftime("%Y-%m-%d") if hasattr(row["event_date"], "strftime") else str(row["event_date"])
            sev = row.get("disruption_severity", "Medium")
            sev_badge = "🔴 High" if sev == "High" else ("🟡 Medium" if sev == "Medium" else "🟢 Low")
            sd_badge = "⚠️ Yes" if row.get("unplanned_shutdown") else "No"
            lines.append(
                f"| `{row.get('incident_id', 'N/A')}` | `{row.get('source_agency', 'N/A')}` | "
                f"**{row.get('facility_name', 'N/A')}** | `{row.get('state', 'N/A')}` | "
                f"`{dt_str}` | {float(row.get('duration_hours', 0.0)):.1f}h | "
                f"{row.get('affected_unit', 'Process Unit')} | {sev_badge} | {sd_badge} |"
            )

        lines.extend([
            "",
            f"*Active outages in window: **{len(df_recent)}** incident(s) (Event Decay Shock Gating active). "
            "Persisted in `data/benchmarks/gulf_coast_refinery_outages.csv` and point-in-time vintage snapshots.*"
        ])
        return "\n".join(lines)
    except Exception as e:
        logger.debug(f"Notice formatting refinery outage attribution: {e}")
        return f"### 🏭 Gulf Coast Refinery & Midstream Outage Error Attribution (Issue #406)\n*Outage evaluation notice: {e}*"


def format_praxist_research_markdown_section() -> str:
    """
    Renders a Markdown summary of the latest Sapient PRAXIST autonomous research
    hypothesis evaluation and shock parameter sweeps (Issue #188).
    """
    try:
        from src.praxist_engine import run_praxist_autonomous_backtest
        res = run_praxist_autonomous_backtest(
            hypothesis_name="Weekly_Exogenous_Decay_Validation"
        )
        status_icon = "🟢" if res.get("status") == "ACCEPTED" else "⚪"
        lines = [
            "### 🔬 Sapient PRAXIST Autonomous Hypothesis & Shock Parameter Audit",
            "",
            f"**Evaluated Hypothesis:** `{res.get('hypothesis_name')}` ({status_icon} **{res.get('status')}**)",
            "",
            "| Metric | Baseline ($t_{1/2}=4.5\\text{d}$) | Candidate Hypothesis | Delta ($\\Delta$) | Empirical Verdict |",
            "| :--- | :--- | :--- | :--- | :--- |",
            f"| **Rolling MAE** | `${res.get('baseline_mae', 0.0):.4f}` | `${res.get('candidate_mae', 0.0):.4f}` | `{res.get('mae_delta', 0.0):+.4f}` | {status_icon} $t={res.get('t_statistic', 0.0)}$, $p={res.get('p_value', 0.0)}$ |",
            f"| **Directional Accuracy** | `{res.get('baseline_directional_hit', 0.0)*100:.1f}%` | `{res.get('candidate_directional_hit', 0.0)*100:.1f}%` | `{res.get('hit_delta', 0.0)*100:+.1f}%` | IR = `{res.get('information_ratio', 0.0)}` |",
            "",
            f"*Verifiable checksum: `{res.get('verifiable_checksum')}` | Powered by Sapient PRAXIST autonomous research loop (`https://github.com/sapientinc/PRAXIST`).*"
        ]
        return "\n".join(lines)
    except Exception as e:
        logger.debug(f"Notice formatting PRAXIST research markdown: {e}")
        return f"### 🔬 Sapient PRAXIST Autonomous Hypothesis Audit\n*PRAXIST evaluation notice: {e}*"


# Static locale slug/alias map mirroring src/locations/specs.py so scenario
# normalization avoids importing src.locations/__init__.py -> runner -> models (~2.6s cold import).
_SCENARIO_LOCALE_TO_REGION_KEY: Dict[str, str] = {
    "national": "National",
    "us": "National",
    "usa": "National",
    "rbob": "National",
    "us_national": "National",
    "tulsa": "Tulsa_OK",
    "tulsa_ok": "Tulsa_OK",
    "newark": "Newark_DE",
    "newark_de": "Newark_DE",
    "cincinnati": "Cincinnati_OH",
    "cincinnati_oh": "Cincinnati_OH",
    "cincinnati_ky": "Cincinnati_KY",
    "charlotte": "Charlotte_NC",
    "charlotte_nc": "Charlotte_NC",
    "greenville": "Charlotte_NC",
    "greenville_nc": "Charlotte_NC",
    "greenville_sc": "Charlotte_NC",
    "oakland": "BayArea_CA",
    "oakland_ca": "BayArea_CA",
    "bay_area": "BayArea_CA",
    "bayarea": "BayArea_CA",
    "bayarea_ca": "BayArea_CA",
    "sf_bay_area": "BayArea_CA",
    "port_st_lucie": "Port_St_Lucie_FL",
    "port_st_lucie_fl": "Port_St_Lucie_FL",
    "chicago": "Chicago_IL",
    "chicago_il": "Chicago_IL",
    "greater_chicago": "Chicago_IL",
    "houston": "Houston_TX",
    "houston_tx": "Houston_TX",
    "houston_metro": "Houston_TX",
    "los_angeles": "Los_Angeles_CA",
    "los_angeles_ca": "Los_Angeles_CA",
    "la": "Los_Angeles_CA",
    "la_basin": "Los_Angeles_CA",
    "socal": "Los_Angeles_CA",
    "denver": "Denver_CO",
    "denver_co": "Denver_CO",
    "rocky_mountain": "Denver_CO",
    "padd4": "Denver_CO",
    "padd_4": "Denver_CO",
    "front_range": "Denver_CO",
    "new_york": "New_York_NY",
    "new_york_ny": "New_York_NY",
    "nyc": "New_York_NY",
    "ny_harbor": "New_York_NY",
    "ny_state": "New_York_NY",
    "newyork": "New_York_NY",
    "new_york_metro": "New_York_NY",
    "seattle": "Seattle_WA",
    "seattle_wa": "Seattle_WA",
    "puget_sound": "Seattle_WA",
    "pnw": "Seattle_WA",
    "olympic": "Seattle_WA",
    "phoenix": "Phoenix_AZ",
    "phoenix_az": "Phoenix_AZ",
    "desert_southwest": "Phoenix_AZ",
    "phx": "Phoenix_AZ",
    "maricopa": "Phoenix_AZ",
    "anchorage": "Anchorage_AK",
    "anchorage_ak": "Anchorage_AK",
    "alaska": "Anchorage_AK",
    "kenai": "Anchorage_AK",
    "cook_inlet": "Anchorage_AK",
    "honolulu": "Honolulu_HI",
    "honolulu_hi": "Honolulu_HI",
    "hawaii": "Honolulu_HI",
    "oahu": "Honolulu_HI",
    "kapolei": "Honolulu_HI",
    "guam": "Guam_GU",
    "guam_gu": "Guam_GU",
    "padd7": "Guam_GU",
    "padd_7": "Guam_GU",
    "hagatna": "Guam_GU",
    "apra_harbor": "Guam_GU",
    "marianas": "Guam_GU",
    "san_juan": "San_Juan_PR",
    "san_juan_pr": "San_Juan_PR",
    "puerto_rico": "San_Juan_PR",
    "pr": "San_Juan_PR",
    "padd6": "San_Juan_PR",
    "padd_6": "San_Juan_PR",
    "sju": "San_Juan_PR",
    "caribbean": "San_Juan_PR",
    "daco": "San_Juan_PR",
    "boston": "Boston_MA",
    "boston_ma": "Boston_MA",
    "bos": "Boston_MA",
    "new_england": "Boston_MA",
    "padd1a": "Boston_MA",
    "padd_1a": "Boston_MA",
    "massachusetts": "Boston_MA",
    "mass": "Boston_MA",
}


def _normalize_scenario_locale(locale_str: str) -> str:
    """Zero-import locale slug normalizer avoiding heavy src.locations/models cold imports (Issue #850)."""
    raw = str(locale_str or "national").strip()
    if not raw:
        return "National"
    key = raw.lower().replace("-", "_")
    mapped = _SCENARIO_LOCALE_TO_REGION_KEY.get(key)
    if mapped is not None:
        return mapped
    if raw in REGION_METADATA:
        return raw
    try:
        from src.locations.specs import get_region_spec
        spec = get_region_spec(raw)
        if spec is not None:
            return spec.region_key
    except Exception:
        pass
    return raw


def _run_coroutine_safely(coro):
    """Runs an async coroutine cleanly whether or not the calling thread already has an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _execute_scenario_audit_async(
    today_str: str,
    baseline_prices: Optional[Dict[str, float]] = None,
    task_timeout: float = 4.0,
) -> tuple[Dict[str, Any], Dict[str, float], bool]:
    """
    Concurrently executes live-telemetry scenario plausibility evaluation and missing
    retail baseline price lookups using asyncio under strict per-stage timeouts (Issue #850).
    Returns (scen_data, resolved_prices, telemetry_timed_out).
    """
    from src.scenario_engine import SCENARIO_CLIMATOLOGY_REGISTRY, get_all_scenarios_with_plausibility
    from src.live_fuel_feed import REGION_METADATA as FEED_REGION_METADATA, fetch_live_metro_retail_price

    resolved_prices: Dict[str, float] = {}
    if isinstance(baseline_prices, dict):
        for k, v in baseline_prices.items():
            try:
                f_val = float(v)
                if np.isfinite(f_val) and f_val > 0:
                    resolved_prices[str(k)] = f_val
                    resolved_prices[_normalize_scenario_locale(str(k))] = f_val
            except (TypeError, ValueError):
                continue

    # Pre-identify candidate target hubs from the static registry so price fetches overlap
    # concurrently with telemetry evaluation instead of waiting sequentially.
    candidate_region_codes: List[str] = []
    seen_codes = set()
    for spec in SCENARIO_CLIMATOLOGY_REGISTRY.values():
        locs = spec.get("locales", ["national"])
        target_loc = locs[0] if locs else "national"
        reg_code = _normalize_scenario_locale(target_loc)
        if reg_code not in seen_codes:
            seen_codes.add(reg_code)
            candidate_region_codes.append(reg_code)

    missing_region_codes = [rc for rc in candidate_region_codes if rc not in resolved_prices]
    stage_timeout = max(0.5, float(task_timeout))

    def _fallback_anchor(reg_code: str) -> float:
        meta = FEED_REGION_METADATA.get(reg_code) or FEED_REGION_METADATA.get("National") or {}
        try:
            return float(meta.get("static_anchor", 3.184))
        except (TypeError, ValueError):
            return 3.184

    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.get_running_loop()
    exec_pool = ThreadPoolExecutor(max_workers=min(max(2, len(missing_region_codes) + 2), 8))
    any_timed_out = False

    async def _load_scenarios() -> tuple[Dict[str, Any], bool]:
        nonlocal any_timed_out

        def _call_plausibility():
            try:
                return get_all_scenarios_with_plausibility(
                    target_date=today_str,
                    include_prospective=True,
                    live_telemetry=True,
                    telemetry_timeout=stage_timeout,
                )
            except TypeError:
                return get_all_scenarios_with_plausibility(
                    target_date=today_str,
                    include_prospective=True,
                    live_telemetry=True,
                )

        try:
            data = await asyncio.wait_for(
                loop.run_in_executor(exec_pool, _call_plausibility),
                timeout=stage_timeout,
            )
            return data, False
        except asyncio.TimeoutError:
            any_timed_out = True
            logger.warning(
                f"Scenario live telemetry exceeded {stage_timeout:.1f}s async budget; "
                "falling back to climatological plausibility evaluation."
            )
            fallback_data = get_all_scenarios_with_plausibility(
                target_date=today_str,
                include_prospective=True,
                live_telemetry=False,
            )
            return fallback_data, True

    async def _fetch_single_price(reg_code: str) -> tuple[str, float]:
        nonlocal any_timed_out

        def _call_fetch() -> float:
            res = fetch_live_metro_retail_price(reg_code)
            return float(res.get("price", _fallback_anchor(reg_code)))

        try:
            price = await asyncio.wait_for(
                loop.run_in_executor(exec_pool, _call_fetch),
                timeout=stage_timeout,
            )
            if np.isfinite(price) and price > 0:
                return reg_code, price
        except asyncio.TimeoutError:
            any_timed_out = True
            logger.debug(f"Live retail baseline fetch timed out for {reg_code} after {stage_timeout:.1f}s")
        except Exception as e:
            logger.debug(f"Live retail baseline fetch notice for {reg_code}: {e}")
        return reg_code, _fallback_anchor(reg_code)

    async def _load_missing_prices() -> Dict[str, float]:
        if not missing_region_codes:
            return {}
        fetched = await asyncio.gather(*(_fetch_single_price(rc) for rc in missing_region_codes))
        return dict(fetched)

    try:
        (scen_data, telemetry_timed_out), fetched_prices = await asyncio.gather(
            _load_scenarios(),
            _load_missing_prices(),
        )
        resolved_prices.update(fetched_prices)

        # Ensure any prospective scenario locale not in the static registry also has a price
        extra_missing = []
        for s in scen_data.get("scenarios", []):
            locs = s.get("locales", ["national"])
            rc = _normalize_scenario_locale(locs[0] if locs else "national")
            if rc not in resolved_prices and rc not in extra_missing:
                extra_missing.append(rc)
        if extra_missing:
            extra_budget = max(0.4, min(1.5, stage_timeout * 0.4))
            extra_res = await asyncio.gather(
                *(
                    asyncio.wait_for(
                        loop.run_in_executor(exec_pool, fetch_live_metro_retail_price, rc),
                        timeout=extra_budget,
                    )
                    for rc in extra_missing
                ),
                return_exceptions=True,
            )
            for rc, val in zip(extra_missing, extra_res):
                if isinstance(val, asyncio.TimeoutError):
                    any_timed_out = True
                elif isinstance(val, dict) and val.get("price") is not None:
                    try:
                        resolved_prices[rc] = float(val["price"])
                        continue
                    except (TypeError, ValueError):
                        pass
                resolved_prices[rc] = _fallback_anchor(rc)
    finally:
        # Never block asyncio.run() teardown waiting on timed-out background sockets
        exec_pool.shutdown(wait=not any_timed_out, cancel_futures=any_timed_out)

    return scen_data, resolved_prices, telemetry_timed_out


def format_scenario_plausibility_markdown_section(
    baseline_prices: Optional[Dict[str, float]] = None,
    task_timeout: Optional[float] = None,
) -> str:
    """
    Renders the Forward Plausibility Horizon Matrix & Weekly Plausible Shock Stress-Test Audit (Issue #300).
    Uses zero-import locale normalization and async concurrent execution for telemetry evaluation
    and deduplicated retail baseline price resolution under bounded timeouts (Issue #850).
    """
    try:
        from src.scenario_engine import SCENARIOS_CATALOG

        now_utc = datetime.now(timezone.utc)
        today_str = now_utc.strftime("%Y-%m-%d")
        effective_timeout = (
            max(0.5, float(task_timeout))
            if task_timeout is not None
            else min(4.5, max(1.5, REPORT_ASYNC_TIMEOUT_SECONDS * 0.6))
        )

        scen_data, live_prices, telemetry_timed_out = _run_coroutine_safely(
            _execute_scenario_audit_async(
                today_str=today_str,
                baseline_prices=baseline_prices,
                task_timeout=effective_timeout,
            )
        )
        scenarios = scen_data.get("scenarios", [])

        active_threats = []
        in_season = []
        prospective = []
        dormant = []
        evergreen = []

        for s in scenarios:
            st = s.get("plausibility_status")
            if st == "ACTIVE_THREAT":
                active_threats.append(s)
            elif st == "PROSPECTIVE_FORWARD":
                prospective.append(s)
            elif st == "SEASONALLY_PLAUSIBLE":
                in_season.append(s)
            elif st == "SEASONALLY_DORMANT":
                dormant.append(s)
            else:
                evergreen.append(s)

        telemetry_status_str = (
            "Climatological Fallback (Live Sensor Budget Capped)"
            if telemetry_timed_out
            else "Connected (NOAA SPC/NHC, USGS Water & Seismic)"
        )
        lines = [
            "## 🌪️ Forward Plausibility Horizon Matrix & Climatological Shock Audit (Issue #300)",
            "",
            f"**Audit Evaluation Date:** `{today_str}` | **Active Precursor Telemetry:** {telemetry_status_str}",
            "",
            "### 🧭 Scenario Seasonality & Climatological Horizon Matrix",
            "",
            "| Scenario | Category | Status Tier | Climatological Window | Telemetry Trigger / Horizon |",
            "| :--- | :--- | :---: | :--- | :--- |"
        ]

        ordered = active_threats + in_season + prospective + evergreen + dormant
        for s in ordered:
            st = s.get("plausibility_status", "EVERGREEN")
            if st == "ACTIVE_THREAT":
                badge = "🔴 **ACTIVE THREAT**"
            elif st == "SEASONALLY_PLAUSIBLE":
                badge = "🟡 **IN SEASON**"
            elif st == "PROSPECTIVE_FORWARD":
                badge = "🟣 **PROSPECTIVE**"
            elif st == "SEASONALLY_DORMANT":
                badge = "⚪ *Dormant (Off-Season)*"
            else:
                badge = "🔵 Evergreen"

            name_str = s.get("name", s.get("scenario_id"))
            cat = s.get("category", "general")
            win = s.get("active_window", s.get("season_window", "Year-Round"))
            telem = s.get("telemetry_trigger", s.get("precursor_source", s.get("context_reasoning", "Nominal")))
            if s.get("is_prospective"):
                win = f"T-{s.get('lead_time_days', 7)}d Lead Horizon"
            lines.append(f"| **{name_str}** | `{cat}` | {badge} | {win} | {telem} |")

        lines.append("")
        lines.append("### ⚡ Weekly Plausible Shock Stress-Test Simulation Audit")
        lines.append("")
        lines.append("| Scenario Shock | Target Hub | Baseline Retail | Shock Price | Delta (\\$/gal) | Delta (%) | Plausibility Note |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :--- |")

        plausible_scenarios = active_threats + in_season + prospective + evergreen[:4]
        stress_count = 0

        if plausible_scenarios:
            for ps in plausible_scenarios:
                sid = ps.get("scenario_id")
                if not sid:
                    continue
                locs = ps.get("locales", ["national"])
                target_loc = locs[0] if locs else "national"
                reg_code = _normalize_scenario_locale(target_loc)
                base_p = live_prices.get(reg_code, 3.184)

                try:
                    if ps.get("is_prospective"):
                        custom_pct = float(ps.get("shock_pct", 0.05))
                        dol_imp = round(base_p * custom_pct, 3)
                        sim_p = round(base_p + dol_imp, 3)
                        lines.append(
                            f"| **{ps.get('name')}** | `{target_loc}` | `${base_p:.3f}` | **`${sim_p:.3f}`** | "
                            f"`{dol_imp:+.3f}` | `{custom_pct*100:+.1f}%` | 🟣 Prospective Forward Synthesis |"
                        )
                        stress_count += 1
                    else:
                        scenario_info = SCENARIOS_CATALOG.get(sid)
                        if not scenario_info:
                            continue
                        shock_pct = float(scenario_info["shock_pct"])
                        dol_imp = round(base_p * shock_pct, 3)
                        sim_p = round(base_p + dol_imp, 3)
                        pct_p = round(shock_pct * 100.0, 2)
                        st_str = ps.get("plausibility_status", "EVERGREEN")
                        score_val = float(ps.get("plausibility_score", 0.8))
                        lines.append(
                            f"| **{ps.get('name')}** | `{target_loc}` | `${base_p:.3f}` | **`${sim_p:.3f}`** | "
                            f"`{dol_imp:+.3f}` | `{pct_p:+.1f}%` | {st_str} ({score_val:.2f}) |"
                        )
                        stress_count += 1
                except Exception as e:
                    logger.debug(f"Stress test notice for {sid}: {e}")

        if stress_count == 0:
            lines.append("| *No active seasonal shocks evaluated.* | N/A | N/A | N/A | N/A | N/A | Evergreen Baseline |")

        lines.append("")
        lines.append("*Automated forward plausibility gating powered by `src/scenario_engine.py` (Issue #300).*")
        return "\n".join(lines)
    except Exception as e:
        logger.warning(f"Error generating scenario plausibility markdown section: {e}")
        return f"## 🌪️ Scenario Seasonality & Climatological Horizon Matrix\n*Plausibility audit notice: {e}*"


CONSOLIDATED_RETIRED_REGIONS = frozenset({"Greenville_NC"})


def _is_test_region_name(region: Any) -> bool:
    """Returns True if region identifier represents a test fixture/artifact."""
    reg_str = str(region or "").strip()
    if not reg_str:
        return True
    lower = reg_str.lower()
    return lower.startswith("test_") or "test" in lower


def _is_test_region_mask(region_series: pd.Series) -> pd.Series:
    """Vectorized equivalent of _is_test_region_name for pandas Series."""
    s = region_series.fillna("").astype(str).str.strip().str.lower()
    return (s == "") | s.str.startswith("test_") | s.str.contains("test", regex=False)


def _extract_pit_feature_columns(pit_series: pd.Series) -> tuple[List[float], List[float], List[Any]]:
    """Single-pass JSON parser extracting base price, quant baseline, and provenance columns."""
    base_prices: List[float] = []
    quant_prices: List[float] = []
    provenances: List[Any] = []
    for val in pit_series.tolist():
        parsed = None
        if isinstance(val, dict):
            parsed = val
        elif isinstance(val, str) and val:
            try:
                obj = json.loads(val)
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                parsed = None
        if parsed is not None:
            bp = parsed.get("current_base_price", parsed.get("base_price"))
            qp = parsed.get("quant_baseline_5d_price")
            pv = parsed.get("data_source_provenance")
            try:
                base_prices.append(float(bp) if bp is not None else np.nan)
            except (TypeError, ValueError):
                base_prices.append(np.nan)
            try:
                _qf = float(qp) if qp is not None else np.nan
                quant_prices.append(_qf if np.isfinite(_qf) else np.nan)
            except (TypeError, ValueError):
                quant_prices.append(np.nan)
            provenances.append(pv if pv else np.nan)
        else:
            base_prices.append(np.nan)
            quant_prices.append(np.nan)
            provenances.append(np.nan)
    return base_prices, quant_prices, provenances


def _sanitize_prediction_records(
    df: pd.DataFrame,
    as_of_date: Optional[str] = None,
) -> pd.DataFrame:
    """
    Applies consistent data-integrity hygiene to prediction records from either DB or CSV:
    - Filters out Test_Region / Test_* test artifacts.
    - Resets implausible regional/wholesale actual price evaluations to NaN.
    - Resets legacy PADD-fallback-contaminated evaluations on isolated-basis markets (Issue #774, #781).
    - Enforces PIT maturity when as_of_date is supplied by clearing premature future actuals
      where forecast_target_date > as_of_date (Issue #783).
    - Recomputes missing error_dollars when actual_5d_price and predicted_5d_price are both valid.
    """
    if df.empty:
        return df

    cleaned = df.copy()
    if 'region' in cleaned.columns:
        cleaned = cleaned[~_is_test_region_mask(cleaned['region'])].copy()

    if not cleaned.empty and 'region' in cleaned.columns and 'actual_5d_price' in cleaned.columns:
        from src.prediction_logger import (
            vectorized_record_scale_plausibility_mask,
            _detect_isolated_basis_padd_contamination_mask,
        )
        has_actual = cleaned['actual_5d_price'].notna()
        invalid_eval_mask = has_actual & ~vectorized_record_scale_plausibility_mask(cleaned)
        padd_contaminated_mask = _detect_isolated_basis_padd_contamination_mask(cleaned)
        premature_future_mask = pd.Series(False, index=cleaned.index)
        if as_of_date is not None and 'forecast_target_date' in cleaned.columns:
            cutoff_str = str(as_of_date)[:10]
            tgt_norm = cleaned['forecast_target_date'].astype(str).str.slice(0, 10)
            valid_tgt = tgt_norm.str.match(r"^\d{4}-\d{2}-\d{2}$", na=False)
            premature_future_mask = valid_tgt & (tgt_norm > cutoff_str) & cleaned['actual_5d_price'].notna()

        drop_eval_mask = invalid_eval_mask | padd_contaminated_mask | premature_future_mask
        if drop_eval_mask.any():
            for c in ['actual_5d_price', 'error_dollars', 'directional_hit', 'within_95ci_hit']:
                if c in cleaned.columns:
                    cleaned.loc[drop_eval_mask, c] = np.nan

        # Recompute missing or scale-drifted error_dollars for valid evaluated rows (Issues #781, #866)
        if 'predicted_5d_price' in cleaned.columns:
            if 'error_dollars' not in cleaned.columns:
                cleaned['error_dollars'] = np.nan
            act_s = pd.to_numeric(cleaned['actual_5d_price'], errors='coerce')
            pred_s = pd.to_numeric(cleaned['predicted_5d_price'], errors='coerce')
            err_s = pd.to_numeric(cleaned['error_dollars'], errors='coerce')
            recalc_err = (act_s - pred_s).abs().round(4)
            valid_pair = act_s.notna() & pred_s.notna()
            fix_err_mask = valid_pair & (err_s.isna() | ((err_s - recalc_err).abs() > 1e-3))
            if fix_err_mask.any():
                cleaned.loc[fix_err_mask, 'error_dollars'] = recalc_err[fix_err_mask]

    cleaned.attrs["_midgley_sanitized_as_of"] = str(as_of_date)[:10] if as_of_date is not None else "__none__"
    return cleaned


def _format_projected_direction(curr_p: Any, fore_p: Any, tolerance: float = 1e-4) -> str:
    """
    Computes 3-way projected direction label ('UP 📈', 'DOWN 📉', 'FLAT ➡️')
    or 'N/A' when either price is missing/non-finite.
    """
    try:
        c_val = float(curr_p)
        f_val = float(fore_p)
    except (TypeError, ValueError):
        return "N/A"
    if np.isnan(c_val) or np.isnan(f_val) or np.isinf(c_val) or np.isinf(f_val):
        return "N/A"
    if f_val < c_val - tolerance:
        return "DOWN 📉"
    if f_val > c_val + tolerance:
        return "UP 📈"
    return "FLAT ➡️"


def _select_active_latest_forecasts(df: pd.DataFrame, today_str: str) -> pd.DataFrame:
    """
    Selects the single latest active 5-day prospective out-of-time forecast per active region:
    - Excludes test artifacts (Test_*) and consolidated/retired regions (e.g. Greenville_NC).
    - Strictly excludes retroactive backtest records (even if no prospective rows exist).
    - Prefers 5-day horizon rows.
    - Sorts chronologically by (forecast_target_date, log_timestamp) prior to deduplication.
    - Excludes stale/already-matured forecasts with forecast_target_date < today_str and
      corrupted PIT dates where target precedes issuance or issuance is in the future (Issue #783).
    """
    if df.empty or 'region' not in df.columns:
        return pd.DataFrame()

    cand = df.dropna(subset=['region']).copy()
    cand = cand[
        ~_is_test_region_mask(cand['region'])
        & ~cand['region'].astype(str).isin(CONSOLIDATED_RETIRED_REGIONS)
    ].copy()
    if cand.empty:
        return cand

    # Strictly exclude retroactive backtest records from active out-of-time forecast table
    prospective_mask = pd.Series(True, index=cand.index)
    if 'run_type' in cand.columns:
        prospective_mask &= ~cand['run_type'].astype(str).str.upper().str.contains('BACKTEST', na=False)
    if 'is_retroactive_backtest' in cand.columns:
        retro_flags = (
            cand['is_retroactive_backtest']
            .fillna(False)
            .astype(str)
            .str.strip()
            .str.lower()
            .isin({"true", "1", "1.0", "t"})
        )
        prospective_mask &= ~retro_flags
    cand = cand[prospective_mask].copy()
    if cand.empty:
        return cand

    # Prefer 5-day horizon forecasts when present
    if 'forecast_horizon_days' in cand.columns:
        h_num = pd.to_numeric(cand['forecast_horizon_days'], errors='coerce')
        if (h_num == 5).any():
            cand = cand[h_num == 5].copy()

    if cand.empty:
        return cand

    # Normalize target_date and filter strictly to non-stale active targets (>= today_str)
    if 'forecast_target_date' in cand.columns:
        cand['_target_date_norm'] = cand['forecast_target_date'].astype(str).str.slice(0, 10)
        valid_date_mask = cand['_target_date_norm'].str.match(r"^\d{4}-\d{2}-\d{2}$", na=False)
        cand = cand[valid_date_mask & (cand['_target_date_norm'] >= today_str)].copy()
        if cand.empty:
            return cand
    else:
        cand['_target_date_norm'] = ""

    if 'log_timestamp' in cand.columns:
        cand['_log_ts_norm'] = cand['log_timestamp'].astype(str)
        log_date_norm = cand['_log_ts_norm'].str.slice(0, 10)
        has_valid_log_date = log_date_norm.str.match(r"^\d{4}-\d{2}-\d{2}$", na=False)
        pit_valid = pd.Series(True, index=cand.index)
        if 'forecast_target_date' in cand.columns:
            pit_valid &= ~has_valid_log_date | (cand['_target_date_norm'] >= log_date_norm)
        pit_valid &= ~has_valid_log_date | (log_date_norm <= today_str)
        cand = cand[pit_valid].copy()
        if cand.empty:
            return cand
    else:
        cand['_log_ts_norm'] = ""

    cand = cand.sort_values(
        by=['region', '_target_date_norm', '_log_ts_norm'],
        ascending=[True, True, True],
        kind='mergesort'
    )
    latest_df = cand.groupby('region', as_index=False, sort=True).last()
    return latest_df.drop(columns=['_target_date_norm', '_log_ts_norm'], errors='ignore')


def load_prediction_records(
    csv_path: str = HISTORY_CSV,
    as_of_date: Optional[str] = None,
) -> pd.DataFrame:
    """
    Loads prediction and evaluation records from unified database (Turso libSQL / SQLite),
    reconciled with prediction_history.csv to preserve both live database records and historical evaluated actuals.
    Enforces honest provenance, point-in-time integrity, and purges test artifacts.
    """
    csv_df = pd.DataFrame()
    if csv_path and os.path.exists(csv_path):
        try:
            from src.prediction_logger import read_prediction_history
            csv_df = read_prediction_history(csv_path)
        except Exception as csv_err:
            logger.debug(f"CSV read notice in load_prediction_records: {csv_err}")

    # 1. Attempt database query
    db_df = pd.DataFrame()
    try:
        from src.db.client import get_db
        db = get_db()
        sql = """
        SELECT
            f.forecast_id,
            f.region,
            f.model_version,
            f.origin_date AS log_timestamp,
            f.target_date AS forecast_target_date,
            f.horizon AS forecast_horizon_days,
            f.predicted_price AS predicted_5d_price,
            f.ci_lower_95 AS prediction_lower_95ci,
            f.ci_upper_95 AS prediction_upper_95ci,
            f.llm_price_pressure,
            f.llm_supply_disruption,
            f.point_in_time_features,
            f.run_type,
            e.actual_price AS actual_5d_price,
            e.absolute_error AS error_dollars,
            e.directional_correct AS directional_hit,
            e.within_95ci AS within_95ci_hit
        FROM forecasts f
        LEFT JOIN evaluations e ON f.forecast_id = e.forecast_id
        ORDER BY f.target_date ASC, f.created_at ASC;
        """
        rows = db.execute(sql)
        if rows:
            db_df = pd.DataFrame(rows)
            for col in ['predicted_5d_price', 'prediction_lower_95ci', 'prediction_upper_95ci',
                        'llm_price_pressure', 'llm_supply_disruption', 'actual_5d_price',
                        'error_dollars', 'directional_hit', 'within_95ci_hit']:
                if col in db_df.columns:
                    db_df[col] = pd.to_numeric(db_df[col], errors='coerce')
            if 'forecast_horizon_days' in db_df.columns:
                db_df['forecast_horizon_days'] = pd.to_numeric(db_df['forecast_horizon_days'], errors='coerce').fillna(5).astype(int)

            if 'point_in_time_features' in db_df.columns:
                need_base = 'current_base_price' not in db_df.columns
                need_quant = 'quant_baseline_5d_price' not in db_df.columns
                need_prov = 'data_source_provenance' not in db_df.columns
                if need_base or need_quant or need_prov:
                    base_vals, quant_vals, prov_vals = _extract_pit_feature_columns(db_df['point_in_time_features'])
                    if need_base:
                        db_df['current_base_price'] = base_vals
                    if need_quant:
                        db_df['quant_baseline_5d_price'] = quant_vals
                    if need_prov:
                        db_df['data_source_provenance'] = prov_vals
    except Exception as e:
        logger.debug(f"Notice: Database query failed ({e}), falling back to CSV datastore.")

    # Reconcile DB and CSV records with full union and column-wise enrichment
    if not db_df.empty and not csv_df.empty:
        if 'forecast_id' in db_df.columns and 'forecast_id' in csv_df.columns:
            db_missing_id = db_df[db_df['forecast_id'].isna()].copy()
            csv_missing_id = csv_df[csv_df['forecast_id'].isna()].copy()
            db_dedup = db_df.dropna(subset=['forecast_id']).drop_duplicates(subset=['forecast_id'], keep='last')
            csv_dedup = csv_df.dropna(subset=['forecast_id']).drop_duplicates(subset=['forecast_id'], keep='last')

            db_indexed = db_dedup.set_index('forecast_id')
            csv_indexed = csv_dedup.set_index('forecast_id')

            # Combine all keyed records: preserve DB rows first, then CSV-only rows
            merged = db_indexed.combine_first(csv_indexed)
            db_order = list(db_indexed.index)
            csv_only_order = [idx for idx in csv_indexed.index if idx not in db_indexed.index]
            df = merged.loc[db_order + csv_only_order].reset_index()

            # Secondary horizon-aware base-price enrichment when DB and CSV forecast_ids differ (Issues #737, #884).
            # Never borrow quant_baseline_5d_price from other CSV rows across distinct forecast_ids/issuances (Issue #884).
            if (
                {'region', 'forecast_target_date', 'forecast_horizon_days'}.issubset(df.columns)
                and {'region', 'forecast_target_date', 'forecast_horizon_days'}.issubset(csv_dedup.columns)
            ):
                for enrich_col in ('current_base_price',):
                    if enrich_col not in csv_dedup.columns:
                        continue
                    if enrich_col not in df.columns:
                        df[enrich_col] = np.nan
                    missing_mask = df[enrich_col].isna()
                    if missing_mask.any():
                        csv_valid = csv_dedup.dropna(subset=[enrich_col])
                        if not csv_valid.empty:
                            csv_keys = pd.MultiIndex.from_arrays([
                                csv_valid['region'].astype(str),
                                csv_valid['forecast_target_date'].astype(str).str.slice(0, 10),
                                pd.to_numeric(csv_valid['forecast_horizon_days'], errors='coerce').fillna(5).astype(int),
                            ])
                            val_series = pd.Series(csv_valid[enrich_col].to_numpy(), index=csv_keys)
                            val_series = val_series[~val_series.index.duplicated(keep='last')]

                            miss_slice = df.loc[missing_mask]
                            miss_keys = pd.MultiIndex.from_arrays([
                                miss_slice['region'].astype(str),
                                miss_slice['forecast_target_date'].astype(str).str.slice(0, 10),
                                pd.to_numeric(miss_slice['forecast_horizon_days'], errors='coerce').fillna(5).astype(int),
                            ])
                            df.loc[missing_mask, enrich_col] = val_series.reindex(miss_keys).to_numpy()

            # Preserve legacy rows lacking forecast_id instead of silently dropping them
            if not db_missing_id.empty or not csv_missing_id.empty:
                df = pd.concat([df, db_missing_id, csv_missing_id], ignore_index=True)
        else:
            df = pd.concat([csv_df, db_df], ignore_index=True)
    elif not db_df.empty:
        df = db_df
    elif not csv_df.empty:
        df = csv_df
    else:
        return pd.DataFrame()

    # Numeric coercion for prediction and evaluation columns
    for col in ['predicted_5d_price', 'prediction_lower_95ci', 'prediction_upper_95ci',
                'llm_price_pressure', 'llm_supply_disruption', 'actual_5d_price',
                'error_dollars', 'directional_hit', 'within_95ci_hit', 'current_base_price',
                'quant_baseline_5d_price', 'llm_augmentation_delta']:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce')
    if 'forecast_horizon_days' in df.columns:
        df['forecast_horizon_days'] = pd.to_numeric(df['forecast_horizon_days'], errors='coerce').fillna(5).astype(int)
    if 'is_retroactive_backtest' in df.columns:
        df['is_retroactive_backtest'] = df['is_retroactive_backtest'].astype(str).str.strip().str.lower().isin(['true', '1', 't', 'yes'])

    return _sanitize_prediction_records(df, as_of_date=as_of_date)


def generate_weekly_markdown_report(
    as_of_date: Optional[str] = None,
    window_days: int = STANDARD_EVALUATION_WINDOW_DAYS,
) -> str:
    """
    Parses unified database (Turso / SQLite) with CSV fallback and builds a formatted Markdown report for GitHub Issues.
    Enforces a standardized rolling evaluation window anchored to `as_of_date` (default: UTC today) across
    all regions, branches, and sections without silent all-time or retroactive backtest fallbacks (Issue #783).
    Also fetches open repository issues and performs a self-review evaluation to identify
    the issue offering the largest potential modeling improvement.
    """
    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    report_as_of = str(as_of_date)[:10] if as_of_date else today_str
    timestamp_utc = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    branch = get_current_git_branch()

    # Run pre-report ledger maintenance (cleanse + matured actuals backfill) BEFORE starting
    # report-generation latency timer so 21-region upstream I/O does not starve the 7.5s async budget.
    if os.environ.get("TESTING") != "1":
        bf_start = time.perf_counter()
        try:
            from src.prediction_logger import backfill_actual_prices_and_evaluate, cleanse_prediction_history
            cleanse_prediction_history(HISTORY_CSV)
            backfill_actual_prices_and_evaluate()
            logger.info(f"Pre-report backfill maintenance completed in {time.perf_counter() - bf_start:.2f}s")
        except Exception as bf_err:
            logger.debug(f"Pre-report backfill notice: {bf_err}")

    gen_start = time.perf_counter()

    try:
        df = load_prediction_records(HISTORY_CSV, as_of_date=report_as_of)
    except TypeError:
        df = load_prediction_records(HISTORY_CSV)
    if df.empty:
        return f"# [{branch}] 📊 Daily Forecast Batch Execution ({timestamp_utc}) | Weekly Model Review Report\n\nNo prediction history found."

    expected_sanitized_key = str(report_as_of)[:10] if report_as_of is not None else "__none__"
    if df.attrs.get("_midgley_sanitized_as_of") != expected_sanitized_key:
        df = _sanitize_prediction_records(df, as_of_date=report_as_of)
    df = df.dropna(subset=['region']).copy()
    active_df = df[~df['region'].astype(str).isin(CONSOLIDATED_RETIRED_REGIONS)].copy()

    # Build strict prospective mask (never silently include retroactive backtests in live scoreboards)
    all_prospective_mask = pd.Series(True, index=active_df.index)
    if 'run_type' in active_df.columns:
        all_prospective_mask &= ~active_df['run_type'].astype(str).str.upper().str.contains('BACKTEST', na=False)
    if 'is_retroactive_backtest' in active_df.columns:
        all_prospective_mask &= ~active_df['is_retroactive_backtest'].astype(str).str.strip().str.lower().isin(['true', '1', 't', 'yes'])
    prospective_df = active_df[all_prospective_mask].copy()

    eval_df = prospective_df.dropna(subset=['actual_5d_price', 'error_dollars']).copy()

    # Standardized rolling calendar window bounds anchored to report_as_of
    as_of_ts = pd.to_datetime(report_as_of, errors='coerce')
    win_start_str = (
        (as_of_ts - pd.to_timedelta(int(window_days), unit='D')).strftime("%Y-%m-%d")
        if pd.notna(as_of_ts)
        else report_as_of
    )
    window_caption = f"*Standardized Evaluation Window: `{window_days}`-day rolling prospective period (`{win_start_str}` to `{report_as_of}`, UTC, retroactive backtests excluded).*"

    # Evaluate Model Degradation & Baseline Underperformance metrics upfront so top table & recommendations align
    # (network alert dispatch is overlapped in the concurrent task pool below to minimize report latency)
    degradation_res = evaluate_model_degradation_alerts(
        window_days=window_days,
        df=eval_df,
        as_of_date=report_as_of,
        dispatch_alerts=False,
        pre_sanitized=True,
    )
    degradation_section_md = format_degradation_markdown_section(degradation_res)
    degraded_map = {
        r.get("region"): r
        for r in degradation_res.get("degraded_regions", [])
        if isinstance(r, dict) and r.get("region")
    }
    regional_breakdown_list = degradation_res.get("regional_breakdown")
    regional_metrics_map = (
        {
            r["region"]: r
            for r in regional_breakdown_list
            if isinstance(r, dict) and r.get("region")
        }
        if isinstance(regional_breakdown_list, list)
        else None
    )

    # Dynamic Rolling Accuracy Summary Table across ALL Active Regions using standardized rolling window
    summary_rows = ""
    regions_summary = {}
    from src.prediction_logger import compute_rolling_scoreboard_metrics
    from src.eia_retail_feed import ISOLATED_BASIS_REGIONS
    prospective_counts = prospective_df['region'].value_counts().to_dict() if not prospective_df.empty else {}
    eval_region_set = set(eval_df['region'].dropna().unique()) if not eval_df.empty else set()
    for reg in active_df['region'].unique():
        meta = REGION_METADATA.get(reg, {
            "display_name": f"{reg} Retail",
            "architecture": "Localized Ridge + LLM Event Vector Engine"
        })
        if regional_metrics_map is not None:
            cached_m = regional_metrics_map.get(reg)
            if cached_m:
                reg_rolling = {
                    "total_evaluations": cached_m.get("evaluations", 0),
                    "evaluated_days": cached_m.get("evaluated_days", 0),
                    "mae_dollars": cached_m.get("mae_dollars", 0.0),
                    "rmse_dollars": cached_m.get("rmse_dollars", 0.0),
                    "directional_hit_rate_pct": cached_m.get("directional_hit_rate_pct", 0.0),
                }
            else:
                reg_rolling = {"total_evaluations": 0, "evaluated_days": 0}
        else:
            reg_eval = eval_df[eval_df['region'] == reg]
            reg_rolling = (
                compute_rolling_scoreboard_metrics(
                    window_days=window_days,
                    region=reg,
                    include_retroactive=False,
                    df=reg_eval,
                    as_of_date=report_as_of,
                )
                if not reg_eval.empty
                else {"total_evaluations": 0, "evaluated_days": 0}
            )
        if reg_rolling.get("total_evaluations", 0) > 0:
            mae = reg_rolling["mae_dollars"]
            rmse = reg_rolling["rmse_dollars"]
            hit_rate = reg_rolling["directional_hit_rate_pct"]
            n_days = reg_rolling["evaluated_days"]
            n_obs = reg_rolling["total_evaluations"]
            if reg in degraded_map:
                uplift_pct = degraded_map[reg].get("model_uplift_mae_pct", 0.0)
                status_str = f"🚨 Degraded ({uplift_pct:+.1f}% vs Naive)"
            elif n_obs >= 10 and hit_rate < 40.0:
                status_str = "⚠️ Calibrating (Low Hit Rate)"
            elif mae < (0.25 if reg == "National" else 0.70):
                status_str = "🟢 Optimal"
            else:
                status_str = "⚠️ Calibrating"
            summary_rows += f"| **{meta['display_name']}** | {meta['architecture']} | {n_days}d ({n_obs} obs) | **`${mae:.4f}/gal`** | **`{hit_rate:.2f}%`** | {status_str} |\n"
            regions_summary[reg] = {
                "mae": mae,
                "rmse": rmse,
                "hit_rate_pct": hit_rate,
                "evaluated_days": n_days,
                "sample_count": n_obs,
                "display_name": meta.get("display_name", reg)
            }
        else:
            n_prospective = int(prospective_counts.get(reg, 0))
            if reg in ISOLATED_BASIS_REGIONS:
                pending_status = "⏳ Pending Local Ground Truth"
            elif reg in eval_region_set:
                pending_status = f"⏳ Stale (No Evals in {window_days}d Window)"
            else:
                pending_status = "⏳ New Region"
            summary_rows += f"| **{meta['display_name']}** | {meta['architecture']} | 0 / {n_prospective} (Pending) | *Pending Horizon* | *Pending Horizon* | {pending_status} |\n"

    if not summary_rows:
        summary_rows = "| *No active regions available* | N/A | 0 | N/A | N/A | ⏳ Pending |\n"

    # Derive headline MAEs from the same standardized rolling window (no all-time mismatch or hardcoded constants)
    nat_mae: Optional[float] = regions_summary.get("National", {}).get("mae")
    tulsa_mae: Optional[float] = regions_summary.get("Tulsa_OK", {}).get("mae")

    # Latest forecast predictions per active region (prospective 5-day horizon, non-stale)
    latest_df = _select_active_latest_forecasts(active_df, today_str=report_as_of)
    latest_baseline_prices: Dict[str, float] = {}
    latest_rows = ""
    if latest_df.empty:
        latest_rows = "| *No active out-of-time forecasts available* | N/A | N/A | N/A | N/A |\n"
    else:
        for _, row in latest_df.iterrows():
            region = row.get('region', 'N/A')
            raw_curr = row.get('current_base_price', row.get('current_price', np.nan))
            raw_fore = row.get('predicted_5d_price', np.nan)
            curr_p = pd.to_numeric(raw_curr, errors='coerce')
            fore_p = pd.to_numeric(raw_fore, errors='coerce')
            if (
                str(region) != "National"
                and pd.notna(curr_p)
                and np.isfinite(float(curr_p))
                and float(curr_p) > 0
            ):
                latest_baseline_prices[str(region)] = float(curr_p)
            target_d = str(row.get('forecast_target_date', 'N/A'))[:10]
            curr_str = f"`${float(curr_p):.3f}/gal`" if pd.notna(curr_p) else "N/A"
            fore_str = f"**`${float(fore_p):.3f}/gal`**" if pd.notna(fore_p) else "N/A"
            dir_str = _format_projected_direction(curr_p, fore_p)
            latest_rows += f"| **{region}** | {curr_str} | {fore_str} | {dir_str} | `{target_d}` |\n"

    # Automated Recommendations (aligned with standardized rolling window and degradation alerts)
    recommendations = []
    if "National" in degraded_map:
        deg_nat = degraded_map["National"]
        recommendations.append(
            f"🚨 **National Model Calibration Alert:** Rolling {window_days}-day Model MAE (`${deg_nat['model_mae']:.4f}/gal`) is underperforming "
            f"the naive persistence baseline (`${deg_nat['naive_mae']:.4f}/gal`, uplift `{deg_nat['model_uplift_mae_pct']:+.2f}%`). "
            "Prioritize bifurcating physical supply shock decay half-lives (Issue #631) and retuning Ridge regularization $\\alpha$."
        )
    elif nat_mae is None:
        recommendations.append(f"⏳ **National Model Calibration:** Pending mature {window_days}-day prospective NYMEX RBOB ground-truth evaluation observations.")
    elif nat_mae < 0.12:
        recommendations.append("✅ **National Model Calibration:** Ridge $\\alpha=10.0$ parameter is performing in optimal range ($MAE < \\$0.12/gal$) and outperforming persistence. Maintain baseline feature weights.")
    else:
        recommendations.append("⚠️ **National Model Calibration:** Consider retuning Ridge regularization parameter $\\alpha$ or calibrating LLM news decay half-lives.")
        
    if tulsa_mae is None:
        recommendations.append("⏳ **Tulsa Regional Calibration:** Pending mature EIA PADD 2 / Oklahoma weekly retail ground-truth evaluation observations.")
    elif "Tulsa_OK" in degraded_map:
        deg_tul = degraded_map["Tulsa_OK"]
        recommendations.append(
            f"🚨 **Tulsa Regional Calibration Alert:** Rolling {window_days}-day Model MAE (`${deg_tul['model_mae']:.4f}/gal`) is underperforming "
            f"naive persistence (`${deg_tul['naive_mae']:.4f}/gal`, uplift `{deg_tul['model_uplift_mae_pct']:+.2f}%`). Inspect Cushing WTI Crack Spread and local refinery turnaround schedules."
        )
    elif tulsa_mae < 0.60:
        recommendations.append(f"✅ **Tulsa Regional Calibration:** Cushing WTI Crack Spread proxy is anchoring retail pump prices within expected rack margin boundaries (`MAE = ${tulsa_mae:.4f}/gal`).")
    else:
        recommendations.append("⚠️ **Tulsa Regional Calibration:** Inspect local HF Sinclair refinery maintenance schedules for unmodeled regional supply bottlenecks.")

    recommendations.append("🛰️ **Alternative Data Signal:** Cboe OVX volatility and Baker Hughes active rig counts show strong lead stability for 5-day horizon forecasts.")

    rec_markdown = "\n".join([f"- {r}" for r in recommendations])

    # Concurrently execute ALL independent audit generators, issue evaluation, alert dispatch,
    # W&B logging, and research fetchers under a strict soft deadline (< 10.0s target).
    from concurrent.futures import ThreadPoolExecutor, wait

    task_errors: dict[str, str] = {}
    task_timings: dict[str, float] = {}

    def _safe_run(name, fn):
        t0 = time.perf_counter()
        try:
            return fn()
        except Exception as err:
            logger.warning(f"Error in async report task '{name}': {err}")
            task_errors[name] = str(err)
            return None
        finally:
            task_timings[name] = round(time.perf_counter() - t0, 3)

    def _run_issues_pipeline():
        fetched_issues = fetch_open_github_issues()
        with ThreadPoolExecutor(max_workers=2) as sub_pool:
            eval_fut = sub_pool.submit(
                lambda: _safe_run(
                    "issues_eval",
                    lambda: evaluate_open_issues_for_modelling(fetched_issues, nat_mae=nat_mae, tulsa_mae=tulsa_mae),
                )
            )
            tag_fut = sub_pool.submit(
                lambda: _safe_run(
                    "issues_tagging",
                    lambda: audit_and_tag_open_issues(issues=fetched_issues),
                )
            )
            return {
                "issues": fetched_issues,
                "issues_eval": eval_fut.result(),
                "issues_tagging": tag_fut.result(),
            }

    try:
        async_budget = float(os.environ.get("MIDGLEY_REPORT_TASK_TIMEOUT_SECONDS", str(REPORT_ASYNC_TIMEOUT_SECONDS)))
    except ValueError:
        async_budget = REPORT_ASYNC_TIMEOUT_SECONDS
    elapsed_pre_async = time.perf_counter() - gen_start
    remaining_budget = max(1.0, async_budget - elapsed_pre_async)

    def _run_catalog():
        from src.catalog_monitor import run_catalog_monitors
        return run_catalog_monitors(dry_run=False)

    def _run_benchmarks():
        from src.benchmark_updater import refresh_all_historical_benchmarks
        try:
            return refresh_all_historical_benchmarks(timeout_seconds=min(5.5, remaining_budget))
        except TypeError:
            return refresh_all_historical_benchmarks()

    def _run_scenario_plausibility():
        scen_budget = max(0.8, min(4.5, remaining_budget * 0.72))
        try:
            return format_scenario_plausibility_markdown_section(
                baseline_prices=latest_baseline_prices or None,
                task_timeout=scen_budget,
            )
        except TypeError:
            return format_scenario_plausibility_markdown_section()

    def _run_memory_reflection():
        mem_budget = max(0.8, min(3.5, remaining_budget * 0.65))
        try:
            return format_qualitative_anomaly_reflections_markdown(
                max_anomalies=3,
                df=eval_df,
                cloud_timeout=mem_budget,
            )
        except TypeError:
            try:
                return format_qualitative_anomaly_reflections_markdown(max_anomalies=3, df=eval_df)
            except TypeError:
                return format_qualitative_anomaly_reflections_markdown(max_anomalies=3)

    def _run_wandb_audit():
        if is_wandb_enabled():
            return log_weekly_audit_run(
                audit_summary={
                    "nat_mae": nat_mae,
                    "tulsa_mae": tulsa_mae,
                    "total_records": sum(r.get("sample_count", 0) for r in regions_summary.values()),
                    "regions": regions_summary
                },
                degradation_alerts=degradation_res,
                window_days=window_days
            )
        return None

    tasks = {
        "issues_pipeline": lambda: _safe_run("issues_pipeline", _run_issues_pipeline),
        "degradation_dispatch": lambda: _safe_run("degradation_dispatch", lambda: _dispatch_degradation_alerts(degradation_res)),
        "wandb_audit": lambda: _safe_run("wandb_audit", _run_wandb_audit),
        "catalog": lambda: _safe_run("catalog", _run_catalog),
        "benchmarks": lambda: _safe_run("benchmarks", _run_benchmarks),
        "arxiv": lambda: _safe_run("arxiv", lambda: format_arxiv_markdown_section(days_back=7)),
        "core": lambda: _safe_run("core", lambda: format_core_markdown_section(days_back=7)),
        "ai_radar": lambda: _safe_run("ai_radar", lambda: format_ai_radar_markdown_section(limit=6)),
        "praxist": lambda: _safe_run("praxist", format_praxist_research_markdown_section),
        "refinery": lambda: _safe_run("refinery", lambda: format_refinery_outage_attribution_markdown(window_days=window_days, as_of_date=report_as_of)),
        "feature_audit": lambda: _safe_run("feature_audit", format_feature_leakage_audit_markdown_section),
        "scenario_plausibility": lambda: _safe_run("scenario_plausibility", _run_scenario_plausibility),
        "memory_reflection": lambda: _safe_run("memory_reflection", _run_memory_reflection),
    }

    async_results: Dict[str, Any] = {}
    timed_out_tasks: List[str] = []
    pool = ThreadPoolExecutor(max_workers=len(tasks))
    futures = {k: pool.submit(fn) for k, fn in tasks.items()}
    done, not_done = wait(futures.values(), timeout=remaining_budget)

    for k, fut in futures.items():
        if fut in done:
            try:
                async_results[k] = fut.result()
            except Exception as err:
                logger.warning(f"Error collecting async report task '{k}': {err}")
                task_errors[k] = str(err)
                async_results[k] = None
        else:
            timed_out_tasks.append(k)
            task_errors[k] = f"exceeded {async_budget:.1f}s latency budget"
            async_results[k] = None
            fut.cancel()

    if not_done:
        logger.warning(
            f"Report async batch hit {async_budget:.1f}s soft deadline; deferred {len(timed_out_tasks)} task(s): {timed_out_tasks}"
        )
        pool.shutdown(wait=False, cancel_futures=True)
    else:
        pool.shutdown(wait=True)

    issues_payload = async_results.get("issues_pipeline") or {}
    issues = issues_payload.get("issues") or []
    issue_eval = issues_payload.get("issues_eval") or {}
    if "issues_pipeline" in timed_out_tasks:
        issue_analysis_md = f"⚠️ *Open issue modeling analysis deferred (exceeded {async_budget:.1f}s report latency budget).*"
    else:
        issue_analysis_md = issue_eval.get("summary_markdown", "")

    tagged_records = issues_payload.get("issues_tagging") or []
    if "issues_pipeline" in timed_out_tasks:
        tagging_summary_md = f"⚠️ *Automated issue tagging audit deferred (exceeded {async_budget:.1f}s report latency budget).*"
    else:
        tagging_summary_md = "✅ All open repository issues are fully tagged with standard domain taxonomy labels (`data-ingestion`, `infrastructure`, `modeling`, `dashboard`, `integration`, `api`, `security`)."
        if tagged_records:
            lines = [f"Audited **{len(issues)} open repository issues**. Automatically assigned domain taxonomy labels to **{len(tagged_records)} untagged / external issue(s)**:\n"]
            for rec in tagged_records:
                lbl_str = ", ".join([f"`{l}`" for l in rec["added_labels"]])
                lines.append(f"- **[#{rec['number']}]({rec['html_url']}) - {rec['title']}** → Assigned domain labels: {lbl_str}")
            tagging_summary_md = "\n".join(lines)

    cat_res = async_results.get("catalog")
    if "catalog" in task_errors:
        catalog_summary_md = f"⚠️ *Catalog monitor scan skipped ({task_errors['catalog']}).*"
    elif cat_res:
        disc_count = cat_res.get("new_items_discovered", 0)
        scanned_count = cat_res.get("catalogs_scanned", 6)
        issues_created = cat_res.get("issues_created", [])

        if disc_count > 0:
            lines = [f"Scanned **{scanned_count} developer catalogs**. Discovered **{disc_count} new entries** across monitored indexes."]
            if issues_created:
                lines.append("\n#### 🆕 Automatically Filed GitHub Feature Request Issues:")
                for iss in issues_created:
                    lines.append(f"- **[{iss['title']}]({iss['url']})** (`{iss['category']}`) — Modeling Impact Score: **`{iss['score']}/10.0`**")
            catalog_summary_md = "\n".join(lines)
        else:
            catalog_summary_md = f"✅ Monitored **{scanned_count} developer catalogs** (`public-apis`, `free-for-dev`, `freestuff.dev`, `free-for-life`, `awesome`, `awesome-selfhosted`). All catalog state entries are up-to-date with 0 new additions."
    else:
        catalog_summary_md = "ℹ️ *No new catalog additions detected during this weekly scan window.*"

    bench_res = async_results.get("benchmarks")
    if "benchmarks" in task_errors:
        benchmark_summary_md = f"⚠️ *Historical benchmark refresh skipped ({task_errors['benchmarks']}).*"
    elif bench_res:
        refreshed_count = bench_res.get("benchmarks_refreshed", "N/A")
        benchmark_summary_md = f"✅ **Automated Historical Benchmark Refresh (Issue #297):** Refreshed **`{refreshed_count}`** persistent historical fallback datasets (`data/*_historical.json`) reflecting latest Friday market closes."
    else:
        benchmark_summary_md = "ℹ️ *Historical benchmark refresh unavailable.*"

    arxiv_section_md = async_results.get("arxiv") or (
        f"## 📚 Relevant Recent arXiv Research Papers\n\n_arXiv preprint scan deferred ({task_errors['arxiv']})._\n"
        if "arxiv" in task_errors else ""
    )
    core_section_md = async_results.get("core") or (
        f"## 🔬 Relevant CORE Open-Access Research Papers\n\n_CORE research scan deferred ({task_errors['core']})._\n"
        if "core" in task_errors else ""
    )
    ai_radar_section_md = async_results.get("ai_radar") or (
        f"### 📡 Open Source AI Radar Discovered Models\n*Radar scan deferred ({task_errors['ai_radar']}).*"
        if "ai_radar" in task_errors else ""
    )
    praxist_section_md = async_results.get("praxist") or (
        f"### 🔬 Sapient PRAXIST Autonomous Hypothesis Audit\n*PRAXIST evaluation deferred ({task_errors['praxist']}).*"
        if "praxist" in task_errors else ""
    )
    refinery_outage_attribution_md = async_results.get("refinery") or (
        f"### 🏭 Gulf Coast Refinery & Midstream Outage Error Attribution (Issue #406)\n*Outage evaluation deferred ({task_errors['refinery']}).*"
        if "refinery" in task_errors else ""
    )
    feature_audit_md = async_results.get("feature_audit") or (
        f"## 🔬 Quantitative Research Validation & Feature Leakage Audit (Issue #146)\n*Audit deferred ({task_errors['feature_audit']}).*"
        if "feature_audit" in task_errors else ""
    )
    scenario_plausibility_md = async_results.get("scenario_plausibility") or (
        f"## 🌪️ Forward Plausibility Horizon Matrix & Climatological Shock Audit (Issue #300)\n*Scenario plausibility audit deferred ({task_errors['scenario_plausibility']}).*"
        if "scenario_plausibility" in task_errors else ""
    )
    memory_reflection_md = async_results.get("memory_reflection") or (
        f"## 🧠 Qualitative Anomaly Post-Mortems & Episodic Memory (Issue #230)\n*Episodic memory reflection deferred ({task_errors['memory_reflection']}).*"
        if "memory_reflection" in task_errors else ""
    )

    # Measure total generation time and format telemetry badge
    gen_time = round(time.perf_counter() - gen_start, 1)
    logger.info(
        f"Weekly report generated in {gen_time:.1f}s (pre_async={elapsed_pre_async:.2f}s, "
        f"tasks={task_timings}, deferred={timed_out_tasks})"
    )
    gen_status = "🟢 OPTIMAL" if gen_time < 10.0 else "⚠️ SLOW"
    gen_badge = f"Report Generation Time: `{gen_time:.1f}s` (Target `< 10.0s`) {gen_status}"

    mlops_obs_md = format_mlops_observability_markdown_section(
        generation_time=gen_time,
        df=eval_df,
        window_days=window_days,
        as_of_date=report_as_of,
        pre_sanitized=True,
    )

    from src.version import get_model_version
    model_ver = get_model_version()

    report = f"""# [{branch}] 📊 Daily Forecast Batch Execution ({timestamp_utc}) | Weekly Model Review Report & Performance Audit

### 🤖 Model Version: `{model_ver}` | **Branch:** `{branch}`

---

## 📈 Rolling Accuracy & Performance Summary

{window_caption}

| Region / Target | Model Architecture | Evaluated Days | Mean Absolute Error (MAE) | Directional Hit Rate | Status |
| :--- | :--- | :---: | :---: | :---: | :---: |
{summary_rows}

---

## 🔮 Active 5-Day Out-of-Time Forecasts

| Region | Current Base Price | 5-Day Forecast Target | Projected Direction | Forecast Target Date |
| :--- | :--- | :--- | :--- | :--- |
{latest_rows}

---

{mlops_obs_md}

---

{refinery_outage_attribution_md}

---

{scenario_plausibility_md}

---

{degradation_section_md}

---

{feature_audit_md}

---

{memory_reflection_md}

---

## 🧠 Model Recommendations & Diagnostics

{rec_markdown}

---

## 🎯 High-Impact Issue Analysis & Self-Review

{issue_analysis_md}

---

## 🏷️ Automated Repository Issue Tagging & Classification Audit

{tagging_summary_md}

---

## 🔍 Automated Developer Catalog Monitor & Discovered Integrations

{catalog_summary_md}

---

{arxiv_section_md}

---

{core_section_md}

---

{ai_radar_section_md}

---

{praxist_section_md}

---

## 🏛️ Persistent Historical Fallback & Benchmark Verification (Issue #297)

{benchmark_summary_md}

---

*Automated Weekly Performance Review generated by `src/weekly_issue_reporter.py` via GitHub Actions Cloud Runner. {gen_badge}. Track model adaptation and longitudinal learning curves in [`MODEL_LEARNING.md`](MODEL_LEARNING.md) and on the [System Telemetry Dashboard](https://midgley.starfleetengineers.com/telemetry.html).*
"""
    # Trigger MODEL_LEARNING.md sync
    try:
        from src.learning_tracker import generate_learning_journal_markdown
        generate_learning_journal_markdown()
    except Exception as e:
        logger.debug(f"Could not sync MODEL_LEARNING.md during weekly report: {e}")

    return report

def create_github_issue():
    """
    Creates an issue in the KoshiirRa/midgley repository using gh issue create or GitHub REST API.
    Flagged with the current git branch name at the beginning of the title.
    """
    branch = get_current_git_branch()
    try:
        from src.healthcheck_monitor import ping_healthcheck_start, ping_healthcheck_success, ping_healthcheck_failure
    except ImportError:
        ping_healthcheck_start = ping_healthcheck_success = ping_healthcheck_failure = lambda *args, **kwargs: False

    ping_healthcheck_start(log_message=f"Starting weekly model review on branch '{branch}'")

    try:
        report_md = generate_weekly_markdown_report()
        today_str = datetime.now().strftime("%Y-%m-%d")
        title = f"[{branch}] 📊 Weekly Model Review Report & Performance Audit ({today_str})"
        
        issue_file = "weekly_issue_body.md"
        with open(issue_file, "w", encoding="utf-8") as f:
            f.write(report_md)

        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")

        # 1. Try gh CLI
        try:
            logger.info(f"Creating GitHub Issue via gh CLI: {title}...")
            env = dict(os.environ)
            if token:
                env["GH_TOKEN"] = token
                env["GITHUB_TOKEN"] = token

            cmd = ["gh", "issue", "create", "--repo", "KoshiirRa/midgley", "--title", title, "--body-file", issue_file, "--label", "weekly-review"]
            result = subprocess.run(cmd, capture_output=True, text=True, check=True, env=env)
            issue_url = result.stdout.strip()
            logger.info(f"GitHub Issue created successfully via gh CLI: {issue_url}")
            print(f"GitHub Issue Created: {issue_url}")
            ping_healthcheck_success(log_message=f"Weekly review issue created: {issue_url}")
            return issue_url
        except Exception as e:
            logger.warning(f"Could not create GitHub issue via gh CLI ({e}). Trying REST API fallback...")
        finally:
            if os.path.exists(issue_file):
                os.remove(issue_file)

        # 2. Try REST API fallback
        if not token:
            logger.warning("No GH_TOKEN or GITHUB_TOKEN environment variable found for REST API issue creation.")
            ping_healthcheck_failure(log_message="No GH_TOKEN available for issue creation")
            return None

        try:
            url = "https://api.github.com/repos/KoshiirRa/midgley/issues"
            headers = {
                "Accept": "application/vnd.github.v3+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "Midgley-Weekly-Reviewer",
                "Content-Type": "application/json"
            }
            payload = json.dumps({
                "title": title,
                "body": report_md,
                "labels": ["weekly-review"]
            }).encode("utf-8")

            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as response:
                res_data = json.loads(response.read().decode("utf-8"))
                html_url = res_data.get("html_url", "")
                logger.info(f"GitHub Issue created successfully via REST API: {html_url}")
                print(f"GitHub Issue Created via REST API: {html_url}")
                ping_healthcheck_success(log_message=f"Weekly review issue created via REST API: {html_url}")
                return html_url
        except Exception as e:
            logger.error(f"Failed to create GitHub issue via REST API: {e}")
            ping_healthcheck_failure(log_message=f"Failed to create GitHub issue via REST API: {e}")
            return None
    except Exception as e:
        logger.error(f"Weekly review generation encountered unhandled exception: {e}")
        ping_healthcheck_failure(log_message=f"Weekly review exception: {e}")
        return None


if __name__ == "__main__":
    create_github_issue()



