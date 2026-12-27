// 휴장일 — 새 시세가 없는 날의 정시 실행은 자료를 받고 점검만 다시 하며, 앞 거래일의 시그널을 또 만들지 않는다
import 'reflect-metadata';
import assert from 'node:assert/strict';
import { afterEach, mock, test } from 'node:test';
import axios from 'axios';
import { HealthCheckRunner } from '../../main.healthcheck';
import { PipelineProcessor } from './worker.processor';

// update 만은 진짜 Bull 의 것을 쓴다. 넘긴 값을 더하는 것이 아니라 자료를 통째로 바꾼다
const { update } = require('bull/lib/job').prototype;
const quiet = { log() {}, warn() {}, error() {} };
const COLLECT = ['목록', '가격', '뉴스', '재무', '거시', '수급'];
const ACTIVE: Record<string, number> = { KR: 2768, US: 7749 };
const CHECKED = { status: 'OK', session: '2026-12-24', eligible: 859, hold: [], notes: [], not_ok_streak: 0, watch_alerts: [] };

/** [날짜, 그날 시세가 있는 종목 수] */
type Day = [date: string, n: number];

/**
 * 가짜 큐와 DB 로 저녁 실행을 한 번 돌린다. days 는 시세가 있는 날(최신순), lastRun 은 직전 시그널 실행, checkup 은 점검의 답.
 * 자료를 다 받은 뒤에 한 일과 어떻게 끝났는지를 돌려준다
 */
async function run(market: string, now: string, days: Day[], lastRun: string, { data = { skipIfSessionScored: true } as object, checkup = CHECKED as object } = {}) {
  const steps: string[] = [];
  const queue = (name: string) => ({
    add: async () => { if (!COLLECT.includes(name)) steps.push(name); return { id: 1, finished: async () => ({}) }; },
    getJob: async () => null,
  });
  mock.method(axios, 'post', async () => { steps.push('점검'); if (checkup instanceof Error) throw checkup; return { data: checkup }; });
  const worker = Object.assign(Object.create(PipelineProcessor.prototype), {
    logger: quiet,
    config: { get: (_: string, fallback: string) => fallback },
    alert: { send: async ({ title }: { title: string }) => { steps.push(`알림: ${title}`); return true; } },
    stockListQueue: queue('목록'), pricesQueue: queue('가격'), newsQueue: queue('뉴스'), financialsQueue: queue('재무'),
    macroQueue: queue('거시'), investorFlowQueue: queue('수급'), recsQueue: queue('시그널'), sellSignalQueue: queue('매도'),
    prisma: {
      // 날짜를 주면 그날의 종목 수를, 아니면 시세가 있는 가장 늦은 날을 돌려준다
      $queryRaw: async (_: TemplateStringsArray, ...values: unknown[]) => {
        const at = values.find((v) => v instanceof Date) as Date | undefined;
        return at ? [{ n: days.find(([d]) => d === at.toISOString().slice(0, 10))?.[1] ?? 0 }] : [{ d: new Date(days[0][0]) }];
      },
      stock: { count: async () => ACTIVE[market] },
      macroIndicator: { findFirst: async () => ({ observedAt: new Date(now) }) },
      investorFlowDaily: { findFirst: async () => ({ tradeDate: new Date(now) }) },
      recommendationRun: { findFirst: async () => ({ executedAt: new Date(lastRun) }) },
    },
  });
  const job = { id: 1, data: { market, ...data }, update, progress: async () => {}, queue: { toKey: String, client: { updateData: async () => 0 } } };
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: new Date(now) });
  let end: string | undefined;
  worker.handleRunPipeline(job).then((r: any) => { end = r.skipped ?? '끝'; }, (e: Error) => { end = e.message; });
  while (end === undefined) { mock.timers.tick(15_000); await new Promise((r) => setImmediate(r)); }
  return { end, steps };
}

/** 월요일 저녁의 상태 점검. okDates 는 미국 파이프라인이 성공으로 끝난 날 */
async function mondayAlerts(okDates: string) {
  mock.timers.enable({ apis: ['Date'], now: new Date('2026-12-28T17:41:00Z') });
  const titles: string[] = [];
  process.env.PIPELINE_OK_DATES_US = okDates;
  const prisma = {
    recommendationRun: { findFirst: async ({ where }: any) => ({ executedAt: new Date(where.marketCode === 'US' ? '2026-12-25T09:48:29Z' : '2026-12-28T08:44:00Z') }) },
    $queryRaw: async ({ raw }: TemplateStringsArray) => {
      const sql = raw.join('');
      if (sql.includes('check_runs')) return [{ last_ok: new Date(), behind: 0 }];
      return sql.includes('pg_database_size') ? [{ bytes: 0n }] : [{ last_date: null }];
    },
  };
  const runner = new HealthCheckRunner(prisma as any, { send: async (a: any) => { titles.push(`${a.market} ${a.title}`); return true; } } as any);
  await Object.assign(runner as any, { logger: quiet }).run();
  return titles;
}

afterEach(() => { mock.timers.reset(); mock.restoreAll(); delete process.env.PIPELINE_OK_DATES_US; });

const KR_1224: Day[] = [['2026-12-24', 2768], ['2026-12-23', 2768]];
const held = (session: string) => ({ ...CHECKED, status: 'HELD', session, hold: ['장이 열렸는데 시세가 절반도 오지 않음'], not_ok_streak: 1 });

test('정시 실행인데 새 시세가 없으면 점검만 다시 하고 시그널은 만들지 않는다', async () => {
  // 2026-12-25 성탄절 저녁의 한국 실행. 최신 시세는 12-24 이고 그날 저녁 실행이 이미 썼다
  assert.deepEqual(await run('KR', '2026-12-25T08:34:00Z', KR_1224, '2026-12-24T08:44:50Z'), { end: 'session-already-scored', steps: ['점검'] });
});

test('휴장일에 장외 종목 하나의 시세만 와도 휴장일로 알아본다', async () => {
  // 2026-12-26 미국 실행. 성탄절인데 야후가 VSTD 하나에 12-25 봉을 줘서 '커버리지 부족 1/7749' 로 실패했다
  assert.deepEqual(await run('US', '2026-12-26T09:27:00Z', [['2026-12-25', 1], ['2026-12-24', 6946]], '2026-12-25T09:48:29Z'), { end: 'session-already-scored', steps: ['점검'] });
});

test('연휴가 길어 마지막 거래일이 나흘 넘게 지나도 휴장일로 알아본다', async () => {
  // 2027-02-09 설 대체공휴일의 한국 실행. 마지막 거래일은 2-5(금)
  assert.deepEqual(await run('KR', '2027-02-09T08:34:00Z', [['2027-02-05', 2768]], '2027-02-05T08:44:00Z', { checkup: { ...CHECKED, session: '2027-02-05' } }),
    { end: 'session-already-scored', steps: ['점검'] });
});

test('새 시세가 있으면 정시 실행도 모두 만든다', async () => {
  assert.deepEqual(await run('KR', '2026-12-28T08:34:00Z', [['2026-12-28', 2768], ...KR_1224], '2026-12-24T08:44:50Z', { checkup: { ...CHECKED, session: '2026-12-28' } }),
    { end: '끝', steps: ['점검', '시그널', '매도'] });
});

test('점검이 실패해도 새 시세가 있으면 시그널은 만든다', async () => {
  assert.deepEqual(await run('KR', '2026-12-28T08:34:00Z', [['2026-12-28', 2768], ...KR_1224], '2026-12-24T08:44:50Z', { checkup: new Error('계산 오류') }),
    { end: '끝', steps: ['점검', '알림: 종목 점검 실패', '시그널', '매도'] });
});

test('사람이 직접 돌린 실행은 새 시세가 없어도 다시 만든다', async () => {
  assert.deepEqual(await run('KR', '2026-12-25T08:34:00Z', KR_1224, '2026-12-24T08:44:50Z', { data: {} }), { end: '끝', steps: ['점검', '시그널', '매도'] });
});

test('휴장일에 앞 거래일의 점검이 보류돼도 휴장일로 알아본다', async () => {
  // 12-30 의 자료가 이상해 보류된 채 12-31·1-1 이 휴장인 때. 쉬는 날마다 실패로 끝나면 '연속 미실행' 까지 잘못 알린다
  assert.deepEqual(await run('KR', '2026-12-31T08:34:00Z', [['2026-12-30', 2768]], '2026-12-30T08:44:00Z', { checkup: held('2026-12-30') }),
    { end: 'session-already-scored', steps: ['점검', '알림: 종목 점검 보류'] });
});

for (const [when, n, lastRun] of [
  ['몇 종목만 오면', 334, '2026-12-29T09:48:00Z'],               // 2026-12-16 미국. 야후가 12-15 종가를 비워 보내 334종목만 들어왔다
  ['한 줄도 안 오면', 0, '2026-12-29T09:48:00Z'],
  ['한 줄도 안 오고 앞 거래일의 시그널도 아직이면', 0, '2026-12-25T09:48:00Z'],
] as const) test(`거래일인데 시세가 ${when} 멈춘다`, async () => {
  const days: Day[] = [['2026-12-28', 6946]];
  if (n) days.unshift(['2026-12-29', n]);
  assert.deepEqual(await run('US', '2026-12-30T09:27:00Z', days, lastRun, { checkup: held('2026-12-29') }),
    { end: `[데이터 계약 위반] 가격 커버리지 부족 — 최신일 ${n}/7749종목`, steps: ['점검', '알림: 종목 점검 보류', '알림: 데이터 계약 위반 — 파이프라인 중단'] });
});

test('새 시세가 없는데 점검도 실패하면 휴장일로 넘기지 않는다', async () => {
  // 야후가 끝까지 거절한 날. 수집 작업은 성공으로 끝나므로 최신 시세만 보면 휴장일과 똑같다
  assert.deepEqual(await run('US', '2026-12-30T09:27:00Z', [['2026-12-28', 6946]], '2026-12-29T09:48:00Z', { checkup: new Error('받은 시세가 없습니다') }),
    { end: '2026-12-28 뒤의 시세가 없고 점검도 실패함 — 휴장일이 아니라 시세를 못 받은 것일 수 있음', steps: ['점검', '알림: 종목 점검 실패'] });
});

test('금요일이 휴장이라 토요일 실행이 건너뛴 주에는 월요일에 미갱신을 알리지 않는다', async () => {
  assert.deepEqual(await mondayAlerts('2026-12-25,2026-12-26'), []);
});

test('토요일 실행이 실패한 주에는 월요일에 미갱신을 알린다', async () => {
  assert.deepEqual(await mondayAlerts('2026-12-25'), ['US 시그널 미갱신']);
});
