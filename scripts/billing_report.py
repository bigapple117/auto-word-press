"""Gemini 요금 내역(BigQuery 결제 내보내기) 조회.

결제 내보내기 표(billing_export.gcp_billing_export_v1_*)에서 날짜(KST)·SKU별 사용량·금액·크레딧을 뽑는다.
Flex(할인) 요청이 따로 SKU로 잡히는지, 일반 단가와 비교하려고 만듦(2026-12-05).
읽기 전용: 서비스 계정(.env GOOGLE_SERVICE_ACCOUNT_FILE)으로 쿼리만 한다. 새 라이브러리 없이 google-auth + REST.

    .venv/bin/python scripts/billing_report.py            # 이번 달
    .venv/bin/python scripts/billing_report.py --since 2026-11-01
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "gen-lang-client-0069015358"
DATASET = "billing_export"
API = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT}"
KST = timezone(timedelta(hours=9))


def _key_file() -> str:
    path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
    if not path:
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("GOOGLE_SERVICE_ACCOUNT_FILE="):
                path = line.split("=", 1)[1].strip().strip('"')
    if not path:
        sys.exit("GOOGLE_SERVICE_ACCOUNT_FILE 설정이 없습니다")
    return str(path if Path(path).is_absolute() else ROOT / path)


def _session() -> AuthorizedSession:
    cred = service_account.Credentials.from_service_account_file(
        _key_file(), scopes=["https://www.googleapis.com/auth/bigquery"])
    return AuthorizedSession(cred)


def _query(s: AuthorizedSession, sql: str) -> list[list[str]]:
    r = s.post(f"{API}/queries", json={"query": sql, "useLegacySql": False,
                                       "timeoutMs": 60000, "location": "US"})
    j = r.json()
    if r.status_code != 200:
        sys.exit(f"쿼리 실패 {r.status_code}: {j.get('error', {}).get('message')}")
    return [[c["v"] for c in row["f"]] for row in j.get("rows", [])]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="KST 날짜 YYYY-MM-DD (기본: 이번 달 1일)")
    args = ap.parse_args()
    since = args.since or datetime.now(KST).strftime("%Y-%m-01")

    s = _session()
    r = s.get(f"{API}/datasets/{DATASET}/tables")
    tables = [t["tableReference"]["tableId"] for t in r.json().get("tables", [])
              if t["tableReference"]["tableId"].startswith("gcp_billing_export_v1_")]
    if not tables:
        print("표가 아직 없습니다(첫 내보내기 대기 중)")
        return
    table = f"`{PROJECT}.{DATASET}.{tables[0]}`"

    (last,) = _query(s, f"SELECT FORMAT_TIMESTAMP('%F %H:%M', MAX(usage_end_time), 'Asia/Seoul'),"
                        f" FORMAT_TIMESTAMP('%F %H:%M', MAX(export_time), 'Asia/Seoul') FROM {table}")
    print(f"표 {tables[0]}: 사용 기록 마지막 {last[0]} KST, 마지막 내보내기 {last[1]} KST\n")

    rows = _query(s, f"""
        SELECT DATE(usage_start_time, 'Asia/Seoul') d, sku.description,
               SUM(usage.amount) qty, SUM(cost) cost,
               SUM((SELECT IFNULL(SUM(c.amount), 0) FROM UNNEST(credits) c)) credit
        FROM {table}
        WHERE service.description = 'Gemini API' AND DATE(usage_start_time, 'Asia/Seoul') >= '{since}'
        GROUP BY 1, 2 ORDER BY 1, 2""")
    if not rows:
        print(f"{since} 이후 Gemini API 기록 없음")
        return
    print("날짜(KST)   금액(원)  크레딧    수량(토큰)   100만당(원)  SKU")
    tot = cred = 0.0
    for d, sku, qty, cost, credit in rows:
        qty, cost, credit = float(qty), float(cost), float(credit)
        tot += cost
        cred += credit
        per_m = cost / qty * 1e6 if qty else 0
        print(f"{d}  {cost:8.1f}  {credit:8.1f}  {qty:11.0f}  {per_m:10.0f}  {sku}")
    print(f"\n합계 {tot:,.1f}원, 크레딧 {cred:,.1f}원, 실제 청구 {tot + cred:,.1f}원")


if __name__ == "__main__":
    main()
