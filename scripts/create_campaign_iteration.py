#!/usr/bin/env python3
"""
Fitur 9: Create Campaign & Iteration from Test Case Folder di SquashTM.

Alur Proses:
  1. Login ke SquashTM menggunakan credential dari `credential_tools.json`.
  2. Menerima URL / ID folder test case EPIC dan URL / ID folder execution tujuan.
  3. Mendeteksi folder STORY (sub-folder langsung di bawah EPIC) serta struktur folder
     nested hingga menemukan folder Task QA yang ditandai tag `[QA]`.
  4. Mengambil seluruh test case non-OBSOLETE di dalam setiap folder Task QA
     (menggunakan `POST /backend/search/test-case` dengan fallback otomatis ke tree).
  5. Membuat Campaign baru sesuai nama folder STORY di bawah folder execution tujuan
     (atau memakai Campaign yang sudah ada jika namanya sama).
  6. Membuat Iteration baru sesuai nama folder Task QA di bawah Campaign tersebut
     (atau memakai Iteration yang sudah ada jika namanya sama).
  7. Memasukkan test case non-OBSOLETE yang belum ada ke dalam Iteration test plan
     melalui `POST /backend/iteration/{iteration_id}/test-plan-items`.
  8. Menyimpan laporan eksekusi ke `data_files/csv/`.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
import os
import re
import sys
import time
from typing import Any

import requests

# Pastikan PROJECT_ROOT terdaftar di sys.path jika dieksekusi langsung
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_SCRIPT_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from scripts.core.cli import (
    Color,
    print_banner,
    print_error,
    print_info,
    print_section,
    print_success,
    print_warn,
    prompt_bool,
    prompt_text,
)
from scripts.core.config import CSV_DIR, ensure_data_dirs
from scripts.core.squash_client import (
    cleanup_cookies,
    get_origin,
    get_squash_display_workspace_url,
    get_squash_session,
    get_squash_workspace_url,
    refresh_xsrf,
)

DEFAULT_QA_TAG = "[QA]"
DEFAULT_DELAY = 0.2
SEARCH_PAGE_SIZE = 1000
ADD_ITEMS_BATCH_SIZE = 100

TEST_CASE_SEARCH_PAYLOAD_TEMPLATE: dict[str, Any] = {
    "gridRequest": 1,
    "size": SEARCH_PAGE_SIZE,
    "page": 0,
    "allowedPageSizes": [25, 50, 100, 500, 1000],
    "active": True,
    "fixedPaginationSize": False,
    "showAll": False,
    "sort": [
        {
            "property": "projectName",
            "direction": "ASC",
            "columnPrototype": "TEST_CASE_PROJECT_NAME",
        },
        {
            "property": "reference",
            "direction": "ASC",
            "columnPrototype": "TEST_CASE_REFERENCE",
        },
        {
            "property": "name",
            "direction": "ASC",
            "columnPrototype": "TEST_CASE_NAME",
        },
    ],
    "filterValues": [],
    "scope": [],
    "extendedHighLvlReqScope": True,
    "simplifiedColumnDisplayGridIds": ["test-case-all"],
    "gridId": "test-case-detail",
    "searchOnMultiColumns": False,
}


def _normalize_name(name: str) -> str:
    """Normalisasi nama entity untuk pencocokan case-insensitive."""
    return re.sub(r"\s+", " ", str(name or "").strip()).lower()


def _strip_reference_prefix(name: str, reference: str) -> str:
    """
    Hapus prefix `"{reference} - "` yang ditambahkan SquashTM pada `NAME` di campaign-tree.
    """
    clean_name = str(name or "").strip()
    clean_ref = str(reference or "").strip()
    if clean_ref:
        prefix = f"{clean_ref} - "
        if clean_name.startswith(prefix):
            return clean_name[len(prefix) :].strip()
    return clean_name


def _build_path_from_breadcrumbs(breadcrumbs: Any, name: str) -> str:
    """Bangun path `/Library/.../Folder` dari array `breadcrumbs` dan nama node."""
    parts: list[str] = []
    if isinstance(breadcrumbs, list):
        for b in breadcrumbs:
            if isinstance(b, dict):
                bname = str(b.get("name") or "").strip()
                if bname:
                    parts.append(bname)
    clean_name = str(name or "").strip()
    if clean_name:
        parts.append(clean_name)
    return "/" + "/".join(parts) if parts else ""


def parse_test_case_folder_id(raw: str) -> int | None:
    """
    Ekstrak numeric folder ID dari URL SquashTM (`.../test-case-folder/{id}...`),
    node reference (`TestCaseFolder-{id}`), atau angka murni (`{id}`).
    """
    clean = str(raw or "").strip()
    if not clean:
        return None

    url_match = re.search(r"test-case-folder/(\d+)", clean, re.IGNORECASE)
    if url_match:
        return int(url_match.group(1))

    node_match = re.match(r"^TestCaseFolder-(\d+)$", clean, re.IGNORECASE)
    if node_match:
        return int(node_match.group(1))

    if clean.isdigit():
        return int(clean)

    return None


def parse_campaign_folder_id(raw: str) -> int | None:
    """
    Ekstrak numeric folder ID dari URL SquashTM (`.../campaign-folder/{id}...`),
    node reference (`CampaignFolder-{id}`), atau angka murni (`{id}`).
    """
    clean = str(raw or "").strip()
    if not clean:
        return None

    url_match = re.search(r"campaign-folder/(\d+)", clean, re.IGNORECASE)
    if url_match:
        return int(url_match.group(1))

    node_match = re.match(r"^CampaignFolder-(\d+)$", clean, re.IGNORECASE)
    if node_match:
        return int(node_match.group(1))

    if clean.isdigit():
        return int(clean)

    return None


def is_qa_task_folder(folder_name: str, qa_tag: str = DEFAULT_QA_TAG) -> bool:
    """Cek apakah nama folder mengandung tag Task QA (default `[QA]`, case-insensitive)."""
    tag = str(qa_tag or DEFAULT_QA_TAG).strip().lower()
    if not tag:
        return False
    return tag in str(folder_name or "").lower()


def fetch_test_case_folder_info(
    session: requests.Session,
    base_url: str,
    folder_id: int,
) -> dict[str, Any]:
    """Ambil metadata folder test case dari `/backend/test-case-folder-view/{folder_id}`."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    display_ws = get_squash_display_workspace_url(base_url)

    resp = session.get(
        f"{base_url}/backend/test-case-folder-view/{folder_id}",
        params={"frontEndErrorIsHandled": "true"},
        headers={
            "accept": "application/json, text/plain, */*",
            "referer": f"{api_ws}/test-case-workspace/test-case-folder/{folder_id}",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gagal mengambil info folder test case ID {folder_id}: HTTP {resp.status_code} - {resp.text[:200]}"
        )

    data = resp.json() or {}
    name = str(data.get("name") or f"TestCaseFolder-{folder_id}").strip()
    breadcrumbs = data.get("breadcrumbs") or []
    return {
        "id": int(data.get("id") or folder_id),
        "name": name,
        "project_id": data.get("projectId"),
        "breadcrumbs": breadcrumbs,
        "path": _build_path_from_breadcrumbs(breadcrumbs, name),
        "url": f"{display_ws}/test-case-workspace/test-case-folder/{folder_id}/content?anchor=dashboard",
    }


def fetch_campaign_folder_info(
    session: requests.Session,
    base_url: str,
    folder_id: int,
) -> dict[str, Any]:
    """Ambil metadata folder execution/campaign dari `/backend/campaign-folder-view/{folder_id}`."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    display_ws = get_squash_display_workspace_url(base_url)

    resp = session.get(
        f"{base_url}/backend/campaign-folder-view/{folder_id}",
        params={"frontEndErrorIsHandled": "true"},
        headers={
            "accept": "application/json, text/plain, */*",
            "referer": f"{api_ws}/campaign-workspace/campaign-folder/{folder_id}",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gagal mengambil info folder execution ID {folder_id}: HTTP {resp.status_code} - {resp.text[:200]}"
        )

    data = resp.json() or {}
    name = str(data.get("name") or f"CampaignFolder-{folder_id}").strip()
    breadcrumbs = data.get("breadcrumbs") or []
    return {
        "id": int(data.get("id") or folder_id),
        "name": name,
        "project_id": data.get("projectId"),
        "breadcrumbs": breadcrumbs,
        "path": _build_path_from_breadcrumbs(breadcrumbs, name),
        "url": f"{display_ws}/campaign-workspace/campaign-folder/{folder_id}/content?anchor=dashboard",
    }


def fetch_test_case_folder_children(
    session: requests.Session,
    base_url: str,
    folder_id: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Ambil child langsung (sub-folder dan test case) dari
    `GET /backend/test-case-tree/TestCaseFolder-{folder_id}/content`.
    """
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    parent_row_id = f"TestCaseFolder-{folder_id}"

    resp = session.get(
        f"{base_url}/backend/test-case-tree/{parent_row_id}/content",
        headers={
            "accept": "application/json, text/plain, */*",
            "referer": f"{api_ws}/test-case-workspace/test-case-folder/{folder_id}/content?anchor=dashboard",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gagal membaca isi folder test case {folder_id}: HTTP {resp.status_code} - {resp.text[:200]}"
        )

    rows = (resp.json() or {}).get("dataRows", [])
    child_folders: list[dict[str, Any]] = []
    direct_test_cases: list[dict[str, Any]] = []

    for row in rows:
        if row.get("parentRowId") != parent_row_id:
            continue
        rid = str(row.get("id") or "")
        rdata = row.get("data") or {}
        if rid.startswith("TestCaseFolder-"):
            fid = rdata.get("TCLN_ID")
            if fid is None:
                m = re.search(r"(\d+)", rid)
                fid = int(m.group(1)) if m else 0
            child_folders.append(
                {
                    "folder_id": int(fid),
                    "name": str(rdata.get("NAME") or rdata.get("name") or "").strip(),
                    "child_count": int(rdata.get("CHILD_COUNT") or 0),
                }
            )
        elif rid.startswith("TestCase-"):
            tc_id = rdata.get("TCLN_ID")
            if tc_id is None:
                m = re.search(r"(\d+)", rid)
                tc_id = int(m.group(1)) if m else 0
            direct_test_cases.append(
                {
                    "tc_id": int(tc_id),
                    "name": str(rdata.get("NAME") or rdata.get("name") or "").strip(),
                    "status": str(rdata.get("TC_STATUS") or "").strip().upper(),
                }
            )

    return child_folders, direct_test_cases


def discover_qa_folders_under_story(
    session: requests.Session,
    base_url: str,
    story_folder_id: int,
    story_name: str,
    qa_tag: str = DEFAULT_QA_TAG,
) -> list[dict[str, Any]]:
    """
    Telusuri sub-folder di bawah STORY secara rekursif (DFS berurutan) untuk menemukan
    seluruh folder Task QA yang mengandung tag `[QA]`.
    """
    qa_folders: list[dict[str, Any]] = []
    visited: set[int] = set()

    def _walk(current_folder_id: int, trail: list[str]) -> None:
        if current_folder_id in visited:
            return
        visited.add(current_folder_id)

        child_folders, _ = fetch_test_case_folder_children(session, base_url, current_folder_id)
        for child in child_folders:
            cid = child["folder_id"]
            cname = child["name"]
            child_trail = trail + [cname]
            if is_qa_task_folder(cname, qa_tag=qa_tag):
                qa_folders.append(
                    {
                        "folder_id": cid,
                        "name": cname,
                        "relative_path": " / ".join(child_trail),
                    }
                )
            else:
                _walk(cid, child_trail)

    _walk(story_folder_id, [story_name])
    return qa_folders


def _fetch_non_obsolete_via_tree_fallback(
    session: requests.Session,
    base_url: str,
    folder_id: int,
) -> dict[str, Any]:
    """Fallback rekursif mengambil test case non-OBSOLETE dari `/backend/test-case-tree/.../content`."""
    active_tc_ids: list[int] = []
    seen_active: set[int] = set()
    obsolete_ids: set[int] = set()
    visited_folders: set[int] = set()

    def _walk(fid: int) -> None:
        if fid in visited_folders:
            return
        visited_folders.add(fid)

        child_folders, direct_tcs = fetch_test_case_folder_children(session, base_url, fid)
        for tc in direct_tcs:
            tc_id = int(tc["tc_id"])
            if tc["status"] == "OBSOLETE":
                obsolete_ids.add(tc_id)
            else:
                if tc_id not in seen_active:
                    seen_active.add(tc_id)
                    active_tc_ids.append(tc_id)

        for child in child_folders:
            _walk(child["folder_id"])

    _walk(folder_id)
    return {
        "active_tc_ids": active_tc_ids,
        "obsolete_count": len(obsolete_ids),
        "total_count": len(active_tc_ids) + len(obsolete_ids),
    }


def fetch_non_obsolete_test_cases_in_folder(
    session: requests.Session,
    base_url: str,
    folder_id: int,
) -> dict[str, Any]:
    """
    Ambil seluruh Test Case ID yang tidak berstatus OBSOLETE di dalam `folder_id`
    (termasuk sub-folder di dalamnya) melalui `POST /backend/search/test-case`,
    dengan fallback otomatis ke tree traversal jika endpoint search gagal.
    """
    api_ws = get_squash_workspace_url(base_url)
    origin = get_origin(base_url)
    url = f"{base_url}/backend/search/test-case"

    active_tc_ids: list[int] = []
    seen_active: set[int] = set()
    obsolete_ids: set[int] = set()
    page = 0
    total_reported: int | None = None

    try:
        while True:
            refresh_xsrf(session)
            payload = dict(TEST_CASE_SEARCH_PAYLOAD_TEMPLATE)
            payload["scope"] = [f"TestCaseFolder-{folder_id}"]
            payload["page"] = page
            payload["size"] = SEARCH_PAGE_SIZE

            resp = session.post(
                url,
                json=payload,
                headers={
                    "accept": "application/json, text/plain, */*",
                    "content-type": "application/json",
                    "origin": origin,
                    "referer": f"{api_ws}/search/test-case",
                    "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
                },
                timeout=30,
            )
            if resp.status_code != 200:
                print_warn(
                    f"  Endpoint search/test-case mengembalikan HTTP {resp.status_code} untuk folder {folder_id}. "
                    "Beralih ke fallback tree traversal..."
                )
                return _fetch_non_obsolete_via_tree_fallback(session, base_url, folder_id)

            data = resp.json() or {}
            rows = data.get("dataRows") or []
            if total_reported is None and data.get("count") is not None:
                total_reported = int(data["count"])

            if not rows:
                break

            for row in rows:
                rdata = row.get("data") or {}
                raw_id = rdata.get("id") or row.get("id")
                if raw_id is None:
                    continue
                tc_id = int(raw_id)
                status = str(rdata.get("status") or "").strip().upper()
                if status == "OBSOLETE":
                    obsolete_ids.add(tc_id)
                elif tc_id not in seen_active:
                    seen_active.add(tc_id)
                    active_tc_ids.append(tc_id)

            fetched_so_far = len(active_tc_ids) + len(obsolete_ids)
            if total_reported is not None and fetched_so_far >= total_reported:
                break
            if len(rows) < SEARCH_PAGE_SIZE:
                break
            page += 1

        return {
            "active_tc_ids": active_tc_ids,
            "obsolete_count": len(obsolete_ids),
            "total_count": total_reported if total_reported is not None else len(active_tc_ids) + len(obsolete_ids),
        }
    except Exception as e:
        print_warn(
            f"  Exception saat search/test-case folder {folder_id}: {e}. Beralih ke fallback tree traversal..."
        )
        return _fetch_non_obsolete_via_tree_fallback(session, base_url, folder_id)


def fetch_existing_campaigns(
    session: requests.Session,
    base_url: str,
    exec_folder_id: int,
) -> dict[str, dict[str, Any]]:
    """Ambil daftar Campaign yang sudah ada langsung di bawah `CampaignFolder-{exec_folder_id}`."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    parent_row_id = f"CampaignFolder-{exec_folder_id}"

    resp = session.get(
        f"{base_url}/backend/campaign-tree/{parent_row_id}/content",
        headers={
            "accept": "application/json, text/plain, */*",
            "referer": f"{api_ws}/campaign-workspace/campaign-folder/{exec_folder_id}/content?anchor=dashboard",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gagal membaca isi folder execution {exec_folder_id}: HTTP {resp.status_code} - {resp.text[:200]}"
        )

    existing: dict[str, dict[str, Any]] = {}
    for row in (resp.json() or {}).get("dataRows", []):
        if row.get("parentRowId") != parent_row_id:
            continue
        rid = str(row.get("id") or "")
        if not rid.startswith("Campaign-"):
            continue
        rdata = row.get("data") or {}
        cid = rdata.get("CLN_ID")
        if cid is None:
            m = re.search(r"(\d+)", rid)
            cid = int(m.group(1)) if m else 0
        raw_name = str(rdata.get("NAME") or rdata.get("name") or "").strip()
        ref = str(rdata.get("REFERENCE") or "").strip()
        clean_name = _strip_reference_prefix(raw_name, ref)
        info = {
            "campaign_id": int(cid),
            "name": clean_name,
            "raw_name": raw_name,
            "reference": ref,
        }
        existing[_normalize_name(clean_name)] = info
        existing.setdefault(_normalize_name(raw_name), info)
    return existing


def fetch_existing_iterations(
    session: requests.Session,
    base_url: str,
    campaign_id: int,
) -> dict[str, dict[str, Any]]:
    """Ambil daftar Iteration yang sudah ada di bawah `Campaign-{campaign_id}`."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    parent_row_id = f"Campaign-{campaign_id}"

    resp = session.get(
        f"{base_url}/backend/campaign-tree/{parent_row_id}/content",
        headers={
            "accept": "application/json, text/plain, */*",
            "referer": f"{api_ws}/campaign-workspace/campaign/{campaign_id}/content?anchor=information",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gagal membaca isi Campaign {campaign_id}: HTTP {resp.status_code} - {resp.text[:200]}"
        )

    existing: dict[str, dict[str, Any]] = {}
    for row in (resp.json() or {}).get("dataRows", []):
        if row.get("parentRowId") != parent_row_id:
            continue
        rid = str(row.get("id") or "")
        if not rid.startswith("Iteration-"):
            continue
        rdata = row.get("data") or {}
        iid = rdata.get("ITERATION_ID")
        if iid is None:
            m = re.search(r"(\d+)", rid)
            iid = int(m.group(1)) if m else 0
        raw_name = str(rdata.get("NAME") or rdata.get("name") or "").strip()
        ref = str(rdata.get("REFERENCE") or "").strip()
        clean_name = _strip_reference_prefix(raw_name, ref)
        info = {
            "iteration_id": int(iid),
            "name": clean_name,
            "raw_name": raw_name,
            "reference": ref,
        }
        existing[_normalize_name(clean_name)] = info
        existing.setdefault(_normalize_name(raw_name), info)
    return existing


def fetch_existing_iteration_tc_ids(
    session: requests.Session,
    base_url: str,
    iteration_id: int,
) -> set[int]:
    """Ambil himpunan `testCaseId` yang sudah ada di dalam Iteration test plan."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    origin = get_origin(base_url)
    url = f"{base_url}/backend/iteration/{iteration_id}/test-plan"

    tc_ids: set[int] = set()
    page = 0
    page_size = 2000

    while True:
        payload = {
            "gridRequest": 1,
            "size": page_size,
            "page": page,
            "allowedPageSizes": [10, 25, 50, 100],
            "active": True,
            "fixedPaginationSize": False,
            "showAll": False,
            "sort": [],
            "filterValues": [],
            "scope": [],
            "extendedHighLvlReqScope": True,
            "simplifiedColumnDisplayGridIds": [],
            "gridId": "iteration-test-plan",
            "searchOnMultiColumns": False,
        }
        resp = session.post(
            url,
            json=payload,
            headers={
                "accept": "application/json, text/plain, */*",
                "content-type": "application/json",
                "origin": origin,
                "referer": f"{api_ws}/campaign-workspace/iteration/{iteration_id}/test-plan?anchor=plan-exec",
                "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
            },
            timeout=30,
        )
        if resp.status_code != 200:
            # Fallback ke REST API jika backend grid gagal
            return _fetch_existing_iteration_tc_ids_rest(session, base_url, iteration_id)

        data = resp.json() or {}
        rows = data.get("dataRows") or []
        if not rows:
            break

        for row in rows:
            rdata = row.get("data") or {}
            tc_id = rdata.get("testCaseId")
            if tc_id is not None:
                tc_ids.add(int(tc_id))

        total_count = data.get("count") or data.get("total")
        if total_count is not None and len(tc_ids) >= int(total_count):
            break
        if len(rows) < page_size:
            break
        page += 1

    return tc_ids


def _fetch_existing_iteration_tc_ids_rest(
    session: requests.Session,
    base_url: str,
    iteration_id: int,
) -> set[int]:
    """Fallback mengambil testCaseId di iteration test plan via REST API."""
    refresh_xsrf(session)
    tc_ids: set[int] = set()
    page = 0
    while True:
        resp = session.get(
            f"{base_url}/api/rest/latest/iterations/{iteration_id}/test-plan",
            params={"page": page, "size": 500},
            timeout=30,
        )
        if resp.status_code != 200:
            break
        data = resp.json() or {}
        items = data.get("_embedded", {}).get("test-plan", [])
        for item in items:
            ref_tc = item.get("referenced_test_case") or {}
            tc_id = ref_tc.get("id")
            if tc_id is not None:
                tc_ids.add(int(tc_id))
        page_info = data.get("page") or {}
        total_pages = int(page_info.get("totalPages", 1))
        page += 1
        if page >= total_pages or not items:
            break
    return tc_ids


def discover_epic_plan(
    session: requests.Session,
    base_url: str,
    epic_folder_id: int,
    exec_folder_id: int,
    qa_tag: str = DEFAULT_QA_TAG,
) -> dict[str, Any]:
    """
    Memindai struktur folder EPIC -> STORY -> Task QA (`[QA]`), menghitung test case
    non-OBSOLETE, dan mengecek Campaign/Iteration yang sudah ada di folder execution tujuan.
    """
    epic_info = fetch_test_case_folder_info(session, base_url, epic_folder_id)
    exec_info = fetch_campaign_folder_info(session, base_url, exec_folder_id)

    print_info(f"Folder EPIC      : {epic_info['name']} (ID: {epic_info['id']})")
    print_info(f"Path EPIC        : {epic_info['path']}")
    print_info(f"Folder Execution : {exec_info['name']} (ID: {exec_info['id']})")
    print_info(f"Path Execution   : {exec_info['path']}")

    story_folders, epic_direct_tcs = fetch_test_case_folder_children(
        session, base_url, epic_folder_id
    )
    if epic_direct_tcs:
        print_warn(
            f"Terdapat {len(epic_direct_tcs)} test case langsung di bawah EPIC (bukan di dalam STORY/Task QA), "
            "item tersebut tidak ikut dibuatkan Iteration."
        )

    existing_campaigns = fetch_existing_campaigns(session, base_url, exec_folder_id)
    stories_plan: list[dict[str, Any]] = []

    for story in story_folders:
        story_id = story["folder_id"]
        story_name = story["name"]
        existing_camp = existing_campaigns.get(_normalize_name(story_name))
        existing_camp_id = existing_camp["campaign_id"] if existing_camp else None

        existing_iters: dict[str, dict[str, Any]] = {}
        if existing_camp_id is not None:
            existing_iters = fetch_existing_iterations(session, base_url, existing_camp_id)

        print_info(f"Memindai STORY '{story_name}' (ID: {story_id})...")
        qa_folders = discover_qa_folders_under_story(
            session, base_url, story_id, story_name, qa_tag=qa_tag
        )

        qa_tasks_plan: list[dict[str, Any]] = []
        for qa in qa_folders:
            qa_id = qa["folder_id"]
            qa_name = qa["name"]
            tc_summary = fetch_non_obsolete_test_cases_in_folder(session, base_url, qa_id)
            active_tc_ids: list[int] = tc_summary["active_tc_ids"]
            obsolete_count: int = tc_summary["obsolete_count"]

            existing_iter = existing_iters.get(_normalize_name(qa_name))
            existing_iter_id = existing_iter["iteration_id"] if existing_iter else None

            already_present_ids: set[int] = set()
            if existing_iter_id is not None:
                already_present_ids = fetch_existing_iteration_tc_ids(
                    session, base_url, existing_iter_id
                )

            tc_ids_to_add = [tid for tid in active_tc_ids if tid not in already_present_ids]
            already_present_count = len(active_tc_ids) - len(tc_ids_to_add)

            qa_tasks_plan.append(
                {
                    "folder_id": qa_id,
                    "name": qa_name,
                    "relative_path": qa["relative_path"],
                    "existing_iteration_id": existing_iter_id,
                    "active_tc_ids": active_tc_ids,
                    "tc_ids_to_add": tc_ids_to_add,
                    "already_present_count": already_present_count,
                    "obsolete_count": obsolete_count,
                }
            )

        stories_plan.append(
            {
                "folder_id": story_id,
                "name": story_name,
                "existing_campaign_id": existing_camp_id,
                "qa_tasks": qa_tasks_plan,
            }
        )

    return {
        "epic": epic_info,
        "execution_folder": exec_info,
        "stories": stories_plan,
    }


def create_campaign(
    session: requests.Session,
    base_url: str,
    exec_folder_id: int,
    name: str,
    description: str = "",
) -> int:
    """Buat Campaign baru di bawah `CampaignFolder-{exec_folder_id}` dan kembalikan campaign_id."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    origin = get_origin(base_url)

    payload = {
        "name": name,
        "reference": "",
        "description": description,
        "parentEntityReference": f"CampaignFolder-{exec_folder_id}",
        "customFields": {},
    }
    resp = session.post(
        f"{base_url}/backend/campaign-tree/new-campaign",
        json=payload,
        headers={
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "origin": origin,
            "referer": f"{api_ws}/campaign-workspace/campaign-folder/{exec_folder_id}",
            "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
        },
        timeout=30,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Gagal membuat Campaign '{name}': HTTP {resp.status_code} - {resp.text[:300]}"
        )

    data = resp.json() or {}
    row_data = data.get("data") or {}
    cid = row_data.get("CLN_ID") or data.get("clnId") or data.get("id")
    if isinstance(cid, str):
        m = re.search(r"(\d+)", cid)
        cid = int(m.group(1)) if m else None
    if cid is None:
        raise RuntimeError(f"Response pembuatan Campaign '{name}' tidak mengandung ID: {data}")
    return int(cid)


def create_iteration(
    session: requests.Session,
    base_url: str,
    campaign_id: int,
    name: str,
    description: str = "",
) -> int:
    """Buat Iteration baru di bawah `Campaign-{campaign_id}` dan kembalikan iteration_id."""
    refresh_xsrf(session)
    api_ws = get_squash_workspace_url(base_url)
    origin = get_origin(base_url)

    payload = {
        "name": name,
        "reference": "",
        "description": description,
        "parentEntityReference": f"Campaign-{campaign_id}",
        "copyTestPlan": False,
        "customFields": {},
    }
    resp = session.post(
        f"{base_url}/backend/campaign-tree/campaign/{campaign_id}/new-iteration",
        json=payload,
        headers={
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "origin": origin,
            "referer": f"{api_ws}/campaign-workspace/campaign/{campaign_id}",
            "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
        },
        timeout=30,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Gagal membuat Iteration '{name}' di Campaign {campaign_id}: "
            f"HTTP {resp.status_code} - {resp.text[:300]}"
        )

    data = resp.json() or {}
    row_data = data.get("data") or {}
    iid = row_data.get("ITERATION_ID") or data.get("iterationId") or data.get("id")
    if isinstance(iid, str):
        m = re.search(r"(\d+)", iid)
        iid = int(m.group(1)) if m else None
    if iid is None:
        raise RuntimeError(f"Response pembuatan Iteration '{name}' tidak mengandung ID: {data}")
    return int(iid)


def add_test_cases_to_iteration(
    session: requests.Session,
    base_url: str,
    iteration_id: int,
    test_case_ids: list[int],
    batch_size: int = ADD_ITEMS_BATCH_SIZE,
    delay: float = DEFAULT_DELAY,
) -> int:
    """Tambahkan daftar Test Case ID ke dalam Iteration test plan secara bertahap (batch)."""
    if not test_case_ids:
        return 0

    api_ws = get_squash_workspace_url(base_url)
    origin = get_origin(base_url)
    url = f"{base_url}/backend/iteration/{iteration_id}/test-plan-items"
    added_total = 0

    for i in range(0, len(test_case_ids), batch_size):
        chunk = test_case_ids[i : i + batch_size]
        refresh_xsrf(session)
        resp = session.post(
            url,
            json={"testCaseIds": chunk},
            headers={
                "accept": "application/json, text/plain, */*",
                "content-type": "application/json",
                "origin": origin,
                "referer": f"{api_ws}/search/test-case/iteration/{iteration_id}",
                "x-xsrf-token": session.cookies.get("XSRF-TOKEN", ""),
            },
            timeout=30,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(
                f"Gagal menambahkan {len(chunk)} test case ke Iteration {iteration_id}: "
                f"HTTP {resp.status_code} - {resp.text[:300]}"
            )
        added_total += len(chunk)
        if i + batch_size < len(test_case_ids) and delay > 0:
            time.sleep(delay)

    return added_total


def print_execution_plan(plan: dict[str, Any]) -> None:
    """Tampilkan ringkasan rencana pembuatan Campaign, Iteration, dan test case."""
    epic = plan["epic"]
    exec_folder = plan["execution_folder"]
    stories = plan["stories"]

    print_section("Rencana Pembuatan Campaign & Iteration")
    print(f"  EPIC Source      : {Color.BOLD}{epic['name']}{Color.RESET} (ID: {epic['id']})")
    print(f"  Execution Target : {Color.BOLD}{exec_folder['name']}{Color.RESET} (ID: {exec_folder['id']})")

    if not stories:
        print_warn("Tidak ditemukan sub-folder STORY di bawah folder EPIC ini.")
        return

    new_campaigns = 0
    existing_campaigns = 0
    new_iterations = 0
    existing_iterations = 0
    total_active_tcs = 0
    total_to_add_tcs = 0
    total_obsolete_tcs = 0

    print()
    for s_idx, story in enumerate(stories, start=1):
        camp_id = story["existing_campaign_id"]
        if camp_id is None:
            new_campaigns += 1
            camp_badge = f"{Color.GREEN}[BARU]{Color.RESET}"
        else:
            existing_campaigns += 1
            camp_badge = f"{Color.YELLOW}[SUDAH ADA ID={camp_id}]{Color.RESET}"

        print(f"  {Color.CYAN}{Color.BOLD}[STORY {s_idx}]{Color.RESET} {camp_badge} {story['name']}")

        qa_tasks = story["qa_tasks"]
        if not qa_tasks:
            print(f"      {Color.YELLOW}(Tidak ada folder Task QA ditemukan di bawah STORY ini){Color.RESET}")
            continue

        for q_idx, qa in enumerate(qa_tasks, start=1):
            iter_id = qa["existing_iteration_id"]
            if iter_id is None:
                new_iterations += 1
                iter_badge = f"{Color.GREEN}[BARU]{Color.RESET}"
            else:
                existing_iterations += 1
                iter_badge = f"{Color.YELLOW}[SUDAH ADA ID={iter_id}]{Color.RESET}"

            active_cnt = len(qa["active_tc_ids"])
            to_add_cnt = len(qa["tc_ids_to_add"])
            obs_cnt = qa["obsolete_count"]
            already_cnt = qa["already_present_count"]

            total_active_tcs += active_cnt
            total_to_add_tcs += to_add_cnt
            total_obsolete_tcs += obs_cnt

            print(f"      {Color.CYAN}[QA {s_idx}.{q_idx}]{Color.RESET} {iter_badge} {qa['name']}")
            print(
                f"          {Color.DIM}Folder ID: {qa['folder_id']} | "
                f"TC Aktif: {active_cnt} | Akan Ditambahkan: {to_add_cnt} | "
                f"Sudah di Iteration: {already_cnt} | Obsolete (skip): {obs_cnt}{Color.RESET}"
            )

    print_section("Ringkasan Rencana")
    print(f"  Total STORY (Campaign) : {len(stories)} (Baru: {new_campaigns}, Sudah ada: {existing_campaigns})")
    print(
        f"  Total Task QA (Iter.)  : {new_iterations + existing_iterations} "
        f"(Baru: {new_iterations}, Sudah ada: {existing_iterations})"
    )
    print(f"  Total TC Non-Obsolete  : {total_active_tcs} (Akan ditambahkan: {total_to_add_tcs})")
    print(f"  Total TC Obsolete Skip : {total_obsolete_tcs}")


def save_report_csv(
    rows: list[dict[str, Any]],
    epic_folder_id: int,
    output_path: str | None = None,
) -> str:
    """Simpan laporan eksekusi pembuatan Campaign & Iteration ke CSV di `data_files/csv/`."""
    os.makedirs(CSV_DIR, exist_ok=True)
    if output_path:
        csv_path = output_path
        parent_dir = os.path.dirname(os.path.abspath(csv_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
    else:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        csv_path = os.path.join(
            CSV_DIR, f"create_campaign_iteration_{epic_folder_id}_{timestamp}.csv"
        )

    fieldnames = [
        "story_folder_id",
        "story_name",
        "campaign_id",
        "campaign_action",
        "qa_folder_id",
        "qa_folder_name",
        "iteration_id",
        "iteration_action",
        "active_tc_count",
        "obsolete_skipped_count",
        "already_in_iteration_count",
        "added_tc_count",
        "status",
        "error",
        "iteration_url",
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return csv_path


def execute(
    epic_folder: str,
    execution_folder: str,
    qa_tag: str = DEFAULT_QA_TAG,
    dry_run: bool = False,
    delay: float = DEFAULT_DELAY,
    auto_confirm: bool = False,
    output_path: str | None = None,
) -> int:
    """Jalankan workflow pembuatan Campaign, Iteration, dan penambahan Test Case."""
    ensure_data_dirs()

    epic_folder_id = parse_test_case_folder_id(epic_folder)
    if epic_folder_id is None:
        print_error(
            f"URL / ID folder test case EPIC tidak valid: '{epic_folder}'. "
            "Contoh: https://.../test-case-folder/303600/content atau 303600"
        )
        return 1

    exec_folder_id = parse_campaign_folder_id(execution_folder)
    if exec_folder_id is None:
        print_error(
            f"URL / ID folder execution tidak valid: '{execution_folder}'. "
            "Contoh: https://.../campaign-folder/62171/content atau 62171"
        )
        return 1

    session, base_url = get_squash_session()
    if not session:
        return 1

    try:
        plan = discover_epic_plan(
            session=session,
            base_url=base_url,
            epic_folder_id=epic_folder_id,
            exec_folder_id=exec_folder_id,
            qa_tag=qa_tag,
        )
        print_execution_plan(plan)

        stories = plan["stories"]
        if not stories:
            return 0

        if dry_run:
            print()
            print_info("Mode DRY-RUN aktif: tidak ada Campaign, Iteration, atau Test Case yang dibuat/diubah.")
            return 0

        if not auto_confirm:
            print()
            if not prompt_bool("Lanjutkan pembuatan Campaign & Iteration sesuai rencana di atas?", default=True):
                print_warn("Proses dibatalkan oleh pengguna.")
                return 0

        display_ws = get_squash_display_workspace_url(base_url)
        report_rows: list[dict[str, Any]] = []
        created_campaigns_count = 0
        reused_campaigns_count = 0
        created_iterations_count = 0
        reused_iterations_count = 0
        total_added_tcs = 0
        errors_count = 0

        print_section("Eksekusi Pembuatan Campaign & Iteration")
        for story in stories:
            story_id = story["folder_id"]
            story_name = story["name"]
            campaign_id = story["existing_campaign_id"]

            if campaign_id is None:
                try:
                    campaign_id = create_campaign(session, base_url, exec_folder_id, story_name)
                    camp_action = "CREATED"
                    created_campaigns_count += 1
                    print_success(f"Campaign dibuat: '{story_name}' (ID: {campaign_id})")
                    if delay > 0:
                        time.sleep(delay)
                except Exception as e:
                    errors_count += 1
                    print_error(f"Gagal membuat Campaign '{story_name}': {e}")
                    for qa in story["qa_tasks"]:
                        report_rows.append(
                            {
                                "story_folder_id": story_id,
                                "story_name": story_name,
                                "campaign_id": "",
                                "campaign_action": "FAILED",
                                "qa_folder_id": qa["folder_id"],
                                "qa_folder_name": qa["name"],
                                "iteration_id": "",
                                "iteration_action": "SKIPPED",
                                "active_tc_count": len(qa["active_tc_ids"]),
                                "obsolete_skipped_count": qa["obsolete_count"],
                                "already_in_iteration_count": qa["already_present_count"],
                                "added_tc_count": 0,
                                "status": "FAILED",
                                "error": str(e),
                                "iteration_url": "",
                            }
                        )
                    continue
            else:
                camp_action = "REUSED"
                reused_campaigns_count += 1
                print_info(f"Menggunakan Campaign yang sudah ada: '{story_name}' (ID: {campaign_id})")

            if not story["qa_tasks"]:
                report_rows.append(
                    {
                        "story_folder_id": story_id,
                        "story_name": story_name,
                        "campaign_id": campaign_id,
                        "campaign_action": camp_action,
                        "qa_folder_id": "",
                        "qa_folder_name": "",
                        "iteration_id": "",
                        "iteration_action": "NONE",
                        "active_tc_count": 0,
                        "obsolete_skipped_count": 0,
                        "already_in_iteration_count": 0,
                        "added_tc_count": 0,
                        "status": "NO_QA_FOLDER",
                        "error": "",
                        "iteration_url": "",
                    }
                )
                continue

            for qa in story["qa_tasks"]:
                qa_id = qa["folder_id"]
                qa_name = qa["name"]
                iter_id = qa["existing_iteration_id"]
                tc_to_add = qa["tc_ids_to_add"]
                added_count = 0
                err_msg = ""

                try:
                    if iter_id is None:
                        iter_id = create_iteration(session, base_url, campaign_id, qa_name)
                        iter_action = "CREATED"
                        created_iterations_count += 1
                        print_success(f"  Iteration dibuat: '{qa_name}' (ID: {iter_id})")
                        if delay > 0:
                            time.sleep(delay)
                    else:
                        iter_action = "REUSED"
                        reused_iterations_count += 1
                        print_info(f"  Menggunakan Iteration yang sudah ada: '{qa_name}' (ID: {iter_id})")

                    if tc_to_add:
                        added_count = add_test_cases_to_iteration(
                            session, base_url, iter_id, tc_to_add, delay=delay
                        )
                        total_added_tcs += added_count
                        print_success(
                            f"    -> {added_count} test case non-obsolete ditambahkan ke Iteration {iter_id}"
                        )
                    else:
                        print_info(
                            f"    -> Tidak ada test case baru untuk ditambahkan ke Iteration {iter_id}"
                        )

                    status = "SUCCESS"
                except Exception as e:
                    errors_count += 1
                    err_msg = str(e)
                    iter_action = "FAILED" if iter_id is None else "PARTIAL"
                    status = "FAILED"
                    print_error(f"  Gagal memproses Iteration '{qa_name}': {e}")

                iter_url = (
                    f"{display_ws}/campaign-workspace/iteration/{iter_id}/test-plan?anchor=plan-exec"
                    if iter_id
                    else ""
                )
                report_rows.append(
                    {
                        "story_folder_id": story_id,
                        "story_name": story_name,
                        "campaign_id": campaign_id,
                        "campaign_action": camp_action,
                        "qa_folder_id": qa_id,
                        "qa_folder_name": qa_name,
                        "iteration_id": iter_id or "",
                        "iteration_action": iter_action,
                        "active_tc_count": len(qa["active_tc_ids"]),
                        "obsolete_skipped_count": qa["obsolete_count"],
                        "already_in_iteration_count": qa["already_present_count"],
                        "added_tc_count": added_count,
                        "status": status,
                        "error": err_msg,
                        "iteration_url": iter_url,
                    }
                )

                if delay > 0:
                    time.sleep(delay)

        csv_path = save_report_csv(report_rows, epic_folder_id, output_path=output_path)

        print_section("Hasil Akhir")
        print(f"  Campaign Baru / Reuse   : {created_campaigns_count} / {reused_campaigns_count}")
        print(f"  Iteration Baru / Reuse  : {created_iterations_count} / {reused_iterations_count}")
        print(f"  Test Case Ditambahkan   : {total_added_tcs}")
        print(f"  Execution Folder URL    : {plan['execution_folder']['url']}")
        print(f"  Laporan CSV             : {csv_path}")
        if errors_count:
            print_warn(f"Terdapat {errors_count} kegagalan saat eksekusi. Periksa log / laporan CSV.")
            return 1
        print_success("Seluruh proses create Campaign & Iteration selesai!")
        return 0
    except Exception as e:
        print_error(f"Terjadi kesalahan: {e}")
        return 1
    finally:
        cleanup_cookies()


def run_interactive() -> int:
    """Antarmuka CLI interaktif untuk Fitur Create Campaign & Iteration."""
    print_banner(
        "CREATE CAMPAIGN & ITERATION FROM TEST CASE FOLDER",
        "Buat Campaign (STORY) & Iteration ([QA]) beserta test case non-obsolete dari folder EPIC",
    )

    epic_folder = prompt_text(
        "Masukkan URL / ID folder test case EPIC (contoh: .../test-case-folder/303600/content)",
        required=True,
    )
    execution_folder = prompt_text(
        "Masukkan URL / ID folder execution tujuan (contoh: .../campaign-folder/62171/content)",
        required=True,
    )
    qa_tag = prompt_text(
        "Tag penanda folder Task QA",
        default=DEFAULT_QA_TAG,
    )
    dry_run = prompt_bool(
        "Jalankan dalam mode Dry-Run (simulasi tanpa membuat Campaign/Iteration)?",
        default=False,
    )

    return execute(
        epic_folder=epic_folder,
        execution_folder=execution_folder,
        qa_tag=qa_tag,
        dry_run=dry_run,
        auto_confirm=False,
    )


def main() -> int:
    if len(sys.argv) == 1:
        return run_interactive()

    parser = argparse.ArgumentParser(
        description="Create SquashTM Campaigns (STORY) & Iterations ([QA]) from an EPIC test case folder."
    )
    parser.add_argument(
        "-e",
        "--epic-folder",
        required=True,
        help="SquashTM test case EPIC folder URL, node ID (TestCaseFolder-303600), or numeric ID",
    )
    parser.add_argument(
        "-x",
        "--execution-folder",
        required=True,
        help="SquashTM execution/campaign folder URL, node ID (CampaignFolder-62171), or numeric ID",
    )
    parser.add_argument(
        "--qa-tag",
        default=DEFAULT_QA_TAG,
        help=f"Tag identifying Task QA folders under STORY (default: {DEFAULT_QA_TAG})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview detected structure and test cases without creating anything in SquashTM",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Delay in seconds between API mutations (default: {DEFAULT_DELAY})",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=f"Optional custom output CSV path (default: auto-generated in {CSV_DIR})",
    )
    args = parser.parse_args()
    return execute(
        epic_folder=args.epic_folder,
        execution_folder=args.execution_folder,
        qa_tag=args.qa_tag,
        dry_run=args.dry_run,
        delay=args.delay,
        auto_confirm=args.yes,
        output_path=args.output,
    )


if __name__ == "__main__":
    sys.exit(main())
