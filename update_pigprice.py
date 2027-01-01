import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

# ==========================================================
# 기본 설정 (보통 수정할 필요 없음)
# ==========================================================
START_DATE = date(2025, 1, 1)       # 수집 시작일 (최근 1년 + 전년 동월 비교용)
MAX_CALLS_PER_RUN = 900             # 개발계정 일 1,000건 한도 대비 안전 상한
REQUEST_DELAY_SEC = 0.08            # API 호출 간격(초)
REQUEST_TIMEOUT_SEC = 20

KST = timezone(timedelta(hours=9))

# 검증 기준일 (전국 탕박, 등외 제외 · 제주 제외 기준 실측가)
BENCHMARKS = [
    ("2026-12-31", 4977),
    ("2026-12-30", 5436),
    ("2026-12-29", 5494),
]

BASE_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade"
URLS = {
    "pigGrade": f"{BASE_URL}/auct/pigGrade",
    "pigApperence": f"{BASE_URL}/auct/pigApperence",
    "pigRepresentativePrice": f"{BASE_URL}/auct/pigRepresentativePrice",
    "liveauct": f"{BASE_URL}/liveauct",
}

SEX_CODES = [
    ("025001", "암"),
    ("025002", "수"),
    ("025003", "거세"),
    ("025004", "기타"),
]

WEEKDAYS_KO = ["월", "화", "수", "목", "금", "토", "일"]

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"
CACHE_PATH = DATA_DIR / "pig_prices_cache.json"
JSON_PATH = DATA_DIR / "pig_prices.json"
JS_PATH = DATA_DIR / "pig_prices.js"
KEY_PATH = SCRIPT_DIR / "api_key.txt"
LOG_PATH = SCRIPT_DIR / "api_check_log.txt"

API_CALL_COUNT = 0


class QuotaExceededError(Exception):
    pass


class AuthOrFatalApiError(Exception):
    pass


def now_kst() -> datetime:
    return datetime.now(KST)


def sanitize_err(err_msg, service_key: str = "") -> str:
    """공개 Actions 로그에 인증키가 절대 노출되지 않도록 마스킹."""
    out = str(err_msg or "")
    if service_key:
        for variant in (service_key, urllib.parse.quote(service_key, safe="")):
            if variant and len(variant) >= 6:
                out = out.replace(variant, "***HIDDEN***")
    out = re.sub(r"(serviceKey=)[^&\s'\"]+", r"\1***HIDDEN***", out, flags=re.IGNORECASE)
    return out


def log_line(logs: list, msg: str):
    print(msg, flush=True)
    logs.append(msg)


def _clean_key(raw: str) -> str:
    key = raw.strip().strip('"').strip("'").strip()
    if "%" in key:
        key = urllib.parse.unquote(key)
    return key


def load_service_key() -> tuple:
    """1순위: 환경변수 DATA_GO_KR_API_KEY (GitHub Actions Secrets), 2순위: 로컬 api_key.txt"""
    env_key = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if env_key:
        key = _clean_key(env_key)
        if len(key) < 20:
            raise ValueError("환경변수 DATA_GO_KR_API_KEY 값이 너무 짧습니다. Secrets 값을 확인해 주세요.")
        return key, "GitHub Secrets(환경변수)"

    if not KEY_PATH.exists():
        raise FileNotFoundError(
            "인증키를 찾지 못했습니다. GitHub에서는 Settings > Secrets and variables > Actions에 "
            "DATA_GO_KR_API_KEY를 등록하고, 내 PC에서는 api_key.txt 파일을 준비해 주세요."
        )
    raw_text = KEY_PATH.read_text(encoding="utf-8-sig")
    candidates = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        candidates.append(s)
    if not candidates:
        raise ValueError("api_key.txt 파일에 인증키가 비어 있습니다.")

    key = _clean_key(candidates[0])
    if "여기에_" in key or len(key) < 20:
        raise ValueError(
            "api_key.txt 파일에 실제 공공데이터포털 일반 인증키(Decoding)를 붙여넣고 저장(Ctrl+S)해 주세요."
        )
    return key, "api_key.txt"


def parse_number(raw):
    if raw is None:
        return None
    s = str(raw).replace(",", "").strip()
    if not s or s.lower() == "null" or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_ymd(raw: str):
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return None


def call_api(url: str, service_key: str, params: dict):
    global API_CALL_COUNT
    if API_CALL_COUNT >= MAX_CALLS_PER_RUN:
        raise QuotaExceededError(f"안전 상한({MAX_CALLS_PER_RUN}건)에 도달했습니다.")

    query_parts = [f"serviceKey={urllib.parse.quote(service_key, safe='')}"]
    for k, v in params.items():
        if v is None or v == "":
            continue
        query_parts.append(
            f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(v), safe='')}"
        )
    full_url = f"{url}?{'&'.join(query_parts)}"

    last_err = None
    for attempt in range(3):
        try:
            API_CALL_COUNT += 1
            time.sleep(REQUEST_DELAY_SEC)
            resp = requests.get(full_url, timeout=REQUEST_TIMEOUT_SEC)
            resp.encoding = "utf-8"
            text = resp.text.strip()
            if not text.startswith("<"):
                safe_preview = sanitize_err(text[:180], service_key)
                if "SERVICE_KEY" in text.upper() or "AUTHENTICATION" in text.upper():
                    raise AuthOrFatalApiError(f"인증키 오류 응답: {safe_preview}")
                raise RuntimeError(f"XML이 아닌 응답 (HTTP {resp.status_code}): {safe_preview}")

            root = ET.fromstring(text)
            code = (root.findtext(".//resultCode") or "").strip()
            msg = sanitize_err((root.findtext(".//resultMsg") or "").strip(), service_key)
            total_count_raw = root.findtext(".//totalCount")
            total_count = int(parse_number(total_count_raw)) if parse_number(total_count_raw) is not None else None
            items = root.findall(".//item")

            if code in ("00", "0000", ""):
                return code, msg, items, total_count
            if code in ("03",) or "NODATA" in msg.upper():
                return code, msg, [], 0
            if code in ("22",) or "LIMITED_NUMBER" in msg.upper() or "EXCEEDS" in msg.upper():
                raise QuotaExceededError(f"일일 호출 한도 초과 [{code}]: {msg}")
            if code in ("20", "30", "31", "32", "12") or any(
                w in msg.upper()
                for w in (
                    "SERVICE_KEY_IS_NOT_REGISTERED",
                    "PERMISSION_DENIED",
                    "SERVICE_ACCESS_DENIED",
                    "DEADLINE_HAS_EXPIRED",
                    "NO_OPENAPI_SERVICE",
                    "TEMPORARILY_DISABLE",
                )
            ):
                raise AuthOrFatalApiError(f"API 인증/권한 오류 [{code}]: {msg}")
            return code, msg, items, total_count
        except (QuotaExceededError, AuthOrFatalApiError):
            raise
        except Exception as e:
            last_err = sanitize_err(e, service_key)
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"API 호출 실패: {last_err}")


def item_to_dict(item) -> dict:
    return {child.tag: (child.text or "").strip() for child in item}


# ----------------------------------------------------------
# 엔드포인트별 파서
# ----------------------------------------------------------
def extract_pig_grade_jeju_excl(items, prefer_egrade_excl=True):
    dicts = [item_to_dict(it) for it in items]
    if not dicts:
        return None

    sexes = sorted({d.get("judgeSexNm", "") for d in dicts if d.get("judgeSexNm")})

    # 1) 명시적 "등외제외" 요약행 우선
    excl_rows = [
        d for d in dicts
        if "등외제외" in d.get("gradeNm", "").replace(" ", "")
    ]
    if excl_rows:
        num, den = 0.0, 0.0
        for d in excl_rows:
            amt = parse_number(d.get("c_1101eTotAmt"))
            cnt = parse_number(d.get("c_1101eTotCnt"))
            if amt and cnt and cnt > 0:
                num += amt * cnt
                den += cnt
        if den > 0:
            return {
                "price_num": num,
                "head_cnt": den,
                "price": num / den,
                "sexes": sexes,
                "method": "등외제외 요약행",
                "sample_grades": [d.get("gradeNm", "") for d in dicts][:12],
            }

    # 2) 개별 등급행 가중평균 (전체/합계/등외/모돈/결함 제외)
    skip_words = ("등외", "전체", "합계", "소계", "평균", "모돈", "결함", "제주")
    num, den = 0.0, 0.0
    used_grades = []
    for d in dicts:
        gn = d.get("gradeNm", "").replace(" ", "")
        if not gn or any(w in gn for w in skip_words):
            continue
        amt = parse_number(d.get("c_1101eTotAmt"))
        cnt = parse_number(d.get("c_1101eTotCnt"))
        if amt is not None and cnt is not None and amt > 0 and cnt > 0:
            num += amt * cnt
            den += cnt
            used_grades.append(gn)

    if den > 0:
        return {
            "price_num": num,
            "head_cnt": den,
            "price": num / den,
            "sexes": sexes,
            "method": f"등급 가중({','.join(sorted(set(used_grades)))})",
            "sample_grades": [d.get("gradeNm", "") for d in dicts][:12],
        }

    # 3) 요약행 fallback
    if prefer_egrade_excl:
        for d in dicts:
            gn = d.get("gradeNm", "").replace(" ", "")
            if "전체" in gn or "합계" in gn:
                amt = parse_number(d.get("c_1101eTotAmt"))
                cnt = parse_number(d.get("c_1101eTotCnt"))
                if amt and cnt and cnt > 0:
                    return {
                        "price_num": amt * cnt,
                        "head_cnt": cnt,
                        "price": amt,
                        "sexes": sexes,
                        "method": f"요약행({gn})",
                        "sample_grades": [x.get("gradeNm", "") for x in dicts][:12],
                    }
    return None


def fetch_pig_grade_day(service_key: str, ymd_str: str, egrade_val: str, all_sexes: bool):
    ymd_compact = ymd_str.replace("-", "")
    if not all_sexes:
        code, msg, items, _ = call_api(
            URLS["pigGrade"],
            service_key,
            {
                "startYmd": ymd_compact,
                "endYmd": ymd_compact,
                "skinYn": "Y",
                "egradeExceptYn": egrade_val,
            },
        )
        res = extract_pig_grade_jeju_excl(items)
        if not res:
            return None, {"code": code, "msg": msg, "raw_count": len(items)}
        return {
            "price": int(round(res["price"])),
            "headCount": int(round(res["head_cnt"])),
        }, res

    total_num, total_den = 0.0, 0.0
    found_sexes = []
    last_info = {}
    for sex_cd, sex_nm in SEX_CODES:
        code, msg, items, _ = call_api(
            URLS["pigGrade"],
            service_key,
            {
                "startYmd": ymd_compact,
                "endYmd": ymd_compact,
                "skinYn": "Y",
                "sexCd": sex_cd,
                "egradeExceptYn": egrade_val,
            },
        )
        res = extract_pig_grade_jeju_excl(items)
        last_info = {"code": code, "msg": msg, "raw_count": len(items)}
        if res and res["head_cnt"] > 0:
            total_num += res["price_num"]
            total_den += res["head_cnt"]
            found_sexes.append(f"{sex_nm}:{int(round(res['head_cnt']))}두")

    if total_den <= 0:
        return None, last_info
    return {
        "price": int(round(total_num / total_den)),
        "headCount": int(round(total_den)),
    }, {"sex_breakdown": found_sexes}


def fetch_pig_apperence_day(service_key: str, ymd_str: str, hyphen: bool = True):
    base_val = ymd_str if hyphen else ymd_str.replace("-", "")
    code, msg, items, _ = call_api(
        URLS["pigApperence"], service_key, {"baseYmd": base_val}
    )
    dicts = [item_to_dict(it) for it in items]
    tangbak = [
        d for d in dicts
        if d.get("skinYn", "").upper() == "Y" or "탕박" in d.get("skinNm", "")
    ]
    if not tangbak:
        return None, {"code": code, "msg": msg, "raw_count": len(dicts)}

    for d in tangbak:
        loc = d.get("localNm", "").replace(" ", "")
        if "제주제외" in loc:
            amt = parse_number(d.get("auctAmt"))
            cnt = parse_number(d.get("auctCnt"))
            if amt and cnt and cnt > 0:
                return {"price": int(round(amt)), "headCount": int(round(cnt))}, {
                    "locals": [d.get("localNm", "")],
                    "method": "제주제외행",
                }

    num, den = 0.0, 0.0
    locals_used = []
    for d in tangbak:
        loc = d.get("localNm", "").replace(" ", "")
        if any(w in loc for w in ("제주", "전체", "전국", "합계")):
            continue
        amt = parse_number(d.get("auctAmt"))
        cnt = parse_number(d.get("auctCnt"))
        if amt and cnt and cnt > 0:
            num += amt * cnt
            den += cnt
            locals_used.append(f"{d.get('localNm','')}:{int(amt)}원({int(cnt)}두)")

    if den > 0:
        return {"price": int(round(num / den)), "headCount": int(round(den))}, {
            "locals": locals_used,
            "method": "권역 가중평균(제주 제외)",
        }

    return None, {"code": code, "msg": msg, "locals": [d.get("localNm", "") for d in tangbak]}


def fetch_pig_representative_range(service_key: str, start_ymd: str, end_ymd: str):
    s_compact = start_ymd.replace("-", "")
    e_compact = end_ymd.replace("-", "")
    page_no = 1
    num_rows = 1000
    all_dicts = []
    while True:
        code, msg, items, total_count = call_api(
            URLS["pigRepresentativePrice"],
            service_key,
            {
                "startYmd": s_compact,
                "endYmd": e_compact,
                "numOfRows": num_rows,
                "pageNo": page_no,
            },
        )
        dicts = [item_to_dict(it) for it in items]
        all_dicts.extend(dicts)
        if not dicts:
            break
        if total_count is not None and page_no * num_rows >= total_count:
            break
        if len(dicts) < num_rows:
            break
        page_no += 1

    by_date = {}
    for d in all_dicts:
        ds = normalize_ymd(d.get("sumYmd", ""))
        gubn = d.get("sableGubn", "").strip()
        amt = parse_number(d.get("costAmt"))
        if not ds or amt is None or amt <= 0:
            continue
        by_date.setdefault(ds, {})[gubn] = int(round(amt))

    result = {}
    gubn_seen = set()
    for ds, mapping in by_date.items():
        gubn_seen.update(mapping.keys())
        chosen = None
        for pref in ("탕박", "대표가격", "전체"):
            if pref in mapping:
                chosen = mapping[pref]
                break
        if chosen is None:
            continue
        result[ds] = {"price": chosen, "headCount": None}
    return result, {"gubns": sorted(gubn_seen), "sample_map": by_date.get(start_ymd) or by_date.get(end_ymd)}


def fetch_liveauct_day(service_key: str, ymd_str: str):
    ymd_compact = ymd_str.replace("-", "")
    code, msg, items, _ = call_api(
        URLS["liveauct"],
        service_key,
        {"auctDate": ymd_compact, "auctFlag": "1"},
    )
    dicts = [item_to_dict(it) for it in items]
    if not dicts:
        return None, {"code": code, "msg": msg, "raw_count": 0}
    num, den = 0.0, 0.0
    markets = 0
    for d in dicts:
        abatt_cd = d.get("abattCode", "").strip()
        abatt_nm = d.get("abattNm", "").strip()
        if abatt_cd == "1101" or "제주" in abatt_nm:
            continue
        amt = parse_number(d.get("skinYAuctAmt"))
        cnt = parse_number(d.get("skinYAuctCnt"))
        if amt and cnt and amt > 0 and cnt > 0:
            num += amt * cnt
            den += cnt
            markets += 1
    if den > 0:
        return {"price": int(round(num / den)), "headCount": int(round(den))}, {
            "markets": markets
        }
    return None, {"code": code, "msg": msg, "raw_count": len(dicts)}


def run_probe(service_key: str, logs: list):
    log_line(logs, "\n[1단계] 축산물품질평가원 API 자동 진단 중 (기준일: 2026-12-31 = 4,977원/kg)...")
    candidates = []

    def test_candidate(mode_id, label, criteria, calls_per_day, fn):
        try:
            scores = []
            details = {}
            for ds, expected in BENCHMARKS[:2]:
                val, info = fn(ds)
                if val is not None:
                    diff = abs(val["price"] - expected)
                    scores.append((ds, val["price"], expected, diff, val.get("headCount")))
                    details[ds] = info
            if not scores:
                log_line(logs, f"  - {label}: 데이터 없음")
                return
            avg_diff = sum(s[3] for s in scores) / len(scores)
            max_diff = max(s[3] for s in scores)
            summary = ", ".join(f"{s[0]}={s[1]:,}원(차이 {s[1]-s[2]:+}원)" for s in scores)
            log_line(logs, f"  - {label}: {summary} | {details.get('2026-12-31', '')}")
            candidates.append(
                {
                    "mode_id": mode_id,
                    "label": label,
                    "criteria": criteria,
                    "calls_per_day": calls_per_day,
                    "avg_diff": avg_diff,
                    "max_diff": max_diff,
                    "matched": max_diff <= 10,
                    "scores": scores,
                }
            )
        except (QuotaExceededError, AuthOrFatalApiError):
            raise
        except Exception as e:
            log_line(logs, f"  - {label}: 점검 중 오류 ({sanitize_err(e, service_key)})")

    try:
        rep_data, rep_info = fetch_pig_representative_range(service_key, "2026-12-29", "2026-12-31")
        if rep_data:
            test_candidate(
                "pigRepresentativePrice",
                "돈육대표가격(탕박/전체)",
                "축평원 돈육대표가격(탕박 기준)",
                0.01,
                lambda ds: (rep_data.get(ds), rep_info),
            )
        else:
            log_line(logs, f"  - 돈육대표가격: 데이터 없음 ({rep_info})")
    except (QuotaExceededError, AuthOrFatalApiError):
        raise
    except Exception as e:
        log_line(logs, f"  - 돈육대표가격: 점검 오류 ({sanitize_err(e, service_key)})")

    app_hyphen = True
    try:
        val_t, _ = fetch_pig_apperence_day(service_key, "2026-12-31", hyphen=True)
        if val_t is None:
            val_t2, _ = fetch_pig_apperence_day(service_key, "2026-12-31", hyphen=False)
            if val_t2 is not None:
                app_hyphen = False
    except (QuotaExceededError, AuthOrFatalApiError):
        raise
    except Exception:
        pass
    mode_app = "pigApperence_hyphen" if app_hyphen else "pigApperence_compact"
    test_candidate(
        mode_app,
        "돼지 권역별 경락가격(탕박·제주 제외)",
        "전국 탕박(제주 제외 · 권역별 가중평균)",
        1,
        lambda ds: fetch_pig_apperence_day(service_key, ds, hyphen=app_hyphen),
    )

    for eg in ("N", "Y"):
        test_candidate(
            f"pigGrade_single_{eg}",
            f"돼지도체 등급별(단일호출·egradeExceptYn={eg})",
            f"돼지도체 탕박(등외 제외 · 제주 제외 · pigGrade 단일/{eg})",
            1,
            lambda ds, _eg=eg: fetch_pig_grade_day(service_key, ds, _eg, all_sexes=False),
        )

    test_candidate(
        "liveauct",
        "실시간 경매시황중계(탕박·제주 제외)",
        "전국 탕박(제주축협 제외 · 실시간 경매시황 가중평균)",
        1,
        lambda ds: fetch_liveauct_day(service_key, ds),
    )

    exact_fast = [c for c in candidates if c["matched"]]
    if not exact_fast:
        for eg in ("N", "Y"):
            test_candidate(
                f"pigGrade_all_{eg}",
                f"돼지도체 등급별(전체성별 합산·egradeExceptYn={eg})",
                "전국 탕박(등외 제외 · 제주 제외 · 전체 성별 가중평균)",
                4,
                lambda ds, _eg=eg: fetch_pig_grade_day(service_key, ds, _eg, all_sexes=True),
            )

    if not candidates:
        raise RuntimeError(
            "사용 가능한 돼지 경락가격 API 응답이 없습니다. 실행 로그를 확인해 주세요."
        )

    exact = [c for c in candidates if c["matched"]]
    if exact:
        exact.sort(key=lambda c: (c["avg_diff"], c["calls_per_day"]))
        chosen = exact[0]
        log_line(
            logs,
            f"\n=> 검증 일치! [{chosen['label']}] 방식을 자동 선택했습니다. (평균 오차 {chosen['avg_diff']:.1f}원)",
        )
    else:
        candidates.sort(key=lambda c: (c["avg_diff"], c["calls_per_day"]))
        chosen = candidates[0]
        log_line(
            logs,
            f"\n=> [주의] 기준가(4,977원)와 완전히 같은 방식이 없어 가장 가까운 [{chosen['label']}] 방식을 선택했습니다. (평균 오차 {chosen['avg_diff']:.1f}원)",
        )
    return chosen


def fetch_single_day_by_mode(service_key: str, mode_id: str, ymd_str: str):
    if mode_id == "pigApperence_hyphen":
        return fetch_pig_apperence_day(service_key, ymd_str, hyphen=True)
    if mode_id == "pigApperence_compact":
        return fetch_pig_apperence_day(service_key, ymd_str, hyphen=False)
    if mode_id.startswith("pigGrade_single_"):
        eg = mode_id.split("_")[-1]
        return fetch_pig_grade_day(service_key, ymd_str, eg, all_sexes=False)
    if mode_id.startswith("pigGrade_all_"):
        eg = mode_id.split("_")[-1]
        return fetch_pig_grade_day(service_key, ymd_str, eg, all_sexes=True)
    if mode_id == "liveauct":
        return fetch_liveauct_day(service_key, ymd_str)
    raise ValueError(f"알 수 없는 모드: {mode_id}")


def load_cache() -> dict:
    if CACHE_PATH.exists():
        try:
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "records" in data:
                return data
        except Exception:
            pass
    return {"mode": None, "records": {}}


def save_outputs(cache: dict, remaining_days: int):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")

    daily = []
    for ds in sorted(cache["records"].keys()):
        entry = cache["records"][ds]
        if entry.get("holiday") or entry.get("price") is None:
            continue
        dt_obj = datetime.strptime(ds, "%Y-%m-%d").date()
        daily.append(
            {
                "date": ds,
                "weekday": WEEKDAYS_KO[dt_obj.weekday()],
                "price": int(entry["price"]),
                "headCount": entry.get("headCount"),
            }
        )

    mode_info = cache.get("mode") or {}
    payload = {
        "meta": {
            "source": "축산물품질평가원 축산물등급판정정보(OpenAPI)",
            "license": "공공누리 제1유형(출처표시)",
            "criteria": mode_info.get("criteria", "전국 탕박(등외 제외 · 제주 제외)"),
            "modeLabel": mode_info.get("label", ""),
            "modeMatched": bool(mode_info.get("matched", False)),
            "updatedAt": now_kst().strftime("%Y-%m-%d %H:%M KST"),
            "count": len(daily),
            "remainingDays": remaining_days,
        },
        "daily": daily,
    }

    JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    JS_PATH.write_text(
        "window.PIG_PRICE_DATA = " + json.dumps(payload, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )
    return daily


def build_target_dates(start_dt: date, end_dt: date):
    dates = []
    cur = end_dt
    while cur >= start_dt:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur -= timedelta(days=1)
    return dates


def main():
    current_dt = now_kst()
    logs = [f"=== 돼지 도매가격 자동 수집 로그 ({current_dt.strftime('%Y-%m-%d %H:%M:%S KST')}) ==="]
    try:
        service_key, key_src = load_service_key()
        log_line(logs, f"[인증키 확인] {key_src}에서 정상적으로 불러왔습니다.")
    except Exception as e:
        log_line(logs, f"[설정 안내] {e}")
        if not os.environ.get("GITHUB_ACTIONS"):
            LOG_PATH.write_text("\n".join(logs), encoding="utf-8")
        return 1

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cache = load_cache()
    today = current_dt.date()
    today_str = today.strftime("%Y-%m-%d")

    try:
        if not cache.get("mode"):
            chosen = run_probe(service_key, logs)
            cache["mode"] = {
                "mode_id": chosen["mode_id"],
                "label": chosen["label"],
                "criteria": chosen["criteria"],
                "calls_per_day": chosen["calls_per_day"],
                "matched": chosen["matched"],
            }
            cache["records"] = {}
        else:
            log_line(logs, f"[기존 설정 사용] {cache['mode']['label']}")

        mode_id = cache["mode"]["mode_id"]
        target_dates = build_target_dates(START_DATE, today)
        records = cache["records"]

        if mode_id == "pigRepresentativePrice":
            missing = [d for d in target_dates if d not in records or d == today_str]
            if missing:
                s_fetch = min(missing)
                e_fetch = max(missing)
                log_line(logs, f"\n[2단계] 돈육대표가격 일괄 수집 중: {s_fetch} ~ {e_fetch}")
                fetched, info = fetch_pig_representative_range(service_key, s_fetch, e_fetch)
                for ds in missing:
                    if ds in fetched:
                        records[ds] = fetched[ds]
                    elif ds != today_str and ds not in records:
                        records[ds] = {"holiday": True}
                log_line(logs, f"  - 수신 완료: {len(fetched)}건 (구분: {info.get('gubns')})")
            remaining_days = 0
        else:
            todo = [d for d in target_dates if d not in records or d == today_str]
            log_line(logs, f"\n[2단계] 일별 시세 수집 시작 (전체 평일 {len(target_dates)}일 중 확인 대상 {len(todo)}일)")
            quota_hit = False
            processed = 0

            for idx, ds in enumerate(todo, start=1):
                if API_CALL_COUNT + cache["mode"].get("calls_per_day", 1) > MAX_CALLS_PER_RUN:
                    quota_hit = True
                    break
                try:
                    val, _ = fetch_single_day_by_mode(service_key, mode_id, ds)
                except QuotaExceededError as qe:
                    log_line(logs, f"  [한도 알림] {qe}")
                    quota_hit = True
                    break

                if val is not None:
                    records[ds] = val
                    status = f"{val['price']:,}원" + (f" ({val['headCount']:,}두)" if val.get("headCount") else "")
                else:
                    if ds != today_str:
                        records[ds] = {"holiday": True}
                    status = "거래 없음(휴장 또는 마감 전)"

                processed += 1
                if processed == 1 or processed % 20 == 0 or idx == len(todo):
                    log_line(logs, f"  [{processed}/{len(todo)}] {ds}: {status} (누적 호출 {API_CALL_COUNT}건)")

                if processed % 25 == 0:
                    save_outputs(cache, remaining_days=len(todo) - processed)

            remaining_days = len(todo) - processed if quota_hit else 0

        daily = save_outputs(cache, remaining_days=remaining_days)

        log_line(logs, "\n[완료 요약]")
        log_line(logs, f"  - 저장된 유효 거래일: {len(daily)}일")
        log_line(logs, f"  - 이번 실행 API 호출 수: {API_CALL_COUNT}건")
        if daily:
            latest = daily[-1]
            log_line(
                logs,
                f"  - 최신 돈가: {latest['date']} ({latest['weekday']}) {latest['price']:,}원/kg",
            )
            check_map = {r["date"]: r["price"] for r in daily}
            for b_date, b_price in BENCHMARKS[:2]:
                if b_date in check_map:
                    diff = check_map[b_date] - b_price
                    log_line(logs, f"  - 실측 검증 {b_date}: {check_map[b_date]:,}원/kg (기준 {b_price:,}원 대비 {diff:+}원)")
        if remaining_days > 0:
            log_line(
                logs,
                f"  - 안내: 일일 호출 한도 보호를 위해 과거 데이터 {remaining_days}일은 다음 실행 때 이어서 수집됩니다.",
            )

        if not os.environ.get("GITHUB_ACTIONS"):
            LOG_PATH.write_text("\n".join(logs), encoding="utf-8")
        return 0

    except AuthOrFatalApiError as e:
        log_line(logs, f"\n[인증/권한 오류] {sanitize_err(e, service_key)}")
        log_line(logs, "  - 해결 방법: GitHub Secrets(DATA_GO_KR_API_KEY)에 일반 인증키(Decoding)를 정확히 넣었는지 확인하세요.")
        if not os.environ.get("GITHUB_ACTIONS"):
            LOG_PATH.write_text("\n".join(logs), encoding="utf-8")
        return 2
    except QuotaExceededError as e:
        log_line(logs, f"\n[일일 호출 한도 초과] {sanitize_err(e, service_key)}")
        save_outputs(cache, remaining_days=1)
        if not os.environ.get("GITHUB_ACTIONS"):
            LOG_PATH.write_text("\n".join(logs), encoding="utf-8")
        return 0
    except Exception as e:
        log_line(logs, f"\n[오류 발생] {sanitize_err(e, service_key)}")
        if not os.environ.get("GITHUB_ACTIONS"):
            LOG_PATH.write_text("\n".join(logs), encoding="utf-8")
        return 3


if __name__ == "__main__":
    sys.exit(main())
