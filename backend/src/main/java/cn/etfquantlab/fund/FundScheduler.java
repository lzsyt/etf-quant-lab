package cn.etfquantlab.fund;

import cn.etfquantlab.api.Store;
import cn.etfquantlab.scheduling.TaskService;
import java.time.Instant;
import java.time.ZoneId;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** 每晚23点统一排队；新闻入库后才领取基金净值、训练和预测任务。 */
@Component
public class FundScheduler {
    private final TaskService tasks;
    private final FundResearchService funds;
    private final Store store;
    private final boolean scheduling;

    /** 两个开关同时启用才调度，不因发布新页面自动抓数据或训练。 */
    public FundScheduler(
            TaskService tasks,
            FundResearchService funds,
            Store store,
            @Value("${etf.fund-scheduling-enabled:false}") boolean scheduling) {
        this.tasks = tasks;
        this.funds = funds;
        this.store = store;
        this.scheduling = scheduling;
    }

    /** 由统一夜间入口调用；实际日期与小时仍在业务方法内校验。 */
    public void schedule() {
        schedule(Instant.now());
    }

    /** 时钟可注入测试，训练依赖真实净值，失败保留上次工件与任务状态。 */
    public void schedule(Instant instant) {
        if (!scheduling || !funds.enabled()) {
            return;
        }
        var now = instant.atZone(ZoneId.of("Asia/Shanghai"));
        int hour = now.getHour();
        if (hour != 23) {
            return;
        }
        var day = now.toLocalDate();
        tasks.enqueueNightlyNews(day);
        for (String code : FundResearchService.CODES) {
            var payload = store.json.valueToTree(Map.of("fund_code", code));
            tasks.enqueueNightly("FUND_NAV", payload, code + ":" + day + ":23", day);
            boolean trainReady = funds.observations(code).size() >= 600;
            if (trainReady)
                tasks.enqueueNightly(
                        "FUND_TRAIN",
                        payload,
                        code + ":short-mid-v3:" + day.withDayOfMonth(1),
                        day);
            if (tasks.unifiedEnabled()) {
                tasks.enqueueNightlyForecast(code, "FUND_NAV_UP", 5, "fund:" + day + ":23", day);
                for (int horizon : java.util.List.of(20, 60)) {
                    tasks.enqueueNightlyForecast(
                            code, "FUND_NAV_CHANGE", horizon, "fund:" + day + ":23", day);
                }
                continue;
            }
            if (!trainReady) continue;
            // 队列串行消费，先抓取/训练再预测；每期结果独立冻结。
            tasks.enqueueNightly("FUND_FORECAST", payload, code + ":" + day + ":23", day);
            tasks.enqueueNightly("FUND_EVALUATE", payload, code + ":" + day + ":23", day);
        }
    }
}
