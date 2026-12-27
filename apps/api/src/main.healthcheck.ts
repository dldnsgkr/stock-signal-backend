// 일일 헬스체크 원샷 실행기 — GitHub Actions(healthcheck.yml) 용.
//
// EC2 시절엔 API 프로세스의 @Cron(SchedulerService.runDailyHealthCheck)이 돌았다.
// 서버리스에는 상시 프로세스가 없으므로, 같은 점검을 한 번 실행하고 종료하는 진입점을 둔다.
// Bull/Redis 가 필요 없도록 AdminService 대신 필요한 조회를 직접 한다(같은 임계값).
import { Injectable, Logger, Module } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { NestFactory } from '@nestjs/core';
import { PrismaModule } from './prisma/prisma.module';
import { PrismaService } from './prisma/prisma.service';
import { AlertModule } from './modules/alert/alert.module';
import { AlertService } from './modules/alert/alert.service';

// scheduler.service.ts 와 같은 값 — 바꾸면 둘 다 바꿀 것(컷오버 후엔 이쪽이 원본)
const SIGNAL_DANGER_HOURS = 72;
const PRICE_DANGER_DAYS = 5;
const STREAK_ALERT_DAYS = 2;

/** YYYY-MM-DD (UTC) */
const ymd = (d: Date) => d.toISOString().slice(0, 10);

/**
 * 휴장일 판정 — 그날 파이프라인 워크플로가 **성공으로 끝났는데 시그널이 없으면** 휴장일이다.
 * 파이프라인은 휴장일에 새 봉이 없으면 시그널 생성을 건너뛰고 성공으로 끝난다(session-guard.ts).
 * 게이트·수집·채점 실패는 워크플로가 실패로 끝나므로 여기 안 잡힌다. 달력이 필요 없다.
 * healthcheck.yml 이 GitHub API 로 성공 런 날짜를 뽑아 PIPELINE_OK_DATES_<시장> 에 쉼표로 넣는다.
 * 값이 없으면(조회 실패 포함) 빈 집합 — 예전처럼 전부 미실행으로 센다(알리는 쪽으로 실패).
 */
function pipelineOkDates(market: string): Set<string> {
  const raw = process.env[`PIPELINE_OK_DATES_${market}`] ?? '';
  return new Set(raw.split(',').map((x) => x.trim()).filter((x) => /^\d{4}-\d{2}-\d{2}$/.test(x)));
}

/**
 * 시작일 다음날부터 끝일까지 훑어, 파이프라인이 성공한 날(excused)과 그렇지 않은 영업일(missed)을 센다.
 * 성공한 날은 토요일도 센다 — 금요일이 휴장이면 미국은 토요일 실행이 건너뛰고, 다음 시그널은 화요일에 나온다.
 */
function businessDaysBetween(from: Date, to: Date, okDates: Set<string> = new Set()): { missed: number; excused: number } {
  let missed = 0;
  let excused = 0;
  const d = new Date(from);
  d.setUTCHours(0, 0, 0, 0);
  const end = new Date(to);
  end.setUTCHours(0, 0, 0, 0);
  while (d < end) {
    d.setUTCDate(d.getUTCDate() + 1);
    const wd = d.getUTCDay();
    if (okDates.has(ymd(d))) excused++;
    else if (wd !== 0 && wd !== 6) missed++;
  }
  return { missed, excused };
}

@Injectable()
export class HealthCheckRunner {
  private readonly logger = new Logger('HealthCheck');

  constructor(
    private readonly prisma: PrismaService,
    private readonly alert: AlertService,
  ) {}

  async run(): Promise<number> {
    const now = new Date();
    let alerts = 0;

    for (const market of ['US', 'KR']) {
      const lastRun = await this.prisma.recommendationRun.findFirst({
        where: { marketCode: market },
        orderBy: { executedAt: 'desc' },
        select: { executedAt: true },
      });

      // 1) 연속 미실행 — 영업일 수를 제목에 박고 길수록 문구를 세게(같은 알림 반복은 무시된다)
      if (!lastRun) {
        await this.alert.send({ type: 'error', title: '파이프라인 성공 이력 없음', market, detail: '추천 런이 한 번도 기록되지 않았습니다' });
        alerts++;
      } else {
        // 휴장일(파이프라인은 성공했는데 새 세션이 없던 날)은 미실행으로 세지 않는다 —
        // 연휴(12-31~1-1, 설·추석)마다 '연속 미실행' 오경보가 나면 진짜 경보까지 무시하게 된다.
        const { missed: days, excused } = businessDaysBetween(lastRun.executedAt, now, pipelineOkDates(market));
        if (excused > 0) this.logger.log(`${market} 휴장으로 판단한 실행 ${excused}번 (파이프라인 성공·새 세션 없음)`);
        if (days >= STREAK_ALERT_DAYS) {
          const sev = days >= 5 ? '🚨 심각' : days >= 3 ? '⚠️ 지속' : '주의';
          await this.alert.send({
            type: 'error',
            title: `${sev} — ${market} 파이프라인 ${days}일 연속 미실행`,
            market,
            detail: `${days}영업일 연속 시그널 미생성 (마지막 성공 ${lastRun.executedAt.toISOString().slice(0, 10)}). `
              + `GitHub Actions 의 pipeline 워크플로 실패 로그를 확인하세요.`,
          });
          alerts++;
        } else {
          const ageH = Math.round((now.getTime() - lastRun.executedAt.getTime()) / 3600000);
          // 휴장이 낀 구간은 시간 기준으로도 길어지는 게 정상이다(연휴 + 주말)
          if (ageH > SIGNAL_DANGER_HOURS && excused === 0) {
            await this.alert.send({ type: 'error', title: '시그널 미갱신', market, detail: `${ageH}시간 미업데이트 — 파이프라인 확인 필요` });
            alerts++;
          }
          this.logger.log(`${market} 마지막 런 ${ageH}시간 전`);
        }
      }

      // 2) 가격 신선도
      type Row = { last_date: Date | null };
      const [p] = await this.prisma.$queryRaw<Row[]>`
        SELECT MAX(pd.date) AS last_date FROM price_daily pd
        JOIN stocks s ON s.id = pd.stock_id JOIN markets m ON m.id = s.market_id
        WHERE m.code = ${market}
      `;
      if (p?.last_date) {
        const ageDays = Math.round((now.getTime() - new Date(p.last_date).getTime()) / 86400000);
        if (ageDays > PRICE_DANGER_DAYS) {
          await this.alert.send({ type: 'error', title: '가격 데이터 미수집', market, detail: `${ageDays}일째 수집 안 됨` });
          alerts++;
        }
        this.logger.log(`${market} 최신 가격일 ${new Date(p.last_date).toISOString().slice(0, 10)} (${ageDays}일 전)`);
      }
    }

    // 3) Neon 무료 한도 — 프로젝트당 1GB(2026-12-04 콘솔·공식 문서 확인. 이전 가정 512MB 는 낡았다).
    // 넘으면 쓰기가 막혀 파이프라인이 통째로 멈춘다. Neon 집계는 pg_database_size 보다
    // 50MB 가량 크게 잡히므로(477MB 일 때 콘솔 525MB) 경고선은 여유를 두고 850MB.
    type SizeRow = { bytes: bigint };
    const [sz] = await this.prisma.$queryRaw<SizeRow[]>`SELECT pg_database_size(current_database()) AS bytes`;
    const mb = Number(sz.bytes) / 1024 / 1024;
    this.logger.log(`DB 용량 ${mb.toFixed(0)}MB / 1024MB`);
    if (mb > 850) {
      await this.alert.send({
        type: 'warning',
        title: 'DB 용량 한도 임박',
        detail: `Neon ${mb.toFixed(0)}MB / 1024MB — neon-retention.sql 의 보존 창을 줄일 것(추천 90→75일 등)`,
      });
      alerts++;
    }

    this.logger.log(alerts === 0 ? '모든 점검 정상' : `경고 ${alerts}건 발송`);
    return alerts;
  }
}

@Module({
  imports: [ConfigModule.forRoot({ isGlobal: true }), PrismaModule, AlertModule],
  providers: [HealthCheckRunner],
})
class HealthCheckModule {}

async function main() {
  const app = await NestFactory.createApplicationContext(HealthCheckModule, { logger: ['log', 'warn', 'error'] });
  try {
    await app.get(HealthCheckRunner).run();
  } finally {
    await app.close();
  }
}

if (require.main === module) {
  main().catch((e) => {
    console.error('[HealthCheck] 실행 오류:', e);
    process.exit(1);
  });
}
