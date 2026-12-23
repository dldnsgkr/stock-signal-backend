// 종목 점검(POST /checkup/run) 결과를 운영 알림으로 바꾼다.
// 같은 문구가 매일 가면 배경 소음이 된다(2026-08 US 8일 공백) — 이틀째부터 며칠째인지를 제목에 적고 사흘째부터 격상한다.

export interface CheckupResult {
  status: 'OK' | 'HELD';
  session: string;
  eligible: number;
  hold: string[];
  notes: string[];
  not_ok_streak: number;
}

export interface CheckupAlert {
  type: 'error' | 'warning';
  title: string;
  detail: string;
}

const days = (streak: number) => (streak >= 2 ? ` ${streak}거래일째` : '');

/** 알릴 것이 없으면 null */
export function checkupAlert(r: CheckupResult): CheckupAlert | null {
  if (r.status === 'HELD') {
    return {
      type: r.not_ok_streak >= 3 ? 'error' : 'warning',
      title: `종목 점검 보류${days(r.not_ok_streak)}`,
      detail: `${r.session} 자료가 이상해 지난 결과를 그대로 둠 — ${[...r.hold, ...r.notes].join(' · ')}`,
    };
  }
  return r.notes.length > 0
    ? { type: 'warning', title: '종목 점검 — 확인할 것', detail: r.notes.join(' · ') }
    : null;
}

/** 호출이 실패했을 때. 분석 서비스가 준 까닭이 있으면 그것을, 없으면(연결 실패·시간 초과) 오류 문구를 쓴다 */
export function checkupFailure(err: any): CheckupAlert {
  const detail = err?.response?.data?.detail;
  return {
    type: 'error',
    title: `종목 점검 실패${days(detail?.not_ok_streak ?? 0)}`,
    detail: String(detail?.error ?? err?.message ?? err).slice(0, 300),
  };
}
