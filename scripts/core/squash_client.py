"""
SquashTM Client & Shared Campaign/Iteration Helpers.
Handles authentication, session cookies, XSRF token synchronization,
and campaign/iteration test plan queries.
"""

from __future__ import annotations

import atexit
import csv
import http.cookiejar
import json
import os
import re
from typing import Any
from urllib.parse import urlparse

import requests

from scripts.core.cli import print_error, print_info, print_success, print_warn
from scripts.core.config import COOKIE_FILE, CSV_DIR, get_squash_config


def get_origin(base_url: str) -> str:
    """Extract scheme + host:port for Origin header."""
    parsed = urlparse(base_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return base_url.rstrip("/")


def get_squash_workspace_url(base_url: str) -> str:
    """Return base path containing /squash for UI referer URLs."""
    clean = base_url.rstrip("/")
    if clean.endswith("/squash"):
        return clean
    return f"{clean}/squash"


def get_squash_display_workspace_url(base_url: str | None = None) -> str:
    """
    Return base workspace URL for user-facing display/CSV links,
    preferring `squashtm.host` from credential_tools.json and falling back to `base_url` / `url`.
    """
    host = ""
    cfg_url = ""
    try:
        sq_cfg = get_squash_config()
        host = str(sq_cfg.get("host") or "").strip().rstrip("/")
        cfg_url = str(sq_cfg.get("url") or "").strip().rstrip("/")
    except Exception:
        pass

    display_base = host or (base_url or "").strip().rstrip("/") or cfg_url
    return get_squash_workspace_url(display_base)


def refresh_xsrf(session: requests.Session) -> None:
    """Keep x-xsrf-token header in sync with current session cookies."""
    token = session.cookies.get("XSRF-TOKEN")
    if token:
        session.headers.update({"x-xsrf-token": token})


def cleanup_cookies() -> None:
    """Remove temporary cookie files on exit."""
    for path in {COOKIE_FILE, "cookies.txt", "cookies_export.txt", "cookies_custom_field.txt"}:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


atexit.register(cleanup_cookies)


def login_squash(session: requests.Session, sq_cfg: dict[str, str] | None = None) -> bool:
    """
    Authenticate against SquashTM:
    1. GET {BASE_URL}/login to obtain initial XSRF-TOKEN cookie
    2. POST {BASE_URL}/backend/login with username & password
    """
    cfg = sq_cfg or get_squash_config()
    base_url = cfg["url"]
    username = cfg["username"]
    password = cfg["password"]

    print_info(f"Menghubungkan ke SquashTM ({base_url}) sebagai '{username}'...")

    if not base_url or not username or not password:
        print_error(
            "Konfigurasi SquashTM (url, username, password) belum lengkap di credential_tools.json."
        )
        return False

    # 1. Handshake
    try:
        r = session.get(f"{base_url}/login", timeout=20)
        if r.status_code != 200:
            print_error(f"Handshake gagal: HTTP {r.status_code}")
            return False
    except Exception as e:
        print_error(f"Gagal mengakses halaman login SquashTM: {e}")
        return False

    token = session.cookies.get("XSRF-TOKEN")
    if not token:
        print_error("Tidak dapat memperoleh XSRF-TOKEN dari handshake awal.")
        return False

    # 2. Login POST
    headers = {
        "accept": "application/json, text/plain, */*",
        "x-xsrf-token": token,
        "content-type": "application/x-www-form-urlencoded",
    }
    data = {
        "username": username,
        "password": password,
    }

    try:
        r = session.post(f"{base_url}/backend/login", headers=headers, data=data, timeout=20)
        if r.status_code in [200, 204]:
            print_success(f"Login SquashTM berhasil sebagai '{username}'.")
            try:
                cj = http.cookiejar.MozillaCookieJar(COOKIE_FILE)
                for c in session.cookies:
                    cj.set_cookie(c)
                cj.save(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
            return True
        print_error(f"Login SquashTM gagal: HTTP {r.status_code} - {r.text[:200]}")
        return False
    except Exception as e:
        print_error(f"Exception saat POST login SquashTM: {e}")
        return False


def get_squash_session() -> tuple[requests.Session | None, str]:
    """
    Create a fresh requests.Session, authenticate against SquashTM,
    and return (session, base_url).
    """
    sq_cfg = get_squash_config()
    base_url = sq_cfg["url"]

    session = requests.Session()
    session.headers.update(
        {
            "user-agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
            )
        }
    )

    cleanup_cookies()

    if login_squash(session, sq_cfg):
        origin = get_origin(base_url)
        session.headers.update(
            {
                "accept": "application/json, text/plain, */*",
                "content-type": "application/json",
                "origin": origin,
                "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
            }
        )
        return session, base_url
    return None, base_url


# =============================================================================
# CAMPAIGN -> ITERATION ID HELPERS
# =============================================================================
def parse_iteration_ids_from_statistics_payload(data: dict[str, Any]) -> list[int]:
    """Extract iteration IDs from progressionStatistics.scheduledIterations[*].id."""
    prog = data.get("progressionStatistics")
    if prog is None:
        raise ValueError(
            "Key 'progressionStatistics' tidak ditemukan pada response statistics. "
            f"Keys tersedia: {list(data.keys())}"
        )
    scheduled = prog.get("scheduledIterations")
    if not isinstance(scheduled, list):
        raise ValueError("'scheduledIterations' tidak ditemukan atau bukan list.")

    ids: list[int] = []
    for item in scheduled:
        if isinstance(item, dict) and item.get("id") is not None:
            ids.append(int(item["id"]))
    return ids


def fetch_iteration_ids_for_campaign(
    session: requests.Session,
    campaign_id: int,
    base_url: str | None = None,
) -> list[int]:
    """POST /backend/campaign-view/{campaign_id}/statistics to get scheduled iteration IDs."""
    resolved_base_url = base_url or get_squash_config()["url"]
    refresh_xsrf(session)
    origin = get_origin(resolved_base_url)
    workspace_url = get_squash_workspace_url(resolved_base_url)

    url = f"{resolved_base_url}/backend/campaign-view/{campaign_id}/statistics"
    payload = {"lastExecutionScope": True}
    headers = {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "origin": origin,
        "referer": f"{workspace_url}/campaign-workspace/campaign/{campaign_id}/dashboard?anchor=dashboard",
        "x-xsrf-token": session.cookies.get("XSRF-TOKEN") or "",
    }

    try:
        resp = session.post(url, json=payload, headers=headers, timeout=30)
        if resp.status_code != 200:
            print_error(f"Request campaign statistics gagal: HTTP {resp.status_code}")
            return []
        data = resp.json()
        ids = parse_iteration_ids_from_statistics_payload(data)
        if ids:
            print_success(f"Ditemukan {len(ids)} iteration dari statistics Campaign {campaign_id}: {ids}")
        return ids
    except Exception as e:
        print_error(f"Gagal mengambil iteration IDs dari statistics Campaign {campaign_id}: {e}")
        return []


def _extract_iteration_ids_recursive(node: Any) -> list[int]:
    """Recursively search for iteration IDs in SquashTM campaign tree response."""
    results: list[int] = []
    if isinstance(node, list):
        for item in node:
            results.extend(_extract_iteration_ids_recursive(item))
    elif isinstance(node, dict):
        node_id = node.get("id")
        node_type = str(node.get("type") or node.get("nodeType") or "").lower()

        if node_id is not None:
            node_id_str = str(node_id)
            if "iteration" in node_id_str.lower() or node_type == "iteration":
                m = re.search(r"\d+", node_id_str)
                if m:
                    results.append(int(m.group()))

        for key in ["children", "content", "nodes", "dataRows", "data"]:
            if key in node and isinstance(node[key], (list, dict)):
                results.extend(_extract_iteration_ids_recursive(node[key]))
    return results


def fetch_iteration_ids_from_campaign_tree(
    session: requests.Session,
    campaign_id: int,
    base_url: str | None = None,
) -> list[int]:
    """
    GET /backend/campaign-tree/Campaign-{campaign_id}/content
    with automatic fallback to campaign statistics API.
    """
    resolved_base_url = base_url or get_squash_config()["url"]
    refresh_xsrf(session)
    workspace_url = get_squash_workspace_url(resolved_base_url)

    url = f"{resolved_base_url}/backend/campaign-tree/Campaign-{campaign_id}/content"
    headers = {
        "accept": "application/json, text/plain, */*",
        "referer": f"{workspace_url}/campaign-workspace/campaign/{campaign_id}/content?anchor=information",
        "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
    }

    try:
        r = session.get(url, headers=headers, timeout=30)
        if r.status_code == 200:
            data = r.json()
            raw_ids = _extract_iteration_ids_recursive(data)
            iteration_ids: list[int] = []
            for iid in raw_ids:
                if iid not in iteration_ids:
                    iteration_ids.append(iid)
            if iteration_ids:
                print_success(
                    f"Ditemukan {len(iteration_ids)} iteration via campaign-tree: {iteration_ids}"
                )
                return iteration_ids
        else:
            print_warn(f"campaign-tree mengembalikan HTTP {r.status_code}")
    except Exception as e:
        print_warn(f"Error saat akses campaign-tree: {e}")

    print_info("Mencoba fallback ke endpoint campaign statistics...")
    return fetch_iteration_ids_for_campaign(session, campaign_id, resolved_base_url)


def save_iteration_ids_csv(
    iteration_ids: list[int],
    campaign_id: int,
    output_dir: str | None = None,
) -> str:
    """Save list_iteration_ids_{campaign_id}.csv into output_dir."""
    out_dir = output_dir or CSV_DIR
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"list_iteration_ids_{campaign_id}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["iteration_id"])
        for iid in iteration_ids:
            w.writerow([iid])
    print_info(f"Daftar Iteration ID disimpan ke: {path}")
    return path


# =============================================================================
# EXECUTION & STEP STATUS HELPERS
# =============================================================================
def get_last_execution_id(
    session: requests.Session,
    base_url: str,
    test_plan_item_id: int | str,
) -> int | None:
    """Ambil ID execution terakhir yang sudah ada pada TestPlanItem_ID."""
    refresh_xsrf(session)
    url = f"{base_url}/api/rest/latest/test-plan-items/{test_plan_item_id}/executions"
    resp = session.get(url, timeout=30)
    if resp.status_code == 200:
        data = resp.json() or {}
        execs = data.get("_embedded", {}).get("executions", [])
        if isinstance(execs, list) and execs:
            sorted_execs = sorted(execs, key=lambda x: int(x.get("id") or 0))
            last_id = sorted_execs[-1].get("id")
            if last_id is not None:
                return int(last_id)
    return None


def create_execution_via_rest(
    session: requests.Session,
    base_url: str,
    test_plan_item_id: int | str,
) -> int:
    """Buat execution baru via SquashTM REST API dan kembalikan ID-nya."""
    refresh_xsrf(session)
    url = f"{base_url}/api/rest/latest/test-plan-items/{test_plan_item_id}/executions"
    resp = session.post(url, json={"_type": "execution"}, timeout=30)
    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Gagal membuat execution via REST API untuk TPI {test_plan_item_id} "
            f"(HTTP {resp.status_code}): {resp.text[:200]}"
        )
    data = resp.json() or {}
    exec_id = data.get("id")
    if exec_id is None:
        raise RuntimeError(
            f"Response REST API pembuatan execution untuk TPI {test_plan_item_id} tidak mengandung 'id'."
        )
    return int(exec_id)


def update_execution_detail(
    session: requests.Session,
    base_url: str,
    test_plan_item_id: int | str,
    status: str,
) -> dict[str, Any]:
    """
    Buat atau ambil execution untuk TestPlanItem_ID, update seluruh execution_steps
    ke `status`, lalu PATCH execution_status pada execution utama.
    """
    status_norm = str(status).strip().upper()
    exec_id: int | None = None

    # 1. Ambil / Buat Execution ID
    if status_norm == "RUNNING":
        exec_id = get_last_execution_id(session, base_url, test_plan_item_id)
        if not exec_id:
            exec_id = create_execution_via_rest(session, base_url, test_plan_item_id)
    else:
        refresh_xsrf(session)
        res_new = session.post(
            f"{base_url}/backend/test-plan-item/{test_plan_item_id}/new-manual-execution",
            json={},
            timeout=30,
        )
        if res_new.status_code in (200, 201):
            try:
                body = res_new.json()
            except ValueError:
                body = None

            if isinstance(body, dict):
                raw_id = body.get("id") or body.get("executionId")
            elif isinstance(body, int) and not isinstance(body, bool):
                raw_id = body
            else:
                raw_id = None

            exec_id = int(raw_id) if raw_id is not None else None
            if not exec_id:
                exec_id = get_last_execution_id(session, base_url, test_plan_item_id)
        else:
            print_warn(
                f"  new-manual-execution mengembalikan HTTP {res_new.status_code} "
                f"untuk TPI {test_plan_item_id}, fallback ke REST API..."
            )
            exec_id = create_execution_via_rest(session, base_url, test_plan_item_id)

    if not exec_id:
        raise RuntimeError(
            f"Gagal mendapatkan execution ID untuk TestPlanItem {test_plan_item_id}"
        )

    # 2. Update Semua Step
    refresh_xsrf(session)
    res_exec = session.get(f"{base_url}/api/rest/latest/executions/{exec_id}", timeout=30)
    updated_steps_count = 0
    total_steps_count = 0
    step_errors: list[str] = []

    if res_exec.status_code == 200:
        exec_data = res_exec.json() or {}
        steps = exec_data.get("execution_steps") or []
        total_steps_count = len(steps)

        for step in steps:
            step_id = step.get("id")
            if not step_id:
                continue

            refresh_xsrf(session)
            res_step = session.post(
                f"{base_url}/backend/execution-step/{step_id}/status",
                params={"executionId": exec_id},
                json={"executionStatus": status_norm},
                timeout=30,
            )
            if res_step.status_code in (200, 201, 204):
                updated_steps_count += 1
            else:
                step_errors.append(f"step {step_id}: HTTP {res_step.status_code}")

        if step_errors:
            print_warn(
                f"  Beberapa step gagal diupdate pada Execution {exec_id}: "
                f"{', '.join(step_errors)}"
            )
    else:
        print_warn(
            f"  Gagal mengambil daftar execution_steps untuk Execution {exec_id} "
            f"(HTTP {res_exec.status_code})"
        )

    # 3. Update Status Execution Utama
    refresh_xsrf(session)
    res_patch = session.patch(
        f"{base_url}/api/rest/latest/executions/{exec_id}",
        json={"_type": "execution", "execution_status": status_norm},
        timeout=30,
    )
    if res_patch.status_code not in (200, 201):
        raise RuntimeError(
            f"Gagal PATCH execution {exec_id} (HTTP {res_patch.status_code}): "
            f"{res_patch.text[:200]}"
        )

    return {
        "exec_id": exec_id,
        "updated_steps_count": updated_steps_count,
        "total_steps_count": total_steps_count,
        "step_errors": step_errors,
    }
