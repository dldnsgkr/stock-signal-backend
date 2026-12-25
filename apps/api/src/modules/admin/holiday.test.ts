// 휴장일 — 새 시세가 없는 날의 정시 실행은 자료만 받고, 앞 거래일을 다시 계산하지 않는다
import 'reflect-metadata';
import assert from 'node:assert/strict';
import { afterEach, mock, test } from 'node:test';
import { HealthCheckRunner } from '../../main.healthcheck';
import { PipelineProcessor } from './worker.processor';

// update 만은 진짜 Bull 의 것을 쓴다. 넘긴 값을 더하는 것이 아니라 자료를 통째로 바꾼다
const { update } = require('bull/lib/job').prototype;
const quiet = { log() {}, warn() {}, error() {} };

/** 가짜 큐와 DB 로 한국 파이프라인을 돌린다. 자료를 다 받은 뒤에 한 일과 결과를 돌려준다 */
async function run(data: object, latestPrice: string, lastRun: string) {
  const steps: string[] = [];
  const queue = (name: string) => ({
    add: async () => { steps.push(name); return { id: 1, finished: async () => ({}) }; },
    getJob: async () => null,
  });
  const worker = Object.assign(Object.create(PipelineProcessor.prototype), {
    logger: quiet,
    stockListQueue: queue('목록'), pricesQueue: queue('가격'), newsQueue: queue('뉴스'), financialsQueue: queue('재무'),
    macroQueue: queue('거시'), investorFlowQueue: queue('수급'), recsQueue: queue('시그널'), sellSignalQueue: queue('매도'),
    prisma: {
      $queryRaw: async () => [{ d: new Date(latestPrice) }],
      recommendationRun: { findFirst: async () => ({ executedAt: new Date(lastRun) }) },
    },
    validateDataContract: async () => ({ violations: [], warnings: [] }),
    runCheckup: async () => { steps.push('점검'); },
  });
  const job = { id: 1, data: { market: 'KR', ...data }, update, progress: async () => {}, queue: { toKey: String, client: { updateData: async () => 0 } } };
  mock.timers.enable({ apis: ['setTimeout'] });
  let result: any;
  worker.handleRunPipeline(job).then((r: object) => { result = r; }, (e: Error) => { result = e; });
  while (result === undefined) { mock.timers.tick(15_000); await new Promise((r) => setImmediate(r)); }
  return { skipped: result.skipped, steps: steps.slice(steps.indexOf('수급') + 1) };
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

afterEach(() => { mock.timers.reset(); delete process.env.PIPELINE_OK_DATES_US; });

test('정시 실행인데 새 시세가 없으면 점검도 시그널도 만들지 않는다', async () => {
  // 2026-12-25 성탄절 저녁의 한국 실행. 최신 시세는 12-24 이고 그날 저녁 실행이 이미 썼다
  assert.deepEqual(await run({ skipIfSessionScored: true }, '2026-12-24', '2026-12-24T08:44:50Z'), { skipped: 'session-already-scored', steps: [] });
});

test('새 시세가 있으면 정시 실행도 모두 만든다', async () => {
  assert.deepEqual(await run({ skipIfSessionScored: true }, '2026-12-28', '2026-12-24T08:44:50Z'), { skipped: undefined, steps: ['점검', '시그널', '매도'] });
});

test('사람이 직접 돌린 실행은 새 시세가 없어도 다시 만든다', async () => {
  assert.deepEqual(await run({}, '2026-12-24', '2026-12-24T08:44:50Z'), { skipped: undefined, steps: ['점검', '시그널', '매도'] });
});

test('금요일이 휴장이라 토요일 실행이 건너뛴 주에는 월요일에 미갱신을 알리지 않는다', async () => {
  assert.deepEqual(await mondayAlerts('2026-12-25,2026-12-26'), []);
});

test('토요일 실행이 실패한 주에는 월요일에 미갱신을 알린다', async () => {
  assert.deepEqual(await mondayAlerts('2026-12-25'), ['US 시그널 미갱신']);
});
