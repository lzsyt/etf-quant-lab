package cn.etfquantlab.gold;

import cn.etfquantlab.api.Store;
import cn.etfquantlab.scheduling.TaskService;
import java.time.DayOfWeek;
import java.time.Instant;
import java.time.ZoneId;
import java.time.temporal.TemporalAdjusters;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** 黄金与其他资产同在23点排队，保留按月训练、按周预测及串行优先级。 */
@Component
public class GoldScheduler {
    private final TaskService tasks;
    private final Store store;
    private final boolean scheduling;
    private final GoldService gold;
    private final DayOfWeek researchDay;

    /** 业务日期按北京时间确定，持久业务键保证同一周期不会重复执行。 */
    public GoldScheduler(
            TaskService tasks,
            Store store,
            GoldService gold,
            @Value("${etf.scheduling-enabled:false}") boolean scheduling,
            @Value("${etf.gold-research-day:MONDAY}") String researchDay) {
        this.tasks = tasks;
        this.store = store;
        this.gold = gold;
        this.scheduling = scheduling;
        this.researchDay = DayOfWeek.valueOf(researchDay);
    }

    /** 自动调度只入队，单worker串行消费并由ETF优先级保护原日终。 */
    public void schedule() {
        schedule(Instant.now());
    }

    /** 错过23点不会在启动时补跑；已有周/月键继续保持幂等。 */
    public void schedule(Instant scheduledAt) {
        if (!scheduling || !gold.enabled()) {
            return;
        }
        var now = scheduledAt.atZone(ZoneId.of("Asia/Shanghai"));
        if (now.getHour() != 23) {
            return;
        }
        var day = now.toLocalDate();
        tasks.enqueueNightlyNews(day);
        tasks.enqueueNightly(
                "GOLD_SYNC", store.json.valueToTree(Map.of()), "gold-daily-v1:" + day, day);
        boolean trainReady = gold.readyForResearch();
        // 训练资料门槛只约束量化模型，DeepSeek独立判断不能被缺失模型整批挡住。
        if (trainReady) {
            tasks.enqueueNightly(
                    "GOLD_TRAIN",
                    store.json.valueToTree(Map.of()),
                    "gold-monthly-dual-ml-v2:" + day.withDayOfMonth(1),
                    day);
        }
        var week = now.toLocalDate().with(TemporalAdjusters.previousOrSame(researchDay));
        if (tasks.unifiedEnabled()) {
            for (int horizon : java.util.List.of(63, 126)) {
                tasks.enqueueNightlyForecast(
                        "Au99.99", "GOLD_BENCHMARK_RETURN", horizon, "gold:" + week, day);
            }
            return;
        }
        if (!trainReady || !gold.currentMonthModelsReady(scheduledAt)) return;
        tasks.enqueueNightly(
                "GOLD_PREDICT", store.json.valueToTree(Map.of()), "gold-weekly-v1:" + week, day);
        tasks.enqueueNightly(
                "GOLD_EXPLAIN",
                store.json.valueToTree(Map.of()),
                "gold-explanation-v1:" + week,
                day);
    }
}
