// 야후가 요청이 많다고 거절할 때 워커가 묶음을 어떻게 이어 부르는가
import 'reflect-metadata';
import assert from 'node:assert/strict';
import { afterEach, mock, test } from 'node:test';
import axios from 'axios';
import { FinancialProcessor, WorkerProcessor } from './worker.processor';

const quiet = { log() {}, warn() {}, error() {} };
const job = { data: { market: 'US' }, progress: async () => {} } as any;

/** 종목 total 개를 묶음으로 주는 가짜 수집 서버를 세운다. 무엇을 불렀고 얼마나 쉬었는지 적는다 */
function server(total: number, answer: (offset: number, limit: number, pauses: number) => object) {
  const offsets: number[] = [], waits: number[] = [];
  mock.method(axios, 'post', async (_url: string, body: { offset: number; limit: number }) => {
    offsets.push(body.offset);
    return { data: answer(body.offset, body.limit, waits.length) };
  });
  mock.method(globalThis, 'setTimeout', (go: () => void, ms: number) => { waits.push(ms); setImmediate(go); });
  const parts = { logger: quiet, prisma: { stock: { count: async () => total } }, config: { get: (_: string, fallback: string) => fallback } };
  return { offsets, waits, parts };
}

/** refused(몇 번째 종목, 지금까지 쉰 횟수) 가 참인 종목에서 거절당한다 */
async function collectPrices(total: number, refused: (at: number, pauses: number) => boolean) {
  const received = new Set<number>();
  const { offsets, waits, parts } = server(total, (offset, limit, pauses) => {
    const last = Math.min(offset + limit, total);
    for (let at = offset; at < last; at++) {
      if (refused(at, pauses)) return { collected: 0, total_in_batch: last - offset, refused_at: at };
      received.add(at);
    }
    return { collected: 0, total_in_batch: last - offset, refused_at: null };
  });
  await Object.assign(Object.create(WorkerProcessor.prototype), parts).handleCollectPrices(job);
  return { offsets, waits, received };
}

afterEach(() => mock.restoreAll());

test('거절이 없으면 쉬지 않고 차례로 받는다', async () => {
  const { offsets, waits, received } = await collectPrices(250, () => false);
  assert.deepEqual(offsets, [0, 100, 200]);
  assert.deepEqual(waits, []);
  assert.equal(received.size, 250);
});

test('거절당하면 1분 쉬고 그 종목부터 다시 받아 하나도 잃지 않는다', async () => {
  const { offsets, waits, received } = await collectPrices(450, (at, pauses) => at >= 282 && pauses < 3);
  assert.deepEqual(offsets, [0, 100, 200, 282, 282, 282, 382]);
  assert.deepEqual(waits, [60_000, 60_000, 60_000]);
  assert.equal(received.size, 450);
});

test('스무 번을 쉬어도 풀리지 않으면 묶음마다 한 번씩만 물어보고, 풀린 뒤부터 다시 받는다', async () => {
  const { offsets, waits, received } = await collectPrices(1_000, (at) => at >= 282 && at < 600);
  assert.equal(waits.length, 20);
  assert.deepEqual(offsets.slice(offsets.lastIndexOf(282)), [282, 382, 482, 582, 682, 782, 882, 982]);
  assert.equal(received.size, 282 + (1_000 - 682));
});

test('재무는 거절당하면 그만두고 다음 실행에 맡긴다', async () => {
  const { offsets, waits, parts } = server(7_749, () => ({ collected: 80, total_in_batch: 200, pending: 200, refused: true }));
  await Object.assign(Object.create(FinancialProcessor.prototype), parts).handleCollectFinancials(job);
  assert.deepEqual([offsets, waits], [[0], []]);
});
