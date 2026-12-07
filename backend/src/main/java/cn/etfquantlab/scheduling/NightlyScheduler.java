package cn.etfquantlab.scheduling;

import cn.etfquantlab.api.Store;
import cn.etfquantlab.fund.FundScheduler;
import cn.etfquantlab.gold.GoldScheduler;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.util.Map;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import org.springframework.transaction.support.TransactionTemplate;

/** 统一夜间入口：短周期核对实际钟表，避免时间回拨使一次Cron提前返回后漏掉整晚。 */
@Service
public class NightlyScheduler {
    private static final ZoneId ZONE = ZoneId.of("Asia/Shanghai");
    private final DailyScheduler daily;
    private final FundScheduler funds;
    private final GoldScheduler gold;
    private final Store store;
    private final TransactionTemplate tx;
    private LocalDate plannedDay;

    /** 复用三个领域原有计划和持久业务键，不新增业务表或另一套预测执行链。 */
    public NightlyScheduler(
            DailyScheduler daily,
            FundScheduler funds,
            GoldScheduler gold,
            Store store,
            TransactionTemplate tx) {
        this.daily = daily;
        this.funds = funds;
        this.gold = gold;
        this.store = store;
        this.tx = tx;
    }

    /** 相对计时只负责唤醒；是否入队始终以当前北京时间为准，白天不自动补跑。 */
    @Scheduled(fixedDelay = 60000, initialDelay = 60000)
    public void tick() {
        tick(Instant.now());
    }

    /** 同进程每天只完成一次计划；重启后仍由数据库业务键保护去重。失败不缓存日期。 */
    public synchronized void tick(Instant instant) {
        var local = instant.atZone(ZONE);
        if (local.getHour() != 23 || local.toLocalDate().equals(plannedDay)) {
            return;
        }
        tx.executeWithoutResult(status -> plan(instant, false));
        plannedDay = local.toLocalDate();
    }

    /** 管理员明确补跑最近一晚；仅计划日期回溯，采集和预测仍使用实际执行时间。 */
    public synchronized Map<String, Object> runLatest(Instant instant) {
        var local = instant.atZone(ZONE);
        LocalDate day =
                local.getHour() < 23 ? local.toLocalDate().minusDays(1) : local.toLocalDate();
        return tx.execute(
                status -> {
                    // 三领域计划与人工许可原子提交，worker不能抢先消费半批任务。
                    plan(day.atTime(23, 0).atZone(ZONE).toInstant(), true);
                    int released =
                            store.db.update(
                                    "update task_execution set request=request || '{\"manual_nightly\":true}'::jsonb,"
                                            + "status=case when status='FAILED' then 'QUEUED' else status end,"
                                            + "attempts=case when status='FAILED' then 0 else attempts end,updated_at=now()"
                                            + " where request->>'nightly_date'=?"
                                            + " and status in ('QUEUED','FAILED','WAITING_DATA')"
                                            + " and request->>'manual_nightly' is distinct from 'true'",
                                    day.toString());
                    // 重复点击只返回同一批；已成功、正在执行的结果和费用不改写。
                    var summary =
                            store.db.queryForList(
                                    "select status,count(*) as count from task_execution"
                                            + " where request->>'nightly_date'=? group by status order by status",
                                    day.toString());
                    store.audit(
                            "NIGHTLY_MANUAL_RUN",
                            Map.of("nightly_date", day, "released", released));
                    return Map.of("nightly_date", day, "released", released, "tasks", summary);
                });
    }

    /** 领域开关、交易日、周/月训练及预测频率继续由现有计划器控制。 */
    private void plan(Instant instant, boolean manual) {
        if (manual) {
            daily.scheduleManual(instant);
        } else {
            daily.schedule(instant);
        }
        funds.schedule(instant);
        gold.schedule(instant);
    }
}
