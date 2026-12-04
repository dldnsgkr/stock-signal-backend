// 휴장일 중복 채점 방지 — "최신 가격 세션을 직전 런이 이미 채점했는가".
//
// 파이프라인에는 휴장일 달력이 없어서, 휴장일에도 런이 돌면 새 봉이 없는 채로 전날 세션을
// 한 번 더 채점했다(2026-11-26 추수감사절: 11-27 런이 11-25 세션을 두 번째로 채점).
// 시그널·평가가 그 세션만 두 배로 잡혀 성과 통계에서 하루의 비중이 2배가 된다.
// pipeline.yml 의 12시간 guard 는 24시간 뒤에 오는 런을 못 막는다.
//
// 판정: 직전 런이 '최신 가격일 세션의 마감 이후' 에 실행됐으면 그 세션은 이미 채점된 것이다.
// 달력이 필요 없다 — 휴장일엔 최신 가격일이 안 움직이므로 직전 런이 그 마감 뒤에 있다.
// 정상일엔 수집이 최신 가격일을 오늘 세션으로 밀어, 직전 런(어제)이 그 마감보다 앞선다.
//
// 마감 시각(UTC, 넉넉하게): KR 15:30 KST = 06:30 → 07:00 / US 16:00 ET = 20:00(서머타임)·
// 21:00(표준시) → 21:00. 정시 런은 KR 08시대, US 다음 날 09시대라 양쪽 다 여유가 크다.
const SESSION_CLOSE_UTC_HOUR: Record<string, number> = { KR: 7, US: 21 };

/** priceDate(UTC 자정으로 표현된 세션 날짜)의 마감 시각. 모르는 시장은 그날 끝으로 본다. */
export function sessionCloseUtc(market: string, priceDate: Date): Date {
  const hour = SESSION_CLOSE_UTC_HOUR[market] ?? 24;
  return new Date(Date.UTC(
    priceDate.getUTCFullYear(), priceDate.getUTCMonth(), priceDate.getUTCDate(), hour,
  ));
}

export function isSessionAlreadyScored(
  market: string,
  latestPriceDate: Date | null,
  lastRunExecutedAt: Date | null,
): boolean {
  if (!latestPriceDate || !lastRunExecutedAt) return false;
  return lastRunExecutedAt.getTime() >= sessionCloseUtc(market, latestPriceDate).getTime();
}
