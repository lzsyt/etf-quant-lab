package cn.etfquantlab.scheduling;

import java.time.Instant;
import java.util.Map;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RestController;

/** 复用管理员登录与CSRF保护；只读Agent令牌不能提交补跑。 */
@RestController
public class NightlyController {
    private final NightlyScheduler scheduler;

    /** 仅提供最近一晚的受限入口，不接受任意历史日期或预算覆盖。 */
    public NightlyController(NightlyScheduler scheduler) {
        this.scheduler = scheduler;
    }

    /** 手动补跑遵守原预算和费用去重，返回真实入队摘要而非分析成功声明。 */
    @PostMapping("/api/system/nightly/run")
    public Map<String, Object> run() {
        return scheduler.runLatest(Instant.now());
    }
}
