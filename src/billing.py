"""Google Cloud 결제 내보내기(BigQuery) 읽기 전용 조회.

scripts/billing_report.py(사람이 보는 요금 표)와 src/credit_gate.py(무료 크레딧 잔액 확인)가 함께 쓴다.
서비스 계정(.env GOOGLE_SERVICE_ACCOUNT_FILE)으로 쿼리만 한다. 새 라이브러리 없이 google-auth + REST.
결제 내보내기는 실제 사용보다 몇 시간(관찰 4~5시간) 늦게 채워진다.
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "gen-lang-client-0069015358"
DATASET = "billing_export"
TABLE = f"`{PROJECT}.{DATASET}.gcp_billing_export_v1_*`"
API = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT}"


class BillingError(RuntimeError):
    pass


def key_file() -> str:
    path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
    if not path:
        try:
            lines = (ROOT / ".env").read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if line.startswith("GOOGLE_SERVICE_ACCOUNT_FILE="):
                path = line.split("=", 1)[1].strip().strip('"')
    if not path:
        raise BillingError("GOOGLE_SERVICE_ACCOUNT_FILE 설정이 없습니다")
    return str(path if Path(path).is_absolute() else ROOT / path)


def session():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    cred = service_account.Credentials.from_service_account_file(
        key_file(), scopes=["https://www.googleapis.com/auth/bigquery"])
    return AuthorizedSession(cred)


def query(s, sql: str, timeout: float = 90) -> list[list]:
    """SQL 결과 행(값은 문자열 또는 None). 실패하면 BillingError."""
    r = s.post(f"{API}/queries", json={"query": sql, "useLegacySql": False,
                                       "timeoutMs": 60000, "location": "US"}, timeout=timeout)
    try:
        j = r.json()
    except ValueError:
        raise BillingError(f"쿼리 응답 해석 실패 {r.status_code}") from None
    if r.status_code != 200:
        raise BillingError(f"쿼리 실패 {r.status_code}: {j.get('error', {}).get('message')}")
    if not j.get("jobComplete", True):
        raise BillingError("쿼리가 제한 시간 안에 끝나지 않았습니다")
    return [[c["v"] for c in row["f"]] for row in j.get("rows", [])]
