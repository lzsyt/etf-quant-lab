package cn.etfquantlab;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import cn.etfquantlab.api.QuantClient;
import cn.etfquantlab.api.Store;
import cn.etfquantlab.forecast.ForecastRunService;
import cn.etfquantlab.forward.ForwardNews;
import cn.etfquantlab.forward.ForwardService;
import cn.etfquantlab.fund.FundResearchService;
import cn.etfquantlab.fund.FundScheduler;
import cn.etfquantlab.gold.GoldScheduler;
import cn.etfquantlab.market.MarketService;
import cn.etfquantlab.prediction.AnalysisService;
import cn.etfquantlab.prediction.PredictionService;
import cn.etfquantlab.research.ResearchReportService;
import cn.etfquantlab.scheduling.DailyScheduler;
import cn.etfquantlab.scheduling.DailyService;
import cn.etfquantlab.scheduling.NightlyScheduler;
import cn.etfquantlab.scheduling.TaskService;
import cn.etfquantlab.strategy.ResearchService;
import java.time.Instant;
import java.time.LocalDate;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionTemplate;

/** 真实隔离队列验证午夜边界、采集依赖与重启恢复，业务执行均为Mock。 */
@SpringBootTest(properties = "etf.worker-delay=3600000")
@org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc
@Transactional
class NightlySchedulingTest {
    private static final LocalDate DAY = LocalDate.of(2040, 2, 1);
    private static final Instant NIGHT = Instant.parse("2040-02-01T15:00:00Z");
    @Autowired private Store store;
    @Autowired private org.springframework.test.web.servlet.MockMvc mvc;
    @Autowired private TransactionTemplate tx;
    @MockitoBean private QuantClient quant;
    private final AnalysisService news = mock(AnalysisService.class);
    private final FundResearchService funds = mock(FundResearchService.class);
    private final ForwardService forward = mock(ForwardService.class);
    private TaskService worker;

    /** 仅对隔离库的测试事务操作，其他夹具暂停并在结束后自动回滚。 */
    @BeforeEach
    void prepare() {
        assertThat(store.db.queryForObject("select current_database()", String.class))
                .isEqualTo("etf_quant_lab_test");
        store.db.update("update task_execution set status='PAUSED'");
        worker =
                new TaskService(
                        store,
                        mock(MarketService.class),
                        mock(ResearchService.class),
                        tx,
                        mock(DailyService.class),
                        mock(ResearchReportService.class),
                        mock(PredictionService.class),
                        forward,
                        news,
                        mock(ForwardNews.class));
        ReflectionTestUtils.setField(worker, "funds", funds);
        when(news.collect()).thenReturn(store.json.createObjectNode());
        when(funds.sync("007169")).thenReturn(Map.of("status", "READY"));
    }

    /** 每个测试退出其心跳线程，不遗留后台数据库访问。 */
    @AfterEach
    void close() {
        worker.closeHeartbeat();
    }

    /** 时钟提前唤醒不耗掉整晚；后续分钟到达23点后只规划一次，白天与午夜不规划。 */
    @Test
    void earlyWakeupRetriesInsideNightWindow() throws Exception {
        DailyScheduler daily = mock(DailyScheduler.class);
        FundScheduler fundPlan = mock(FundScheduler.class);
        GoldScheduler goldPlan = mock(GoldScheduler.class);
        NightlyScheduler scheduler = new NightlyScheduler(daily, fundPlan, goldPlan, store, tx);
        assertThat(
                        NightlyScheduler.class
                                .getMethod("tick")
                                .getAnnotation(Scheduled.class)
                                .fixedDelay())
                .isEqualTo(60000);
        scheduler.tick(NIGHT.minusSeconds(1));
        org.mockito.Mockito.verifyNoInteractions(daily, fundPlan, goldPlan);
        scheduler.tick(NIGHT.plusSeconds(30));
        scheduler.tick(NIGHT.plusSeconds(90));
        scheduler.tick(NIGHT.plusSeconds(3600));
        scheduler.tick(NIGHT.plusSeconds(43200));
        verify(daily).schedule(NIGHT.plusSeconds(30));
        org.mockito.Mockito.verifyNoMoreInteractions(daily);
        scheduler.tick(NIGHT.plusSeconds(86400));
        verify(daily).schedule(NIGHT.plusSeconds(86400));
    }

    /** 管理员补跑放行最近一晚，重复提交不重置失败次数；依旧等待同晚采集成功。 */
    @Test
    void manualNightlyRunIsIdempotentAndRequiresCollection() {
        DailyScheduler daily = mock(DailyScheduler.class);
        var scheduler =
                new NightlyScheduler(
                        daily, mock(FundScheduler.class), mock(GoldScheduler.class), store, tx);
        org.mockito.Mockito.doAnswer(
                        invocation -> {
                            worker.enqueueNightlyNews(DAY);
                            nav(DAY);
                            return null;
                        })
                .when(daily)
                .scheduleManual(NIGHT);
        Instant daytime = NIGHT.plusSeconds(43200);
        var first = scheduler.runLatest(daytime);
        assertThat(first.get("nightly_date")).isEqualTo(DAY);
        assertThat(first.get("released")).isEqualTo(2);
        assertThat(scheduler.runLatest(daytime).get("released")).isEqualTo(0);
        UUID id = nav(DAY);
        when(news.collect()).thenThrow(new IllegalStateException("ISOLATED_FAILURE"));
        worker.consume(daytime);
        worker.consume(daytime);
        assertThat(state(id)).isEqualTo("QUEUED");
        verify(funds, never()).sync(any());
        org.mockito.Mockito.doReturn(store.json.createObjectNode()).when(news).collect();
        store.db.update(
                "update task_execution set updated_at=now()-interval '6 minutes' where task_type='NEWS_COLLECT' and request->>'nightly_date'=?",
                DAY.toString());
        worker.consume(daytime);
        worker.consume(daytime);
        assertThat(state(id)).isEqualTo("SUCCEEDED");
        assertThat(scheduler.runLatest(daytime).get("released")).isEqualTo(0);
        worker.consume(daytime);
        verify(funds).sync("007169");
    }

    /** 休市日手动补跑走统一资料准备，不能被旧模拟日终的当日交易时段判断直接跳过。 */
    @Test
    void manualEtfPreparesDataEvenWhenLegacyForwardIsEnabled() {
        TaskService tasks = mock(TaskService.class);
        var market = mock(MarketService.class);
        var dates = mock(PredictionService.class);
        when(market.tradingDayStatus(DAY)).thenReturn(true);
        when(dates.latestExpected(NIGHT)).thenReturn(DAY);
        when(tasks.unifiedEnabled()).thenReturn(true);
        var daily = new DailyScheduler(tasks, dates, store, market, true);
        ReflectionTestUtils.setField(daily, "forwardEnabled", true);
        daily.scheduleManual(NIGHT);
        verify(tasks, never())
                .enqueueNightly(
                        org.mockito.ArgumentMatchers.eq("FORWARD_EOD"), any(), any(), any());
        verify(tasks, org.mockito.Mockito.times(12))
                .enqueueNightly(
                        org.mockito.ArgumentMatchers.eq("FORECAST_PREPARE"),
                        any(),
                        any(),
                        org.mockito.ArgumentMatchers.eq(DAY));
        verify(tasks, org.mockito.Mockito.times(9))
                .enqueueNightlyForecast(
                        any(),
                        any(),
                        org.mockito.ArgumentMatchers.anyInt(),
                        any(),
                        org.mockito.ArgumentMatchers.eq(DAY));
    }

    /** 复用周/月任务到新一晚时清除旧人工许可，防止后续自动任务白天执行。 */
    @Test
    void nextNightDoesNotInheritManualPermission() {
        UUID id = nav(DAY);
        store.db.update(
                "update task_execution set request=request || '{\"manual_nightly\":true}'::jsonb where id=?",
                id);
        nav(DAY.plusDays(1));
        assertThat(
                        store.db.queryForObject(
                                "select request->>'manual_nightly' is not null from task_execution where id=?",
                                Boolean.class,
                                id))
                .isFalse();
    }

    /** 不同领域重复登记共用一条新闻任务，新闻失败时不能领取已经排队的业务任务。 */
    @Test
    void oneCollectionMustSucceedBeforeBusinessTasks() {
        UUID nav = nav(DAY);
        for (int i = 0; i < 3; i++) worker.enqueueNightlyNews(DAY);
        assertThat(
                        store.db.queryForObject(
                                "select count(*) from task_execution where business_key=?",
                                Integer.class,
                                "NEWS_COLLECT:nightly-news:" + DAY))
                .isEqualTo(1);
        when(news.collect()).thenThrow(new IllegalStateException("ISOLATED_FAILURE"));
        worker.consume(NIGHT);
        worker.consume(NIGHT.plusSeconds(2));
        assertThat(state(nav)).isEqualTo("QUEUED");
        verify(funds, never()).sync(any());
        org.mockito.Mockito.doReturn(store.json.createObjectNode()).when(news).collect();
        store.db.update(
                "update task_execution set updated_at=now()-interval '6 minutes' where business_key=?",
                "NEWS_COLLECT:nightly-news:" + DAY);
        worker.consume(NIGHT.plusSeconds(360));
        worker.consume(NIGHT.plusSeconds(362));
        assertThat(state(nav)).isEqualTo("SUCCEEDED");
        verify(funds).sync("007169");
    }

    /** 白天无论排队、租约过期或失败重试都不领取，过期批次下一晚也不补跑。 */
    @ParameterizedTest
    @CsvSource({
        "QUEUED,2040-02-02T08:00:00Z",
        "RUNNING,2040-02-02T08:00:00Z",
        "FAILED,2040-02-02T08:00:00Z",
        "QUEUED,2040-02-01T22:00:00Z",
        "QUEUED,2040-02-02T15:00:00Z"
    })
    void daytimeAndExpiredTasksStayUnclaimed(String status, String clock) {
        savedNews(DAY);
        UUID id = nav(DAY);
        store.db.update(
                "update task_execution set status=?,attempts=1,updated_at=now()-interval '1 hour',heartbeat_at=null where id=?",
                status,
                id);
        worker.consume(Instant.parse(clock));
        assertThat(state(id)).isEqualTo(status);
        verify(funds, never()).sync(any());
    }

    /** 午夜后仍属于前一晚，允许已启动批次在6点之前串行完成。 */
    @Test
    void existingNightContinuesAcrossMidnight() {
        savedNews(DAY);
        UUID id = nav(DAY);
        worker.consume(Instant.parse("2040-02-01T17:00:00Z"));
        assertThat(state(id)).isEqualTo("SUCCEEDED");
    }

    /** 人工任务不受新增自动时段限制，不需要伪造夜间采集记录。 */
    @Test
    void manualNavRemainsAvailableDuringDaytime() {
        UUID id =
                (UUID)
                        worker.enqueue(
                                        "FUND_NAV",
                                        store.json.valueToTree(Map.of("fund_code", "007169")),
                                        UUID.randomUUID().toString())
                                .get("id");
        worker.consume(Instant.parse("2040-02-02T08:00:00Z"));
        assertThat(state(id)).isEqualTo("SUCCEEDED");
    }

    /** 原月任务未运行时可在下一晚重新排队；成功结果保持原日期且不重复执行。 */
    @Test
    void recurringKeyReschedulesOnlyUnfinishedWork() {
        UUID id = nav(DAY);
        assertThat(nav(DAY.plusDays(1))).isEqualTo(id);
        assertThat(requestDay(id)).isEqualTo("2040-02-02");
        store.db.update("update task_execution set status='SUCCEEDED' where id=?", id);
        nav(DAY.plusDays(2));
        assertThat(requestDay(id)).isEqualTo("2040-02-02");
    }

    /** 预测完成后派生的评价继承夜间日期，不能漏过自动任务门禁。 */
    @ParameterizedTest
    @org.junit.jupiter.params.provider.ValueSource(booleans = {false, true})
    void forecastEvaluationInheritsNightlyWindow(boolean manual) {
        savedNews(DAY);
        ForecastRunService runs = mock(ForecastRunService.class);
        ReflectionTestUtils.setField(worker, "forecastRuns", runs);
        UUID runId = UUID.randomUUID();
        when(runs.create(any())).thenReturn(runId);
        when(runs.execute(runId))
                .thenReturn(
                        store.json.valueToTree(
                                Map.of(
                                        "status",
                                        "COMPLETED",
                                        "request",
                                        Map.of(
                                                "asset",
                                                "007169",
                                                "target",
                                                "FUND_NAV_UP",
                                                "horizon",
                                                5))));
        worker.enqueueNightlyForecast("007169", "FUND_NAV_UP", 5, "test-night", DAY);
        if (manual) {
            store.db.update(
                    "update task_execution set request=request || '{\"manual_nightly\":true}'::jsonb where task_type='FORECAST_RUN' and request->>'nightly_date'=?",
                    DAY.toString());
        }
        worker.consume(NIGHT);
        UUID evaluation =
                store.db.queryForObject(
                        "select id from task_execution where business_key=?",
                        UUID.class,
                        "FORECAST_EVALUATE:after-run:" + runId);
        assertThat(requestDay(evaluation)).isEqualTo(DAY.toString());
        worker.consume(Instant.parse("2040-02-01T22:00:00Z"));
        if (manual) {
            verify(runs).evaluate(any());
        } else {
            assertThat(state(evaluation)).isEqualTo("QUEUED");
            verify(runs, never()).evaluate(any());
        }
    }

    /** 自动前瞻日终明确关闭内部再次采集，保留原人工入口。 */
    @Test
    void nightlyForwardUsesAlreadySavedNews() {
        savedNews(DAY);
        when(forward.run(false, false)).thenReturn(Map.of("status", "SUCCEEDED"));
        worker.enqueueNightly("FORWARD_EOD", store.json.createObjectNode(), "test-night", DAY);
        worker.consume(NIGHT);
        verify(forward).run(false, false);
        verify(forward, never()).run(false);
        verify(news, never()).collect();
    }

    /** 补跑入口必须登录并携带CSRF，缺任一条件都不能写队列或调用模型。 */
    @Test
    void manualEndpointRequiresAuthenticationAndCsrf() throws Exception {
        mvc.perform(
                        org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post(
                                        "/api/system/nightly/run")
                                .with(
                                        org.springframework.security.test.web.servlet.request
                                                .SecurityMockMvcRequestPostProcessors.csrf()))
                .andExpect(
                        org.springframework.test.web.servlet.result.MockMvcResultMatchers.status()
                                .isUnauthorized());
        mvc.perform(
                        org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post(
                                        "/api/system/nightly/run")
                                .with(
                                        org.springframework.security.test.web.servlet.request
                                                .SecurityMockMvcRequestPostProcessors.user(
                                                "admin")))
                .andExpect(
                        org.springframework.test.web.servlet.result.MockMvcResultMatchers.status()
                                .isForbidden());
    }

    /** 仅在测试库标记前置采集完成，不调用真实来源。 */
    private void savedNews(LocalDate day) {
        worker.enqueueNightlyNews(day);
        store.db.update(
                "update task_execution set status='SUCCEEDED' where business_key=?",
                "NEWS_COLLECT:nightly-news:" + day);
    }

    /** 原子批次时间相同时，也先更新净值，不能用旧资料抢先冻结预测。 */
    @Test
    void preparationPrecedesForecastInAtomicBatch() {
        savedNews(DAY);
        UUID forecast =
                (UUID)
                        worker.enqueueNightly(
                                        "FORECAST_RUN",
                                        store.json.valueToTree(Map.of("asset", "007169")),
                                        "test-order",
                                        DAY)
                                .get("id");
        UUID nav = nav(DAY);
        worker.consume(NIGHT);
        assertThat(state(nav)).isEqualTo("SUCCEEDED");
        assertThat(state(forecast)).isEqualTo("QUEUED");
    }

    /** 明确补跑的黄金任务可以白天执行，仍要求模块开启及采集成功。 */
    @Test
    void explicitManualGoldRunsDuringDaytime() {
        var gold = mock(cn.etfquantlab.gold.GoldService.class);
        when(gold.enabled()).thenReturn(true);
        when(gold.sync(any())).thenReturn(store.json.valueToTree(Map.of("status", "READY")));
        ReflectionTestUtils.setField(worker, "gold", gold);
        savedNews(DAY);
        UUID id =
                (UUID)
                        worker.enqueueNightly(
                                        "GOLD_SYNC",
                                        store.json.valueToTree(Map.of("manual_nightly", true)),
                                        "manual-gold",
                                        DAY)
                                .get("id");
        worker.consume(NIGHT.plusSeconds(43200));
        assertThat(state(id)).isEqualTo("SUCCEEDED");
        verify(gold).sync(any());
    }

    /** 固定键便于验证跨夜更新，实际业务净值键仍按日期独立。 */
    private UUID nav(LocalDate day) {
        return (UUID)
                worker.enqueueNightly(
                                "FUND_NAV",
                                store.json.valueToTree(Map.of("fund_code", "007169")),
                                "test-night-nav",
                                day)
                        .get("id");
    }

    /** 读取真实持久任务状态。 */
    private String state(UUID id) {
        return store.db.queryForObject(
                "select status from task_execution where id=?", String.class, id);
    }

    /** 核对日期只写入队列请求，不依赖进程内存。 */
    private String requestDay(UUID id) {
        return store.db.queryForObject(
                "select request->>'nightly_date' from task_execution where id=?", String.class, id);
    }
}
