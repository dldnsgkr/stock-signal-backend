-- 종목 점검(check_v1) 표 다섯 개. 추가만 한다 — 기존 표는 건드리지 않는다.
-- Neon 에는 prisma migrate 를 쓰지 않는다. psql 로 한 번 적용한다(-v ON_ERROR_STOP=1 --single-transaction).
-- market 은 모두 markets.code 와 같은 값(KR / US)이다.

-- 시장 × 거래일마다 한 행. 화면은 status = 'OK' 인 가장 최근 거래일만 읽는다
CREATE TABLE "check_runs" (
    "id"             SERIAL       NOT NULL,
    "market"         VARCHAR(10)  NOT NULL,
    "session_date"   DATE         NOT NULL,
    "rule_version"   VARCHAR(20)  NOT NULL,
    "status"         VARCHAR(10)  NOT NULL,
    "eligible_count" INTEGER,
    "note"           TEXT,
    "notified_at"    TIMESTAMP(3),
    "created_at"     TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "finished_at"    TIMESTAMP(3),
    CONSTRAINT "check_runs_pkey" PRIMARY KEY ("id"),
    CONSTRAINT "check_runs_status_check" CHECK ("status" IN ('OK', 'HELD', 'FAILED'))
);
CREATE UNIQUE INDEX "check_runs_market_session_date_rule_version_key"
    ON "check_runs"("market", "session_date", "rule_version");

-- 등급을 매긴 종목 × 거래일. 60일만 둔다(neon-retention.sql)
CREATE TABLE "stock_checks" (
    "stock_id"       INTEGER       NOT NULL,
    "session_date"   DATE          NOT NULL,
    "market"         VARCHAR(10)   NOT NULL,
    "run_id"         INTEGER       NOT NULL,
    "vol_grade"      SMALLINT      NOT NULL,
    "reasons"        TEXT[]        NOT NULL DEFAULT '{}',
    "new_reasons"    TEXT[]        NOT NULL DEFAULT '{}',
    "unknown"        TEXT[]        NOT NULL DEFAULT '{}',
    "reason_count"   SMALLINT      NOT NULL,
    "loss_two_years" BOOLEAN       NOT NULL DEFAULT false,
    "turnover20"     DECIMAL(22,2) NOT NULL,
    "created_at"     TIMESTAMP(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "stock_checks_pkey" PRIMARY KEY ("stock_id", "session_date"),
    CONSTRAINT "stock_checks_vol_grade_check" CHECK ("vol_grade" BETWEEN 1 AND 5),
    CONSTRAINT "stock_checks_stock_id_fkey" FOREIGN KEY ("stock_id")
        REFERENCES "stocks"("id") ON DELETE CASCADE ON UPDATE CASCADE,
    CONSTRAINT "stock_checks_run_id_fkey" FOREIGN KEY ("run_id")
        REFERENCES "check_runs"("id") ON DELETE CASCADE ON UPDATE CASCADE
);
CREATE INDEX "stock_checks_market_session_date_idx" ON "stock_checks"("market", "session_date");

-- 종목마다 최신 한 행. session_date 는 이 가격의 날짜다 — 오늘 시세가 없는 종목은 마지막으로 거래된 날이 남는다.
-- status: OK LOW_TURNOVER TOO_NEW HALTED NOT_COMMON PRICE_CHECK NO_DATA (등급을 매기지 않은 까닭)
-- 비율은 0.0421 꼴이다. 이유마다 화면에 붙이는 수치: vol20 최근 20거래일 일별 로그수익률의 표준편차, ret20 20거래일 수익률,
-- from_high 1년 최고가 대비, ret_year 최근 한 달을 뺀 1년 수익률(미국), volume_ratio 최근 5일 거래량 ÷ 그 전 60일 평균(미국),
-- share_growth 1년 전 대비 주식 수 배수(한국, 분할 몫 제외), listed_on 첫 거래일(상장 1년 미만일 때만).
-- debt_ratio 는 한국이 부채총계 ÷ 자본총계, 미국이 이자 내는 빚 ÷ 자기자본이라 서로 견주지 않는다.
-- income_period_end 는 순이익의, fin_period_end 는 자본·부채의 기준일. 은행·보험·증권은 분기 순이익을 알 수 없어
-- 순이익만 지난 연간 값이다. 미국은 둘 다 야후에서 받은 달의 1일이다.
-- fin_currency 는 미국 종목의 재무 통화(야후). USD 가 아니면 net_income_ttm 과 pbr 을 달러로 읽으면 안 된다.
CREATE TABLE "stock_facts" (
    "stock_id"       INTEGER      NOT NULL,
    "session_date"   DATE,
    "status"         VARCHAR(20)  NOT NULL DEFAULT 'NO_DATA',
    "close"          DECIMAL(18,4),
    "change_pct"     DECIMAL(12,4),
    "turnover20"     DECIMAL(22,2),
    "ret20"          DECIMAL(12,4),
    "from_high"      DECIMAL(12,4),
    "vol20"          DECIMAL(12,4),
    "ret_year"       DECIMAL(12,4),
    "volume_ratio"   DECIMAL(12,4),
    "share_growth"   DECIMAL(12,4),
    "listed_on"      DATE,
    "shares"         DECIMAL(22,2),
    "shares_date"    DATE,
    "market_cap"     DECIMAL(22,2),
    "equity"         DECIMAL(22,2),
    "net_income_ttm" DECIMAL(22,2),
    "debt_ratio"     DECIMAL(12,4),
    "pbr"            DECIMAL(12,4),
    "per"            DECIMAL(12,4),
    "income_period_end" DATE,
    "fin_period_end" DATE,
    "fin_currency"   VARCHAR(3),
    "updated_at"     TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "stock_facts_pkey" PRIMARY KEY ("stock_id"),
    CONSTRAINT "stock_facts_stock_id_fkey" FOREIGN KEY ("stock_id")
        REFERENCES "stocks"("id") ON DELETE CASCADE ON UPDATE CASCADE
);

-- 매달 마지막 거래일의 결과와 석 달 뒤 성적. 지우지 않는다(그래서 종목 삭제도 막는다).
-- scored_at 이 있는데 min_ret_60 이 비어 있으면 산 날 거래가 없던 종목이라 성적에서 뺀다
CREATE TABLE "check_outcomes" (
    "stock_id"     INTEGER      NOT NULL,
    "session_date" DATE         NOT NULL,
    "rule_version" VARCHAR(20)  NOT NULL,
    "market"       VARCHAR(10)  NOT NULL,
    "vol_grade"    SMALLINT     NOT NULL,
    "reasons"      TEXT[]       NOT NULL,
    "reason_count" SMALLINT     NOT NULL,
    "entry_date"   DATE,
    "min_ret_60"   DECIMAL(9,4),
    "ret_60"       DECIMAL(9,4),
    "scored_at"    TIMESTAMP(3),
    CONSTRAINT "check_outcomes_pkey" PRIMARY KEY ("stock_id", "session_date", "rule_version"),
    CONSTRAINT "check_outcomes_stock_id_fkey" FOREIGN KEY ("stock_id")
        REFERENCES "stocks"("id") ON DELETE RESTRICT ON UPDATE CASCADE
);
CREATE INDEX "check_outcomes_market_scored_at_idx" ON "check_outcomes"("market", "scored_at");

-- 한국 회사 × 분기(DART). available_from 부터 알 수 있던 것으로 친다. 3년만 둔다
-- equity 는 지배주주 몫(주가순자산비율용), total_equity 는 전체(부채비율용)
CREATE TABLE "kr_financials" (
    "code"           VARCHAR(6)   NOT NULL,
    "period_end"     DATE         NOT NULL,
    "quarter"        SMALLINT     NOT NULL,
    "available_from" DATE         NOT NULL,
    "net_income_ttm" DECIMAL(22,2),
    "equity"         DECIMAL(22,2),
    "total_equity"   DECIMAL(22,2),
    "assets"         DECIMAL(22,2),
    "capital"        DECIMAL(22,2),
    "capital_common" DECIMAL(22,2),
    "updated_at"     TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "kr_financials_pkey" PRIMARY KEY ("code", "period_end", "quarter")
);
