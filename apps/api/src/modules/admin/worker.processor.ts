import { Processor, Process, InjectQueue } from '@nestjs/bull';
import { Logger } from '@nestjs/common';
import { Job, Queue } from 'bull';
import { ConfigService } from '@nestjs/config';
import { Prisma } from '@prisma/client';
import { PrismaService } from '../../prisma/prisma.service';
import axios from 'axios';
import { throwForRetryPolicy } from '../../common/job-errors';
import { AlertService } from '../alert/alert.service';
import { isSessionAlreadyScored } from './session-guard';
import { checkupAlert, checkupFailure } from './checkup-alert';

// 벤치마크 = 동일가중 유니버스 지수 (macro_indicators.indicator_type, 시장은 market_code 로 구분).
//
// 왜 KOSPI/SP500 지수를 안 쓰는가 — KR 지수 시계열이 구성종목과 앞뒤가 안 맞는다.
// 2026-08-10 실측: KOSPI 일간 +17.91%(07-31) / −10.84%(07-28), 08-03 에는 KR 종목 2,758개
// 동일가중 평균(+1.28%)과 **부호까지 반대**(−5.12%)였다. 지수 하나가 구성종목 평균보다
// 2~3배 출렁이는 건 분산효과상 성립할 수 없다. KODEX 200(069500.KS 일간 최대 24%)·
// EWY(11.8%) 등 대체 티커도 전부 같아서 **티커 교체로는 못 고친다.**
// 이 오염된 지수가 alpha_7d/alpha_30d 에 그대로 들어가 KR 임계값 판단을 뒤집어 놓았었다.
//
// 동일가중이 옳은 기준이기도 하다 — 우리는 종목을 동일가중으로 고르므로, 선택 능력은
// 시총가중 지수가 아니라 **같은 날 고를 수 있었던 종목들의 평균** 대비로 재야 한다.
// US 는 SP500 과 거의 붙으므로(2주 +2.44% vs +4.65%) 구현 검증용 대조로 쓸 수 있다.
const BENCHMARK_INDICATOR = 'EW_INDEX';

// FastAPI 호출 헬퍼 — 단일 시도, 재시도는 Bull backoff에 위임
async function callAnalysis(url: string, data: object, timeoutMs = 600000): Promise<any> {
  const res = await axios.post(url, data, { timeout: timeoutMs });
  return res.data;
}

// 배치 크기는 **HTTP 타임아웃(600초) 대비 여유**로 정한다.
// 300 종목은 정상 속도(0.19초/종목)면 57초지만, yfinance 가 느려지면 그대로 뚫린다 —
// 2026-08-18~25 에 US 가격 수집이 매일 600초 타임아웃으로 죽어 최근일 커버리지가
// 7,489 중 540 종목에 그쳤고, 데이터 계약 게이트가 8일간 파이프라인을 막았다.
// (게이트는 제 역할을 했다. 문제는 수집이 완주하지 못한 것)
// 100 종목이면 최악(1.35초/종목)에도 135초라 4배 여유가 생긴다. 총 호출 수는 늘지만
// 배치당 오버헤드는 작다.
const PRICE_BATCH = 100;
const NEWS_BATCH = 30;       // 뉴스는 종목당 yfinance HTTP 1건 → 배치 작게
const FINANCIAL_BATCH = 200;

// 1회 파이프라인 실행당 최대 수집 종목 수 (무한 루프 방지)
const NEWS_MAX_STOCKS = 150;        // 뉴스: ~5분 이내 완료
const FINANCIAL_MAX_STOCKS = 2000;  // 재무: ~40분
const PRICE_MAX_STOCKS = Infinity;  // 주가: 빠르므로 전체

const CHECKUP_TIMEOUT_MS = 300_000; // 종목 점검: 보통 30초 안

// 야후가 요청이 많다고 시세를 거절하면 쉬었다가 거절당한 종목부터 다시 받는다.
// 2026-12-24 밤 미국 실행은 5,682번째 종목부터 거절당했는데, 쉬지 않고 이어 가다 남은 2,067종목을 32초 만에 모두 잃었다.
// 거절이 언제 풀리는지는 알려져 있지 않다 — 쉴 때마다 기록을 남기고, 실행이 끝없이 길어지지 않게 한도를 둔다.
const REFUSED_PAUSE_MS = 60_000;
const REFUSED_MAX_PAUSES = 20;

async function safeProgress(job: Job, pct: number) {
  try { await job.progress(pct); } catch { /* job key expired, ignore */ }
}

@Processor('collect-prices')
export class WorkerProcessor {
  private readonly logger = new Logger(WorkerProcessor.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly config: ConfigService,
  ) {}

  @Process('collect')
  async handleCollectPrices(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Collecting prices for ${market} (batched)...`);
    const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
    const total = await this.prisma.stock.count({ where: { market: { code: market }, isActive: true } });
    const cap = Math.min(total, PRICE_MAX_STOCKS);
    this.logger.log(`Total active stocks for ${market}: ${total} (cap: ${cap})`);
    let offset = 0;
    let totalCollected = 0;
    let pauses = 0;
    try {
      while (offset < cap) {
        await safeProgress(job, Math.round((offset / cap) * 100));
        const data = await callAnalysis(`${analysisUrl}/collect/prices`, { market, offset, limit: PRICE_BATCH });
        totalCollected += data.collected ?? 0;
        this.logger.log(`Price batch offset=${offset}: ${JSON.stringify(data)}`);
        if ((data.total_in_batch ?? 0) === 0) break;
        const refusedAt: number | null = data.refused_at ?? null;
        if (refusedAt !== null && pauses < REFUSED_MAX_PAUSES) {
          pauses++;
          offset = refusedAt;
          this.logger.warn(`야후가 거절함 — ${REFUSED_PAUSE_MS / 60_000}분 쉬고 ${offset}번째 종목부터 다시 받음 (${pauses}/${REFUSED_MAX_PAUSES})`);
          await new Promise((r) => setTimeout(r, REFUSED_PAUSE_MS));
          continue;
        }
        offset += PRICE_BATCH;
        if (refusedAt !== null) this.logger.warn(`야후가 계속 거절함 — ${refusedAt}번째부터 ${offset - 1}번째 종목까지 건너뜀`);
      }
    } catch (err) {
      throwForRetryPolicy(err, `collect-prices/${market} offset=${offset}`);
    }
    await safeProgress(job, 100);
    this.logger.log(`Price collection done for ${market}: ${totalCollected} rows total`);
    return { market, totalCollected };
  }
}

@Processor('collect-stock-list')
export class StockListProcessor {
  private readonly logger = new Logger(StockListProcessor.name);

  constructor(private readonly config: ConfigService) {}

  @Process('collect')
  async handleCollectStockList(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Collecting stock list for ${market}...`);
    try {
      const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
      const data = await callAnalysis(`${analysisUrl}/collect/stock-list`, { market }, 120000);
      this.logger.log(`Stock list sync done: ${JSON.stringify(data)}`);
      return data;
    } catch (err: unknown) {
      throwForRetryPolicy(err, `collect-stock-list/${market}`);
    }
  }
}

@Processor('collect-financials')
export class FinancialProcessor {
  private readonly logger = new Logger(FinancialProcessor.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly config: ConfigService,
  ) {}

  @Process('collect')
  async handleCollectFinancials(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Collecting financials for ${market} (batched)...`);
    const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
    const total = await this.prisma.stock.count({ where: { market: { code: market }, isActive: true } });
    const cap = Math.min(total, FINANCIAL_MAX_STOCKS);
    this.logger.log(`Financials: ${total} total, cap at ${cap}`);
    let totalCollected = 0;
    let processed = 0;
    try {
      // ⚠️ offset 을 증가시키지 말 것 (v3.15.4 회귀).
      // 수집기가 '이번 달 미시도' 를 앞에 놓으므로, 한 배치를 처리하면 그 종목들이
      // 뒤로 밀리고 다음 미시도 종목이 앞으로 온다. 여기서 offset 을 올리면 방금
      // 당겨온 종목을 건너뛴다 — US 7,462 중 2,768 종목이 한 달 내내 미시도로 남았다.
      // 대신 pending(이번 달 미시도 수)이 0 이 되면 한 바퀴 돈 것이므로 멈춘다.
      while (processed < cap) {
        await safeProgress(job, Math.round((processed / cap) * 100));
        const data = await callAnalysis(`${analysisUrl}/collect/financials`, { market, offset: 0, limit: FINANCIAL_BATCH });
        totalCollected += data.collected ?? 0;
        this.logger.log(`Financial batch ${processed}/${cap}: ${JSON.stringify(data)}`);
        processed += FINANCIAL_BATCH;
        if ((data.total_in_batch ?? 0) === 0) break;
        if (data.refused) {
          this.logger.warn(`야후가 거절함 — 남은 재무는 다음 실행에서 받음 (${market})`);
          break;
        }
        // 이번 달 전수를 한 바퀴 돌았다 — 더 돌면 같은 종목을 다시 받는다
        if ((data.pending ?? 0) === 0) {
          this.logger.log(`Financials: 이번 달 전수 완료 (${market})`);
          break;
        }
      }
    } catch (err) {
      throwForRetryPolicy(err, `collect-financials/${market} processed=${processed}`);
    }
    await safeProgress(job, 100);
    this.logger.log(`Financial collection done for ${market}: ${totalCollected} collected`);
    return { market, totalCollected };
  }
}

@Processor('collect-news')
export class NewsProcessor {
  private readonly logger = new Logger(NewsProcessor.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly config: ConfigService,
  ) {}

  @Process('collect')
  async handleCollectNews(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Collecting news for ${market} (batched)...`);
    const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
    const total = await this.prisma.stock.count({ where: { market: { code: market }, isActive: true } });
    const cap = Math.min(total, NEWS_MAX_STOCKS);
    this.logger.log(`News: ${total} total, cap at ${cap}`);
    let offset = 0;
    let totalCollected = 0;
    try {
      while (offset < cap) {
        await safeProgress(job, Math.round((offset / cap) * 100));
        const data = await callAnalysis(`${analysisUrl}/collect/news`, { market, offset, limit: NEWS_BATCH });
        totalCollected += data.collected ?? 0;
        this.logger.log(`News batch offset=${offset}: ${JSON.stringify(data)}`);
        offset += NEWS_BATCH;
        if ((data.total_in_batch ?? 0) === 0) break;
      }
    } catch (err) {
      throwForRetryPolicy(err, `collect-news/${market} offset=${offset}`);
    }
    await safeProgress(job, 100);
    this.logger.log(`News collection done for ${market}: ${totalCollected} articles`);
    return { market, totalCollected };
  }
}

@Processor('generate-recommendations')
export class RecommendationProcessor {
  private readonly logger = new Logger(RecommendationProcessor.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly config: ConfigService,
  ) {}

  @Process('generate')
  async handleGenerateRecommendations(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Generating recommendations for ${market}...`);

    try {
      const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
      let responseData: any;
      try {
        // 원격 DB(Neon/Actions) 에서는 피처 빌드 왕복이 길어질 수 있어 30분 허용
        // (동시성 8 적용 후 실측은 수 분 — 이 타임아웃은 안전 여유다)
        responseData = await callAnalysis(`${analysisUrl}/analysis/generate-signals`, { market }, 1800000);
      } catch (err) {
        throwForRetryPolicy(err, `generate-recommendations/${market}`);
      }
      const { recommendations, modelVersion, runNotes } = responseData;

      let mv = await this.prisma.modelVersion.findUnique({
        where: { versionName: modelVersion },
      });

      if (!mv) {
        mv = await this.prisma.modelVersion.create({
          data: {
            versionName: modelVersion,
            strategyType: 'score_based_v1',
            configJson: {},
            isActive: true,
          },
        });
      }

      // 같은 세션의 재시도면 기존 run 재사용 (중복 방지).
      // ⚠️ '오늘 0시 이후' 로 판정하지 말 것 — GitHub cron 이 3~7.5시간 지연돼 US 런이
      // 자정(UTC)을 넘기면 다음 날짜로 찍히고, 그날 정시 US 런이 그걸 '오늘 런' 으로 보고
      // 덮어써 한 세션이 통째로 사라진다(2026-10-15 실제 발생 직전에 발견).
      // 같은 세션 재시도는 몇 시간 안에 오고, 다음 세션은 최소 16.5시간 뒤(24h − 지연 7.5h)
      // 이므로 10시간 창이면 둘을 구분한다.
      const SAME_SESSION_WINDOW_MS = 10 * 3600 * 1000;
      const existingRun = await this.prisma.recommendationRun.findFirst({
        where: {
          marketCode: market,
          modelVersionId: mv.id,
          executedAt: { gte: new Date(Date.now() - SAME_SESSION_WINDOW_MS) },
        },
        orderBy: { executedAt: 'desc' },
      });

      let run;
      if (existingRun) {
        // 기존 run의 추천을 모두 삭제하고 새로 생성
        await this.prisma.recommendation.deleteMany({
          where: { recommendationRunId: existingRun.id },
        });
        run = existingRun;
        this.logger.log(`Reusing existing run #${run.id} for today`);
      } else {
        run = await this.prisma.recommendationRun.create({
          data: {
            modelVersionId: mv.id,
            runType: 'SCHEDULED',
            marketCode: market,
            notes: runNotes || null,
          },
        });
      }

      await this.prisma.recommendation.createMany({
        data: recommendations.map((r: any) => ({
          recommendationRunId: run.id,
          stockId: r.stockId,
          action: r.action,
          score: r.score,
          confidence: r.confidence,
          entryPrice: r.entryPrice,
          reasonsJson: r.reasons,
          featureSnapshotJson: r.featureSnapshot || {},
          scoreDetailJson: r.scoreDetail || {},
        })),
      });

      this.logger.log(`Saved ${recommendations.length} recommendations for run ${run.id}`);

      // 매수·매도 알림은 2026-12-23 중단 — 시그널이 10년 시험(한국)에서 불합격했다.
      // 워크스페이스 docs/superpowers/specs/2026-12-22-stock-checkup-design.md
      return { runId: run.id, count: recommendations.length };
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      this.logger.error(`Recommendation generation failed: ${msg}`);
      throw err;
    }
  }
}

@Processor('collect-macro')
export class MacroProcessor {
  private readonly logger = new Logger(MacroProcessor.name);

  constructor(private readonly config: ConfigService) {}

  @Process('collect')
  async handleCollectMacro(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Collecting macro indicators for ${market}...`);
    try {
      const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
      const data = await callAnalysis(`${analysisUrl}/collect/macro`, { market });
      this.logger.log(`Macro collection done: ${JSON.stringify(data)}`);
      return data;
    } catch (err: unknown) {
      throwForRetryPolicy(err, `collect-macro/${market}`);
    }
  }
}

@Processor('collect-investor-flow')
export class InvestorFlowProcessor {
  private readonly logger = new Logger(InvestorFlowProcessor.name);

  constructor(private readonly config: ConfigService) {}

  @Process('collect')
  async handleCollectInvestorFlow(job: Job<{ market: string; days?: number }>) {
    const { market, days } = job.data;
    if (market !== 'KR') {
      this.logger.log(`Investor flow is KR-only, skipping ${market}`);
      return { market, skipped: true };
    }
    this.logger.log(`Collecting investor flow for ${market}${days ? ` (days=${days})` : ''}...`);
    try {
      const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
      // 백필(days 큼)은 KRX 호출이 일자당 4건이라 오래 걸린다 — 30분 여유
      const data = await callAnalysis(
        `${analysisUrl}/collect/investor-flow`,
        { market, ...(days ? { days } : {}) },
        1800000,
      );
      this.logger.log(`Investor flow collection done: ${JSON.stringify(data)}`);
      return data;
    } catch (err: unknown) {
      throwForRetryPolicy(err, `collect-investor-flow/${market}`);
    }
  }
}

@Processor('check-sell-signals')
export class SellSignalProcessor {
  private readonly logger = new Logger(SellSignalProcessor.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly config: ConfigService,
  ) {}

  @Process('check')
  async handleCheckSellSignals(job: Job<{ market: string }>) {
    const { market } = job.data;
    this.logger.log(`Checking SELL signals for ${market}...`);

    const ninetyDaysAgo = new Date(Date.now() - 90 * 86400000);

    const openBuys = await this.prisma.recommendation.findMany({
      where: {
        action: 'BUY',
        recommendedAt: { gte: ninetyDaysAgo },
        sellSignal: { is: null },
        stock: { market: { code: market } },
      },
      select: { id: true, stockId: true, score: true, entryPrice: true },
    });

    if (openBuys.length === 0) {
      this.logger.log(`No open BUY recommendations for ${market}`);
      return { checked: 0, generated: 0 };
    }

    this.logger.log(`Checking ${openBuys.length} open BUY recs for ${market}`);

    const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');

    // 분석 서비스는 종목 단위로 feature 를 계산하므로(중복 캐시), 호출 1건이
    // axios 10분 timeout 안에 끝나도록 유니크 종목 수 기준으로 나눠 보낸다.
    // US 는 유니크 종목이 7천 개라 통짜 호출이 매일 timeout 으로 죽었다.
    const byStock = new Map<number, typeof openBuys>();
    for (const r of openBuys) {
      const list = byStock.get(r.stockId);
      if (list) list.push(r);
      else byStock.set(r.stockId, [r]);
    }
    const stockIds = [...byStock.keys()];
    const CHUNK_STOCKS = 1500;

    const sellSignals: any[] = [];
    try {
      for (let i = 0; i < stockIds.length; i += CHUNK_STOCKS) {
        const chunkRecs = stockIds
          .slice(i, i + CHUNK_STOCKS)
          .flatMap(id => byStock.get(id)!);
        const responseData: any = await callAnalysis(`${analysisUrl}/analysis/generate-sell-signals`, {
          market,
          buy_recommendations: chunkRecs.map(r => ({
            id: r.id,
            stock_id: r.stockId,
            buy_score: Number(r.score),
          })),
        });
        sellSignals.push(...(responseData?.sell_signals ?? []));
        await safeProgress(job, Math.round(Math.min(100, ((i + CHUNK_STOCKS) / stockIds.length) * 100)));
        this.logger.log(`SELL check chunk ${i / CHUNK_STOCKS + 1}/${Math.ceil(stockIds.length / CHUNK_STOCKS)} done (${market})`);
      }
    } catch (err) {
      throwForRetryPolicy(err, `check-sell-signals/${market}`);
    }
    if (sellSignals.length === 0) {
      this.logger.log(`No SELL signals generated for ${market}`);
      return { checked: openBuys.length, generated: 0 };
    }

    const entryPriceMap = new Map(openBuys.map(r => [r.id, r.entryPrice]));

    await this.prisma.sellSignal.createMany({
      data: sellSignals.map((s: any) => ({
        buyRecommendationId: s.buy_recommendation_id,
        stockId: s.stock_id,
        currentScore: s.current_score,
        entryPrice: entryPriceMap.get(s.buy_recommendation_id) ?? s.exit_price,
        exitPrice: s.exit_price ?? null,
        reasons: s.reasons ?? [],
      })),
      skipDuplicates: true,
    });

    this.logger.log(`Generated ${sellSignals.length} SELL signals for ${market}`);

    // 매도 알림도 보내지 않는다 (위 generate-recommendations 의 주석 참고)
    return { checked: openBuys.length, generated: sellSignals.length };
  }
}

@Processor('run-pipeline')
export class PipelineProcessor {
  private readonly logger = new Logger(PipelineProcessor.name);

  constructor(
    @InjectQueue('collect-stock-list') private stockListQueue: Queue,
    @InjectQueue('collect-prices') private pricesQueue: Queue,
    @InjectQueue('collect-news') private newsQueue: Queue,
    @InjectQueue('collect-financials') private financialsQueue: Queue,
    @InjectQueue('collect-macro') private macroQueue: Queue,
    @InjectQueue('collect-investor-flow') private investorFlowQueue: Queue,
    @InjectQueue('generate-recommendations') private recsQueue: Queue,
    @InjectQueue('check-sell-signals') private sellSignalQueue: Queue,
    private readonly prisma: PrismaService,
    private readonly config: ConfigService,
    private readonly alert: AlertService,
  ) {}

  // ── P2-11 데이터 계약 검증 ─────────────────────────────────────────────
  // Phase 2(수집) 직후 · Phase 3(추천 생성) 직전에 검사한다.
  // 오염·결측 데이터로 시그널을 만드는 것보다 파이프라인을 세우는 게 낫다.
  //
  // violations(중단)와 warnings(경고 후 진행)를 나눈다 — 기준은 **그 데이터가
  // 채점·평가에 실제로 들어가는가**다. KR 수급은 점수 미반영 적재 전용인데도
  // 중단 사유였던 탓에, KRX 로그인 요구 변경(2026-09-15) 하나로 KR 시그널이
  // 18일간 전면 중단됐다. 보조 데이터는 시그널을 볼모로 잡지 않는다.
  private async validateDataContract(
    market: string,
    latest: Date | null,
  ): Promise<{ violations: string[]; warnings: string[] }> {
    const problems: string[] = [];
    const warnings: string[] = [];
    const dayMs = 86400000;

    // 1. 가격 신선도 — 최신 수집일이 4일(주말+휴일 감안) 넘게 오래되면 위반
    if (!latest) {
      problems.push('가격 데이터 없음');
    } else {
      const ageDays = (Date.now() - latest.getTime()) / dayMs;
      if (ageDays > 4) problems.push(`가격 최신일 ${latest.toISOString().slice(0, 10)} (${Math.floor(ageDays)}일 경과)`);

      // 2. 커버리지 — 최신일에 가격이 있는 종목이 활성 종목의 절반 미만이면 위반
      type CountRow = { n: bigint };
      const [cov] = await this.prisma.$queryRaw<CountRow[]>`
        SELECT COUNT(DISTINCT p.stock_id) AS n FROM price_daily p
        JOIN stocks s ON s.id = p.stock_id
        JOIN markets m ON m.id = s.market_id
        WHERE m.code = ${market} AND p.date = ${latest}
      `;
      const active = await this.prisma.stock.count({ where: { market: { code: market }, isActive: true } });
      const covered = Number(cov?.n ?? 0);
      if (active > 0 && covered < Math.max(100, active * 0.5)) {
        problems.push(`가격 커버리지 부족 — 최신일 ${covered}/${active}종목`);
      }
    }

    // 3. 벤치마크 지수 — **경고만.** EW_INDEX 는 성과 평가(알파) 전용이고 채점에는 안 쓰인다.
    // 평가 job 도 읽기 전에 price_daily 에서 다시 만든다. 중단 사유로 두면 평가가 며칠
    // 밀렸을 때 시그널까지 선다(2026-12-02 KR 이 '5일 미갱신' 으로 두 번 막혔다 —
    // 11-30 Neon 접속 장애 + evaluate cron 지연의 연쇄). 수급과 같은 원칙이다.
    const benchmark = BENCHMARK_INDICATOR;
    const bench = await this.prisma.macroIndicator.findFirst({
      where: { marketCode: market, indicatorType: benchmark },
      orderBy: { observedAt: 'desc' },
      select: { observedAt: true },
    });
    if (!bench) warnings.push(`벤치마크(${benchmark}) 지수 없음`);
    else if (Date.now() - bench.observedAt.getTime() > 5 * dayMs) {
      warnings.push(`벤치마크(${benchmark}) ${Math.floor((Date.now() - bench.observedAt.getTime()) / dayMs)}일 미갱신`);
    }

    // 4. KR 수급 신선도 — **경고만.** 수급은 점수 미반영(적재 전용·/flow 표시)이라
    // 오래돼도 시그널 품질과 무관하다. 중단 사유로 두면 KRX 쪽 변경 하나가
    // 시그널 전체를 몇 주씩 세운다(2026-09-16~10-02 실제로 그랬다).
    if (market === 'KR') {
      const flow = await this.prisma.investorFlowDaily.findFirst({
        orderBy: { tradeDate: 'desc' },
        select: { tradeDate: true },
      });
      if (flow && Date.now() - flow.tradeDate.getTime() > 5 * dayMs) {
        warnings.push(`수급 데이터 ${Math.floor((Date.now() - flow.tradeDate.getTime()) / dayMs)}일 미갱신`);
      }
    }

    return { violations: problems, warnings };
  }

  /** 시세가 한 줄이라도 있는 가장 늦은 날. 거래일이 아닐 수 있다 — 휴장일에도 야후가 장외 종목 한둘의 봉을 준다(미국 2026-09-07 RVPH, 12-25 VSTD) */
  private async lastPriceDate(market: string): Promise<Date | null> {
    const [row] = await this.prisma.$queryRaw<{ d: Date | null }[]>`
      SELECT MAX(p.date) AS d FROM price_daily p
      JOIN stocks s ON s.id = p.stock_id
      JOIN markets m ON m.id = s.market_id
      WHERE m.code = ${market}
    `;
    return row?.d ?? null;
  }

  private async isDone(queue: Queue, jobId: string): Promise<boolean> {
    try {
      const j = await queue.getJob(jobId);
      if (!j) return true; // removed = completed (removeOnComplete)
      return (await j.isCompleted()) || (await j.isFailed());
    } catch {
      return true;
    }
  }

  /**
   * 종목 점검 — 이번 실행에서 받은 시세(분석 서비스의 임시 파일)로 계산해 저장한다.
   * 보류되거나 실패해도 예외를 던지지 않는다. 시그널 생성은 이 결과와 상관없이 이어져야 한다.
   * 정상이면 점검한 거래일(YYYY-MM-DD), 아니면 null 을 돌려준다.
   */
  private async runCheckup(market: string): Promise<string | null> {
    let alert, session: string | null = null;
    try {
      const analysisUrl = this.config.get('ANALYSIS_SERVICE_URL', 'http://localhost:8000');
      const result = await callAnalysis(`${analysisUrl}/checkup/run`, { market }, CHECKUP_TIMEOUT_MS);
      this.logger.log(`[Pipeline] Checkup ${market}: ${JSON.stringify(result)}`);
      alert = checkupAlert(result);
      if (result.status === 'OK') session = result.session;
    } catch (err) {
      alert = checkupFailure(err);
      this.logger.error(`[Pipeline] Checkup ${market} failed: ${alert.detail}`);
    }
    if (alert) await this.alert.send({ ...alert, market }).catch(e => this.logger.error(`Checkup alert failed: ${e}`));
    return session;
  }

  @Process({ name: 'run', concurrency: 2 })
  async handleRunPipeline(job: Job<{ market: string; currentStep?: string; skipIfSessionScored?: boolean }>) {
    const { market } = job.data;
    // 지금 단계를 적는다. Bull 의 update 는 자료를 통째로 바꾸므로 받은 값도 함께 넣는다.
    // 단계만 넣었더니 skipIfSessionScored 가 첫 단계에서 지워져 휴장일을 건너뛰지 못했다(2026-12-25 한국)
    const step = (currentStep: string) => job.update({ ...job.data, currentStep }).catch(() => {});
    this.logger.log(`Pipeline starting for ${market}`);

    // Phase 1: 종목 목록 동기화
    await step('stock-list');
    await safeProgress(job, 0);
    this.logger.log(`[Pipeline] Phase 1: stock list`);
    const slJob = await this.stockListQueue.add('collect', { market }, {
      attempts: 3, timeout: 120000,
      backoff: { type: 'exponential', delay: 5000 },
    });
    const listed = await slJob.finished();
    if (listed?.errors > 0) {
      await this.alert.send({
        type: 'warning', title: '종목 목록을 갱신하지 못함 — 기존 목록으로 계속', market,
        detail: `오류 ${listed.errors}건. 미국은 SEC_CONTACT 비밀값이 있는지 볼 것`,
      });
    }
    await safeProgress(job, 15);

    // Phase 2: 주가 + 뉴스 + 재무 + 거시 병렬 수집
    await step('data-collection');
    this.logger.log(`[Pipeline] Phase 2: parallel data collection`);
    const [pJob, nJob, fJob, mJob] = await Promise.all([
      this.pricesQueue.add('collect',     { market }, { attempts: 4, backoff: { type: 'exponential', delay: 10000 } }),
      this.newsQueue.add('collect',       { market }, { attempts: 4, backoff: { type: 'exponential', delay: 10000 } }),
      this.financialsQueue.add('collect', { market }, { attempts: 4, backoff: { type: 'exponential', delay: 10000 } }),
      this.macroQueue.add('collect',      { market }, { attempts: 3, backoff: { type: 'exponential', delay: 5000  } }),
    ]);
    // 수급(투자자 순매수)은 KR 전용 — KRX 데이터
    const flowJob = market === 'KR'
      ? await this.investorFlowQueue.add('collect', { market }, { attempts: 3, backoff: { type: 'exponential', delay: 10000 } })
      : null;

    // job.finished() 대신 15초 폴링 사용:
    // - 15초마다 event loop가 깨어나 Bull lock 갱신 타이머가 정상 작동
    // - job.finished()는 pubsub 의존이라 lock 만료 시 hang될 수 있음
    const POLL_MS = 15_000;
    const MAX_WAIT_MS = 2 * 60 * 60_000; // 최대 2시간 대기
    const phase2Start = Date.now();
    while (true) {
      await new Promise(r => setTimeout(r, POLL_MS));
      const elapsed = Date.now() - phase2Start;
      if (elapsed > MAX_WAIT_MS) {
        this.logger.warn(`[Pipeline] Phase 2 timeout after ${Math.round(elapsed / 60000)}min — proceeding`);
        break;
      }
      const done = await Promise.all([
        this.isDone(this.pricesQueue, String(pJob.id)),
        this.isDone(this.newsQueue, String(nJob.id)),
        this.isDone(this.financialsQueue, String(fJob.id)),
        this.isDone(this.macroQueue, String(mJob.id)),
        flowJob ? this.isDone(this.investorFlowQueue, String(flowJob.id)) : Promise.resolve(true),
      ]);
      const pct = 15 + Math.min(64, Math.round((elapsed / MAX_WAIT_MS) * 64));
      await safeProgress(job, pct);
      this.logger.log(`[Pipeline] Phase 2 status: prices=${done[0]} news=${done[1]} financials=${done[2]} macro=${done[3]} flow=${done[4]}`);
      if (done.every(Boolean)) break;
    }
    await safeProgress(job, 80);

    // Phase 2.5: 종목 점검 (시그널을 대신할 새 계산 — 실패해도 시그널은 계속).
    // 시그널용 검사에 걸리는 날에도 돌아야 하고, 받은 시세가 온전한지와 그 시세의 마지막 거래일을 여기서 안다.
    await step('checkup');
    this.logger.log(`[Pipeline] Phase 2.5: checkup`);
    const checked = await this.runCheckup(market);
    const latest = checked ? new Date(checked) : await this.lastPriceDate(market);

    // Phase 2.6: 휴장일 중복 채점 방지 (정시 자동 호출만 — 수동 실행은 항상 채점한다).
    // 수집을 마친 뒤에도 마지막 거래일이 직전 런이 이미 채점한 세션이면 새 봉이 없는 것이다.
    // 수집은 이미 끝났으므로 뉴스·재무·거시는 평소대로 쌓인다. 근거: session-guard.ts
    if (job.data.skipIfSessionScored) {
      const lastRun = await this.prisma.recommendationRun.findFirst({
        where: { marketCode: market },
        orderBy: { executedAt: 'desc' },
        select: { executedAt: true },
      });
      if (isSessionAlreadyScored(market, latest, lastRun?.executedAt ?? null)) {
        const session = latest!.toISOString().slice(0, 10);
        // 야후가 끝까지 거절해도 수집 작업은 성공으로 끝나 휴장일과 똑같아 보인다. 휴장일이라는 말은 점검이 정상일 때만 믿는다
        if (!checked) throw new Error(`${session} 뒤의 시세가 없고 점검도 정상이 아님 — 휴장일이 아니라 시세를 못 받은 것일 수 있음`);
        this.logger.warn(
          `[Pipeline] ${market} 최신 세션 ${session} 은 ${lastRun!.executedAt.toISOString()} 런이 이미 채점함 ` +
          `— 새 봉 없음(휴장일로 판단), 시그널·SELL 생성을 건너뜀`,
        );
        await safeProgress(job, 100);
        return { market, done: true, skipped: 'session-already-scored', session };
      }
    }

    // Phase 2.7: 데이터 계약 검증 — 위반 시 시그널 생성 전에 중단, 경고는 알리고 진행
    await step('data-contract');
    const { violations, warnings } = await this.validateDataContract(market, latest);
    if (violations.length > 0) {
      await this.alert.send({
        type: 'error',
        title: '데이터 계약 위반 — 파이프라인 중단',
        market,
        detail: violations.join(' · '),
      });
      throw new Error(`[데이터 계약 위반] ${violations.join(' · ')}`);
    }
    if (warnings.length > 0) {
      await this.alert.send({
        type: 'warning',
        title: '데이터 경고 — 시그널은 생성됨',
        market,
        detail: warnings.join(' · '),
      });
      this.logger.warn(`[Pipeline] Data contract warnings for ${market}: ${warnings.join(' · ')}`);
    }
    this.logger.log(`[Pipeline] Data contract OK for ${market}`);

    // Phase 3: 추천 시그널 생성
    await step('recommendations');
    this.logger.log(`[Pipeline] Phase 3: recommendations`);
    const rJob = await this.recsQueue.add('generate', { market }, {
      attempts: 3,
      backoff: { type: 'exponential', delay: 15000 },
    });
    await rJob.finished();
    await safeProgress(job, 95);

    // Phase 4: SELL 시그널 체크
    await step('sell-check');
    this.logger.log(`[Pipeline] Phase 4: SELL signal check`);
    const sellJob = await this.sellSignalQueue.add('check', { market }, {
      attempts: 2,
      backoff: { type: 'exponential', delay: 5000 },
    });
    await sellJob.finished();
    await safeProgress(job, 100);

    this.logger.log(`Pipeline completed for ${market}`);
    return { market, done: true };
  }
}

@Processor('evaluate-recommendations')
export class EvaluationProcessor {
  private readonly logger = new Logger(EvaluationProcessor.name);

  constructor(private readonly prisma: PrismaService) {}

  @Process('evaluate')
  async handleEvaluate(_job: Job) {
    this.logger.log('Evaluating recommendation results...');

    const now = new Date();
    const cutoff1d  = new Date(now.getTime() - 1  * 86400000);
    const cutoff7d  = new Date(now.getTime() - 7  * 86400000);
    const cutoff30d = new Date(now.getTime() - 30 * 86400000);

    // (1) result 없는 신규 (1일+), (2) return7d 미집계 (7일+), (3) return30d 미집계 (30일+)
    const dueFilter: Prisma.RecommendationWhereInput = {
      OR: [
        { recommendedAt: { lte: cutoff1d },  result: { is: null } },
        { recommendedAt: { lte: cutoff7d },  result: { is: { return7d: null } } },
        { recommendedAt: { lte: cutoff30d }, result: { is: { return30d: null } } },
      ],
    };

    // 평가가 밀리면 대상이 수만 건이 되어, 한 번에 적재하면 PM2 메모리 상한(1500M)에 걸려 죽는다.
    // id 커서로 끊어 읽는다. stock 관계는 이 루프에서 쓰지 않으므로 include 하지 않는다.
    // 지수는 시장별 수백 행뿐이라 통째로 올려두고 메모리에서 조회한다.
    // (추천 건마다 DB 를 치면 평가 시간이 몇 배로 늘어난다)
    // 벤치마크는 price_daily 파생이므로 읽기 전에 최신 가격으로 다시 만든다.
    await this.rebuildBenchmarkIndex();
    const benchmarks = await this.loadBenchmarkSeries();

    const BATCH_SIZE = 2000;
    let cursorId = 0;
    let scanned = 0;
    let evaluated = 0;

    for (;;) {
      const recs = await this.prisma.recommendation.findMany({
        where: { AND: [dueFilter, { id: { gt: cursorId } }] },
        include: { result: true, run: { select: { marketCode: true } } },
        orderBy: { id: 'asc' },
        take: BATCH_SIZE,
      });

      if (recs.length === 0) break;

      // 갱신되지 않는 행(updates 없음)도 커서가 넘어가므로 무한 루프가 되지 않는다.
      cursorId = recs[recs.length - 1].id;
      scanned += recs.length;

      for (const rec of recs) {
        const existing = rec.result;
        const needs1d  = existing?.return1d  == null;
        const needs7d  = existing?.return7d  == null;
        const needs30d = existing?.return30d == null;

        if (!needs1d && !needs7d && !needs30d) continue;

        // recommendations.entry_price 는 추천 시점의 '원시가' 스냅샷이다.
        // 반면 price_daily 는 auto_adjust=True 로 수집돼 배당·액면병합 때 과거 종가가
        // 소급 재조정된다. 두 기준을 빼면 수익률이 어긋난다 — 1:250 병합 종목에서
        // 24,900% 같은 값이 나와 전체 평균이 -1.3% 에서 +13.5% 로 뒤집혔다.
        // 진입가도 같은 조정 시계열에서 다시 뽑아 기준을 맞춘다.
        const entry = await this.getClosestPrice(rec.stockId, rec.recommendedAt);
        if (entry === null || entry === 0) continue;

        const [price1d, price7d, price30d] = await Promise.all([
          needs1d  ? this.getClosestPrice(rec.stockId, new Date(rec.recommendedAt.getTime() + 86400000))       : Promise.resolve(null),
          needs7d  ? this.getClosestPrice(rec.stockId, new Date(rec.recommendedAt.getTime() + 7  * 86400000)) : Promise.resolve(null),
          needs30d ? this.getClosestPrice(rec.stockId, new Date(rec.recommendedAt.getTime() + 30 * 86400000)) : Promise.resolve(null),
        ]);

        const updates: Record<string, number | boolean | null> = {};
        if (price1d  !== null) { const r = (price1d  - entry) / entry; updates.return1d  = r; updates.hit1d  = r > 0; }
        if (price7d  !== null) { const r = (price7d  - entry) / entry; updates.return7d  = r; updates.hit7d  = r > 0; }
        if (price30d !== null) { const r = (price30d - entry) / entry; updates.return30d = r; updates.hit30d = r > 0; }

        if (Object.keys(updates).length === 0) continue;

        // 같은 기간 지수 수익률과 초과수익(alpha). 지수 값이 없으면 해당 구간만 건너뛴다.
        const series    = benchmarks.get(rec.run.marketCode);
        const benchBase = this.benchmarkAt(series, rec.recommendedAt);
        if (benchBase !== null && benchBase !== 0) {
          const benchReturn = (days: number): number | null => {
            const b = this.benchmarkAt(
              series, new Date(rec.recommendedAt.getTime() + days * 86400000),
            );
            return b === null ? null : (b - benchBase) / benchBase;
          };
          const setAlpha = (days: number, retKey: string, benchKey: string, alphaKey: string) => {
            if (updates[retKey] === undefined) return;
            const br = benchReturn(days);
            if (br === null) return;
            updates[benchKey] = br;
            updates[alphaKey] = (updates[retKey] as number) - br;
          };
          setAlpha(1,  'return1d',  'benchmarkReturn1d',  'alpha1d');
          setAlpha(7,  'return7d',  'benchmarkReturn7d',  'alpha7d');
          setAlpha(30, 'return30d', 'benchmarkReturn30d', 'alpha30d');
        }

        await this.prisma.recommendationResult.upsert({
          where:  { recommendationId: rec.id },
          create: { recommendationId: rec.id, ...updates },
          update: updates,
        });
        evaluated++;
      }

      this.logger.log(`Evaluation progress: evaluated=${evaluated} scanned=${scanned} cursor=${cursorId}`);
    }

    this.logger.log(`Evaluated ${evaluated} recommendations (scanned ${scanned})`);
    return { evaluated, scanned };
  }

  // 동일가중 유니버스 지수를 price_daily 에서 다시 만들어 macro_indicators 에 적재한다.
  // 파생값이라 매번 통째로 다시 만든다 — 가격이 소급 조정돼도 지수가 따라 고쳐진다(1.8초).
  //
  // 필터 셋의 의미:
  //   date - pd <= 10  — 장기 거래정지·수집공백 후 재개분. 그 사이 변동이 하루치로 잡힌다
  //   abs(ret) <= 0.5  — 데이터 오류 컷. KR 가격제한은 ±30% 라 정상 봉은 안 잘린다
  //   count(*) >= 50   — 구성종목이 적은 날(휴장 경계 등)은 평균이 못 믿을 값이 된다
  // ret >= -0.5 가 보장되므로 ln(1+ret) 은 정의역을 벗어나지 않는다.
  private async rebuildBenchmarkIndex(): Promise<void> {
    const rows = await this.prisma.$executeRaw`
      INSERT INTO macro_indicators (market_code, indicator_type, value, observed_at)
      WITH px AS (
        SELECT m.code AS mkt, p.date, p.close,
               lag(p.close) OVER w AS pc, lag(p.date) OVER w AS pd
        FROM price_daily p
        JOIN stocks s ON s.id = p.stock_id
        JOIN markets m ON m.id = s.market_id
        WINDOW w AS (PARTITION BY p.stock_id ORDER BY p.date)
      ), r AS (
        SELECT mkt, date, (close - pc) / pc AS ret
        FROM px
        WHERE pc > 0 AND pd IS NOT NULL
          AND date - pd <= 10
          AND abs((close - pc) / pc) <= 0.5
      ), d AS (
        SELECT mkt, date, avg(ret) AS ret
        FROM r GROUP BY 1, 2 HAVING count(*) >= 50
      )
      -- ::varchar 를 빼지 말 것 — INSERT SELECT 목록의 파라미터는 타입 추론이 안 걸릴 수 있다
      -- (v3.12.3 의 make_interval(days => bigint) 과 같은 부류)
      SELECT mkt, ${BENCHMARK_INDICATOR}::varchar,
             round((1000 * exp(sum(ln(1 + ret)) OVER (PARTITION BY mkt ORDER BY date)))::numeric, 6),
             date::timestamp
      FROM d
      ON CONFLICT (market_code, indicator_type, observed_at)
      DO UPDATE SET value = EXCLUDED.value
    `;
    this.logger.log(`Benchmark index rebuilt: ${rows} rows`);
  }

  private async loadBenchmarkSeries(): Promise<Map<string, { t: number; v: number }[]>> {
    const rows = await this.prisma.macroIndicator.findMany({
      where: { indicatorType: BENCHMARK_INDICATOR },
      select: { marketCode: true, observedAt: true, value: true },
      orderBy: { observedAt: 'asc' },
    });

    const series = new Map<string, { t: number; v: number }[]>();
    for (const r of rows) {
      const list = series.get(r.marketCode) ?? [];
      list.push({ t: r.observedAt.getTime(), v: Number(r.value) });
      series.set(r.marketCode, list);
    }

    for (const [market, list] of series) {
      this.logger.log(`Benchmark ${market}: ${list.length} observations`);
    }
    return series;
  }

  // 목표일 이하 최신 지수값. 너무 오래된 값이면 쓰지 않는다(가격과 동일한 기준).
  private benchmarkAt(
    series: { t: number; v: number }[] | undefined,
    target: Date,
  ): number | null {
    if (!series?.length) return null;
    const tt = target.getTime();
    if (tt > Date.now()) return null;
    const floor = tt - EvaluationProcessor.PRICE_MAX_STALE_DAYS * 86400000;
    for (let i = series.length - 1; i >= 0; i--) {
      if (series[i].t <= tt) return series[i].t >= floor ? series[i].v : null;
    }
    return null;
  }

  // 목표일 직전 가격이 이보다 오래되면(상장폐지·수집중단) 평가하지 않는다.
  // 가장 가까운 가격을 무조건 쓰면 entry_price 와 같은 값이 잡혀 수익률이 0으로 왜곡된다.
  // 장기 연휴를 감안해 7일로 둔다.
  private static readonly PRICE_MAX_STALE_DAYS = 7;

  private async getClosestPrice(stockId: number, targetDate: Date): Promise<number | null> {
    if (targetDate > new Date()) return null; // 아직 해당 날짜가 오지 않음
    const oldest = new Date(
      targetDate.getTime() - EvaluationProcessor.PRICE_MAX_STALE_DAYS * 86400000,
    );
    const price = await this.prisma.priceDaily.findFirst({
      where: { stockId, date: { lte: targetDate, gte: oldest } },
      orderBy: { date: 'desc' },
    });
    return price ? Number(price.close) : null;
  }
}
